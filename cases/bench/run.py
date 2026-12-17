"""固定工作量对照。用 make bench-shapes 生成汇编、RTL 快照、CSV 和阅读表。"""

import argparse
import csv
import json
from math import gcd
import os
from pathlib import Path
import re
import subprocess

from sgemm64 import variants


HERE = Path(__file__).resolve().parent
DELAYS = (0, 20, 80)
LDS_STRIDES = {"lds_broadcast": 0, "lds_linear": 1, "lds_conflict": 4}
STS_STRIDES = {"sts_broadcast": 0, "sts_linear": 1, "sts_conflict": 4}
SMEM_WORDS = 128  # 保留最大线程数 × 最大步长，所有形状共用相同的初态和检查窗口


def program_path(case):
    path = re.search(r'^program\s*=\s*"([^"]+)"', case.read_text(), re.M)[1]
    return case.parent / path


def mixed(source, threads, lanes):
    """每个空间仍读 2 段 × 200 行 × 4 字。8 lane 的前后半个 warp 各读一段。"""
    if lanes == 8:
        source = """        SREAD   r1, S_WID
        ANDI    r2, r1, 1
        SREAD   r4, S_LANEID
        ANDI    r3, r4, 4
        SHLI    r3, r3, 12
        ANDI    r4, r4, 3
        SHLI    r4, r4, 2
        ADD     r3, r3, r4
""" + source[re.search(r"(?m)^ +LI\s+r5,\s*200\b", source).start():]
    if threads == 16:
        return source
    # 32 线程时，前后 16 个线程分别取偶数行和奇数行。
    code = re.sub(r"\A(?:;.*\n)*", "; 32 线程，每个 warp 循环 100 次\n", source)
    code, init = re.subn(r"LI\s+r5,\s*200\b", f"""ANDI    r8, r1, {16//lanes}
        SHLI    r8, r8, {4 if lanes == 4 else 5}
        ADD     r3, r3, r8
        LI      r5, 100""", code)
    code, steps = re.subn(r"ADDI\s+r3,\s*r3,\s*64\b", "ADDI    r3, r3, 128", code)
    if (init, steps) != (1, 2):
        raise ValueError("检查 mixed.s 的循环次数和两个访存步长")
    return code


def kernel_cases(directory, threads, lanes):
    """向量加用 BLOCK_DIM 跨步。混合访存需显式分配同一组 cache line。"""
    cases = {"vecadd_stream": HERE / "vecadd_stream/vecadd_stream.toml",
             "mixed": HERE.parent / "kernels/memory/mixed.toml"}
    cases["vecadd_lines"] = cases["vecadd_stream"]
    cases["vecadd_pad"] = cases["vecadd_stream"]
    for name, template in cases.items():
        if lanes == 4 and threads == 16 and name in ("vecadd_stream", "mixed"):
            continue
        source = program_path(template)
        if name == "vecadd_lines":
            source = source.with_name("lines.s" if lanes == 4 else "lines8.s")
        code = source.read_text()
        if name == "mixed":
            code = mixed(code, threads, lanes)
        (directory / f"{name}.s").write_text(code)
        case = directory / f"{name}.toml"
        rest = template.read_text().split("block_dim = 16", 1)[1]
        if name == "vecadd_pad":
            rest = rest.replace("0x10000", "0x12000")  # 只挪 C，避开 B 的 64 个索引
        case.write_text(f'program = "{name}.s"\nwarpsz = {lanes}\nnwarp = {threads//lanes}\nblock_dim = {threads}{rest}')
        cases[name] = case
    return cases


