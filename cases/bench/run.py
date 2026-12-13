"""R3 固定工作量对照。用 make bench 生成汇编、RTL 快照、CSV 和阅读表。"""

import argparse
import csv
import json
import os
from pathlib import Path
import re
import subprocess

from sgemm64 import variants


HERE = Path(__file__).resolve().parent
DELAYS = (0, 20, 80)
LDS_STRIDES = {"lds_broadcast": 0, "lds_linear": 1, "lds_conflict": 4}
STS_STRIDES = {"sts_linear": 1, "sts_conflict": 4}


def micro_cases(directory):
    """完整展开，避免循环分支改变发射间隔。所有程序都启动 4 个完整 warp。"""
    cases = {}

    def write(name, code, data=""):
        (directory / f"{name}.s").write_text(code + "EXIT\n")
        case = directory / f"{name}.toml"
        case.write_text(f'''program = "{name}.s"
warpsz = 4
nwarp = 4
block_dim = 16
{data}
[expect]
status = "OK"
''')
        cases[name] = case

    write("alu", "ADDI r1, r1, 1\n" * 2000)
    for name, stride in LDS_STRIDES.items():
        offset = f"SHLI r1, r1, {2 if stride == 1 else 4}" if stride else "ANDI r1, r1, 0"
        write(name, f"SREAD r1, S_LANEID\n{offset}\n" + "LDS r2, [r1]\n" * 200, f"""
[[init]]
space = "smem"
addr = 0
words = {list(range(101, 114))}
""")
    for name, stride in STS_STRIDES.items():
        # warp 之间不能写到同一个字。保留空隙也一起读回，检查意外写入。
        code = f"SREAD r1, S_TID\nSHLI r2, r1, {2 if stride == 1 else 4}\nADDI r1, r1, 1\n"
        write(name, code + "STS [r2], r1\n" * 200, """
[[init]]
space = "smem"
addr = 0
gen = "fill"
args = { n = 64, value = 0 }
[[check]]
space = "smem"
addr = 0
words = 64
""")
    cases["mixed"] = HERE.parent / "kernels/memory/mixed.toml"
    return cases


def check_fields(perf, **expected):
    for key, want in expected.items():
        if perf[key] != want:
            raise ValueError(f"{key} 期望 {want}，读到 {perf[key]}")