def micro_cases(directory, threads, lanes):
    """完整展开，避免循环分支改变发射间隔。固定 32,000 次加法或 3,200 个访存字。"""
    cases = {}

    def write(name, code, data=""):
        (directory / f"{name}.s").write_text(code + "EXIT\n")
        case = directory / f"{name}.toml"
        case.write_text(f'''program = "{name}.s"
warpsz = {lanes}
nwarp = {threads//lanes}
block_dim = {threads}
{data}
[expect]
status = "OK"
''')
        cases[name] = case

    write("alu", "ADDI r1, r1, 1\n" * (32000 // threads))
    repeats = 3200 // threads
    for name, stride in LDS_STRIDES.items():
        offset = f"SHLI r1, r1, {2 if stride == 1 else 4}" if stride else "ANDI r1, r1, 0"
        write(name, f"SREAD r1, S_LANEID\n{offset}\n" + "LDS r2, [r1]\n" * repeats, f"""
[[init]]
space = "smem"
addr = 0
words = {list(range(101, 101 + SMEM_WORDS))}
""")
    for name, stride in STS_STRIDES.items():
        # warp 之间不能写到同一个字。保留空隙也一起读回，检查意外写入。
        # 清掉 TID 的 lane 位得到 lanes*wid 字节，同址写时最高活跃 lane 的值留下。
        offset = f"SHLI r2, r1, {2 if stride == 1 else 4}" if stride else f"ANDI r2, r1, -{lanes}"
        code = f"SREAD r1, S_TID\n{offset}\nADDI r1, r1, 1\n"
        write(name, code + "STS [r2], r1\n" * repeats, f"""
[[init]]
space = "smem"
addr = 0
gen = "fill"
args = {{ n = {SMEM_WORDS}, value = 0 }}
[[check]]
space = "smem"
addr = 0
words = {SMEM_WORDS}
""")
    return cases


def check_fields(perf, **expected):
    for key, want in expected.items():
        if perf[key] != want:
            raise ValueError(f"{key} 期望 {want}，读到 {perf[key]}")


def check_work(name, state, threads, lanes):
    """核对 micro-kernel 和向量加的独立参考，返回实际工作的数量及单位。"""
    perf = state["perf"]
    if name in ("vecadd_stream", "vecadd_lines", "vecadd_pad"):
        (window,) = state["mem"]
        expected = [10*i + 3 for i in range(1024)]
        addr = 0x12000 if name == "vecadd_pad" else 0x10000
        if window != {"space": "gmem", "addr": addr, "words": expected}:
            raise ValueError("向量加的 1024 个结果与 CPU 参考不符")
        # 32 线程时相邻两行的 warp 可能跑散，B 和 C 同索引。每从 C 切回 B
        # 多一次写回、一次读 B 和一次重新分配 C。独立缓存模型逐条检查实际顺序。
        writes = perf["axi_wr_txn"] if name == "vecadd_stream" and threads == 32 else 64
        if not 64 <= writes <= 1024 // lanes:
            raise ValueError(f"向量加的写回次数超出每行 1 到 {16//lanes} 次的范围")
        check_fields(perf, axi_rd_txn=64 + 2*writes, axi_wr_txn=writes,
                     l1_rd_miss=64 + writes, l1_wr_miss=writes,
                     l1_rd_hit=2048//lanes - 64 - writes, l1_wr_hit=1024//lanes - writes)
        return 1024, "output"

    def reg(index):
        return [lane[index] for warp in state["warps"] for lane in warp["gpr"]]

    def extra_rounds(stride):
        # 步长以字计。一个 warp 用到 lanes/gcd(stride, lanes) 个 bank，同字只访问一次。
        return 3200//lanes * (gcd(stride, lanes) - 1) if stride else 0

    if name == "alu":
        if reg(1) != [32000 // threads] * threads:
            raise ValueError("连续 ADDI 未完成")
        check_fields(perf, retired=(32000 + threads)//lanes, replay=0)
        return 32000, "add"
    if name in LDS_STRIDES:
        stride = LDS_STRIDES[name]
        if reg(2) != [101 + (tid % lanes)*stride for tid in range(threads)]:
            raise ValueError("共享读的 lane 数据错误")
        check_fields(perf, lds_txn=3200//lanes, lds_replay=extra_rounds(stride))
    elif name in STS_STRIDES:
        stride = STS_STRIDES[name]
        expected = [0] * SMEM_WORDS
        for tid in range(threads):
            expected[tid*stride if stride else (tid//lanes)*lanes//4] = tid + 1
        if state["mem"] != [{"space": "smem", "addr": 0, "words": expected}]:
            raise ValueError("共享写的数据或地址错误")
        check_fields(perf, sts_txn=3200//lanes, sts_replay=extra_rounds(stride))
    elif name == "mixed":
        check_fields(perf, lds_txn=1600//lanes, lds_replay=200 if lanes == 8 else 0,
                     axi_rd_txn=400, axi_wr_txn=0)
        checksums = reg(7)
        if len(checksums) != threads:
            raise ValueError(f"混合访存需要 {threads} 个线程的校验和")
        for tid, checksum in enumerate(checksums):
            scale, bias = (3, 1) if tid // lanes % 2 == 0 else (7, 2)
            segment = (tid // 8 if lanes == 4 else tid // 4) % 2
            first = segment*4096 + tid % 4 + (tid // 16)*16
            expected = sum(scale*(first + threads*k) + bias for k in range(3200 // threads))
            if checksum != expected:
                raise ValueError(f"线程 {tid} 的混合访存校验和错误")
    else:
        raise ValueError(f"没有 {name} 的独立参考")
    return 3200, "word"


def register_count(case):
    """显式引用的不同非零 GPR 数。排除注释和 r0，不估计峰值活跃区间。"""
    code = re.sub(r";.*", "", program_path(case).read_text())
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
        if (state["status"], state["warpsz"], state["nwarp"]) != (0, args.lanes, args.warps):
            raise ValueError(f"{directory} 要求 {args.lanes}×{args.warps} 正常结束")
        if len(state["warps"]) * args.lanes != args.threads:
            raise ValueError(f"{directory} 未读回 {args.threads} 个线程")
        p = state["perf"]
        try:
            # AR 无背压，MSHR 比 AR 早一拍分配。R 可能等写口或更老的返回。
            # 多笔请求的响应等待能重叠，不能用延迟乘事务数作为忙周期。
            reads, writes = p["axi_rd_txn"], p["axi_wr_txn"]
            check_fields(p, mshr_sum=p["axi_rd_sum"] + reads, axi_rd_beats=8*reads,
                         axi_wr_beats=8*writes, l1_wb=writes)
            if reads != p["l1_rd_miss"] + p["l1_wr_miss"]:
                raise ValueError("AXI 读次数与分配的缺失数不符")
            if (p["axi_rd_sum"] < reads*(delay + 1) or p["axi_stall"] < writes
                    or not delay*writes <= p["axi_resp_wait"] <= delay*(reads + writes)):
                raise ValueError("读在途总拍数、背压或等待时间与仿真延迟不符")
            if name in matrices:
                variants.check(directory, state, randomize)
                check_fields(p, axi_rd_txn=768, axi_wr_txn=256)
                work, unit = 64**3, "MAC"
            else:
                work, unit = check_work(name, state, args.threads, args.lanes)
        except ValueError as error:
            raise ValueError(f"{directory} {error}") from error
        rows.append(dict(
            program=name, delay=delay, work=work, unit=unit,
            per_kcycle=round(work*1000 / p["cycles"], 3),
            ipc=round(p["retired"] / p["cycles"], 6),
            rd_bytes_per_cycle=round(64*reads / p["cycles"], 5),
            wr_bytes_per_cycle=round(64*writes / p["cycles"], 5),
            rd_mean=round(p["axi_rd_sum"] / max(p["axi_rd_active"], 1), 4),
            gprs=register_count(case), words=(directory / f"{name}.bin").stat().st_size // 4,
            **{key: value for key, value in p.items() if key != "class"},
        ))
    print(f"{out} 全部 {len(rows)} 项通过，独立参考与 RTL 一致", flush=True)
    return rows


def report(args, rows, matrices):
    out = args.out
    with (out / "report.csv").open("w", newline="") as stream:
        writer = csv.DictWriter(stream, fieldnames=rows[0].keys())
        writer.writeheader()
        writer.writerows(rows)

    lines = [
        f"# Skein {args.lanes}×{args.warps} · full · {args.threads} 线程",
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
    parser.add_argument("--lanes", type=int, choices=(4, 8), default=4, help="每个 warp 的 lane 数")
    parser.add_argument("--warps", type=int, choices=(4, 8), default=4, help="硬件 warp 容量")
    parser.add_argument("--threads", type=int, choices=(16, 32), help="活跃线程数，默认用满容量")
    args = parser.parse_args()
    capacity = args.lanes * args.warps
    if capacity > 32:
        parser.error("只比较 4×4、4×8、8×4")
    args.threads = args.threads or capacity
    if args.threads > capacity:
        parser.error("线程数超过硬件容量")
    args.out.mkdir(parents=True, exist_ok=True)
    for name in ("report.md", "report.csv"):
        (args.out / name).unlink(missing_ok=True)
    directory = args.out / "programs"
    matrices = variants.write_cases(directory, threads=args.threads, lanes=args.lanes)
    kernels = kernel_cases(directory, args.threads, args.lanes)
    cases = {name: kernels[name] for name in ("vecadd_stream", "vecadd_pad", "vecadd_lines")}
    cases.update(matrices)
    cases.update(micro_cases(directory, args.threads, args.lanes))
    cases["mixed"] = kernels["mixed"]
    random_cases = variants.write_cases(directory / "random", randomize=True, threads=args.threads, lanes=args.lanes)
    measure(args, random_cases, matrices, 20, randomize=True)
    rows = []
    for delay in DELAYS:
        rows.extend(measure(args, cases, matrices, delay))
    rows.sort(key=lambda r: list(cases).index(r["program"]))
    report(args, rows, matrices)


if __name__ == "__main__":
    main()