def check_work(name, state):
    """核对 micro-kernel 和向量加的独立参考，返回实际工作的数量及单位。"""
    perf = state["perf"]
    if name == "vecadd_stream":
        (window,) = state["mem"]
        expected = [10*i + 3 for i in range(1024)]
        if window != {"space": "gmem", "addr": 0x10000, "words": expected}:
            raise ValueError("向量加的 1024 个结果与 CPU 参考不符")
        check_fields(perf, axi_rd_txn=192, axi_wr_txn=64)
        return 1024, "output"

    def reg(index):
        return [lane[index] for warp in state["warps"] for lane in warp["gpr"]]

    if name == "alu":
        if reg(1) != [2000] * 16:
            raise ValueError("连续 ADDI 未完成")
        check_fields(perf, retired=2001*4, replay=0)
        return 2000*16, "add"
    if name in LDS_STRIDES:
        stride = LDS_STRIDES[name]
        if reg(2) != [101 + (tid % 4)*stride for tid in range(16)]:
            raise ValueError("共享读的 lane 数据错误")
        check_fields(perf, lds_txn=800, lds_replay=2400 if stride == 4 else 0)
    elif name in STS_STRIDES:
        stride = STS_STRIDES[name]
        expected = [0] * 64
        for tid in range(16):
            expected[tid*stride] = tid + 1
        if state["mem"] != [{"space": "smem", "addr": 0, "words": expected}]:
            raise ValueError("共享写的数据或地址错误")
        check_fields(perf, sts_txn=800, sts_replay=2400 if stride == 4 else 0)
    elif name == "mixed":
        check_fields(perf, lds_txn=400, axi_rd_txn=400, axi_wr_txn=0)
        checksums = reg(7)
        if len(checksums) != 16:
            raise ValueError("混合访存需要 16 个线程的校验和")
        for tid, checksum in enumerate(checksums):
            scale, bias = (3, 1) if tid // 4 % 2 == 0 else (7, 2)
            first = (tid // 8)*4096 + tid % 4
            expected = sum(scale*(first + 16*k) + bias for k in range(200))
            if checksum != expected:
                raise ValueError(f"线程 {tid} 的混合访存校验和错误")
    else:
        raise ValueError(f"没有 {name} 的独立参考")
    return 200*16, "word"


def register_count(case):
    """显式引用的不同非零 GPR 数。排除注释和 r0，不估计峰值活跃区间。"""
    path = re.search(r'^program\s*=\s*"([^"]+)"', case.read_text(), re.M)[1]
    code = re.sub(r";.*", "", (case.parent / path).read_text())
    return len(set(re.findall(r"\br([1-9]\d*)\b", code, re.I)))


def measure(args, cases, matrices, delay, randomize=False):
    out = args.out / ("random" if randomize else f"latency-{delay}")
    for name in cases:
        (out / name / "state.json").unlink(missing_ok=True)
    cmd = [os.environ.get("CARGO", "cargo"), "run", "--quiet", "--manifest-path",
           "tools/Cargo.toml", "--bin", "skein-case", "--", "--require-all", "--stats",
           "--rtl-tb", args.rtl_tb, "--work-dir", out, "--axi-latency", str(delay)]
    # 逐个列出 TOML，忽略输出目录中旧实验留下的文件。
    log = out.with_suffix(".log")
    with log.open("w") as stream:
        result = subprocess.run(cmd + list(cases.values()), stdout=stream, stderr=subprocess.STDOUT)
    if result.returncode:
        raise SystemExit(f"{out} 对拍失败，退出码 {result.returncode}，见 {log}\n{log.read_text()}")
    rows = []
    for name, case in cases.items():
        directory = out / name
        state = json.loads((directory / "state.json").read_text())
        if state["status"] != 0 or (state["warpsz"], state["nwarp"]) != (4, 4):
            raise ValueError(f"{directory} 要求 4×4 正常结束")
        p = state["perf"]
        try:
            # tb_axi_mem 每笔写先接 AW 下一拍才接 W，R/B 按给定延迟返回。
            check_fields(p, axi_stall=p["axi_wr_txn"],
                         axi_resp_wait=delay*(p["axi_rd_txn"] + p["axi_wr_txn"]))
            if name in matrices:
                variants.check(directory, state, randomize)
                check_fields(p, axi_rd_txn=768, axi_wr_txn=256)
                work, unit = 64**3, "MAC"
            else:
                work, unit = check_work(name, state)
        except ValueError as error:
            raise ValueError(f"{directory} {error}") from error
        rows.append(dict(
            program=name, delay=delay, work=work, unit=unit,
            per_kcycle=round(work*1000 / p["cycles"], 3),
            ipc=round(p["retired"] / p["cycles"], 6),
            gprs=register_count(case), words=(directory / f"{name}.bin").stat().st_size // 4,
            **{key: value for key, value in p.items() if key != "class"},
        ))
    print(f"{out} 全部 {len(rows)} 项通过，独立参考与 RTL 一致", flush=True)
    return rows


def report(out, rows, matrices):
    with (out / "report.csv").open("w", newline="") as stream:
        writer = csv.DictWriter(stream, fieldnames=rows[0].keys())
        writer.writeheader()
        writer.writerows(rows)

    lines = [
        "# Skein 4×4 · full · 16 线程",
        "",
        "五版矩阵乘均另用固定随机输入检查过 4096 项。下表用常规输入，AXI 额外等待 20 拍。",
        "GPR 按不同非零寄存器计，程序长度按汇编后的 32 位字计。共享访问按 warp 请求计。",
        "",
        "| 程序 | GPR | 字 | 周期 | IPC | LDS / STS | 读 / 写额外轮 | AXI 读 / 写 |",
        "|---|---:|---:|---:|---:|---:|---:|---:|",
    ]
    for r in rows:
        if r["program"] in matrices and r["delay"] == 20:
            lines.append(
                "| {program} | {gprs} | {words} | {cycles} | {ipc:.3f} | {lds_txn} / {sts_txn}"
                " | {lds_replay} / {sts_replay} | {axi_rd_txn} / {axi_wr_txn} |".format(**r)
            )
    lines.extend([
        "",
        "每千拍按向量输出、整数乘加、lane 加法或 lane 访存字计。同一行从退休到结束写回之和等于周期。",
        "总线忙、背压和等响应可与发射重叠，单列在 report.csv。各组原始计数见同目录日志。",
        "",
        "| 程序 | 延迟 | 周期 | 每千拍 | 退休 | 重发 | 流水 | 访存 | 混合 | 无 RUN | 结束写回 |",
        "|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|",
    ])
    for r in rows:
        lines.append(
            "| {program} | {delay} | {cycles} | {per_kcycle:.3f} {unit} | {retired} | {replay}"
            " | {stall_pipe} | {stall_mem} | {stall_mixed} | {stall_no_warp} | {flush_cycles} |".format(**r)
        )
    text = "\n".join(lines) + "\n"
    (out / "report.md").write_text(text)
    print(text)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--rtl-tb", type=Path, required=True)
    parser.add_argument("--out", type=Path, required=True)
    args = parser.parse_args()
    args.out.mkdir(parents=True, exist_ok=True)
    for name in ("report.md", "report.csv"):
        (args.out / name).unlink(missing_ok=True)
    directory = args.out / "programs"
    matrices = variants.write_cases(directory)
    cases = {"vecadd_stream": HERE / "vecadd_stream/vecadd_stream.toml",
             **matrices, **micro_cases(directory)}
    random_cases = variants.write_cases(directory / "random", randomize=True)
    measure(args, random_cases, matrices, 20, randomize=True)
    rows = []
    for delay in DELAYS:
        rows.extend(measure(args, cases, matrices, delay))
    rows.sort(key=lambda r: list(cases).index(r["program"]))
    report(args.out, rows, matrices)


if __name__ == "__main__":
    main()
