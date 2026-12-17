"""R8 单/双 CU 板测。按清单校验设备、样本、独立 BO、计数器和包含预热的 DMA 总量。"""

import argparse
import csv
import json
from pathlib import Path
from statistics import median
import sys

from board_bench import digest, examine, group_bank, invoke, placed_slr, require, traffic, write_csv
from grid_spec import STRIDE, VECTORS, cases, check_work, kernel, line_bytes, total


HOST = Path(__file__).resolve().parents[1] / "runtime/skein_grid"
PHASES = ("h2d_ns", "config_ns", "run_ns", "status_ns", "d2h_ns")
BO_BYTES = 1 << 20


def units(info):
    return info.get("cus", [info])


def topology(info):
    ports = units(info)
    banks = "".join(str(u["bank"]) for u in ports)
    slrs = tuple(u["slr"] for u in ports)
    if banks == "21" and slrs == ("SLR2", "SLR1"):
        return "local"
    if banks in ("1", "11") and slrs == ("SLR1",)*len(ports):
        return "d" + banks + "s1"
    require(banks in ("1", "2", "11", "22", "21") and slrs == ("SLR2",)*len(ports), "未知的上板拓扑")
    return "d" + banks


def validate_link(info):
    ports = units(info)
    slack = {k: info[k] for k in ("wns", "whs", "wpws")}
    require(info["shape"] == "8x4" and len(ports) == (2 if "cus" in info else 1) and info["mhz"] > 0
            and all(v >= 0 for v in slack.values()) and slack == info["vpp_timing"]
            and info["requested_mhz"] == info["mhz"]
            and len({u["control"] for u in ports}) == len(ports),
            "需要通过完整链接复核、按目标频率运行的 8×4 镜像")
    for i, unit in enumerate(ports, 1):
        bank = unit["bank"]
        placed_slr(unit)
        require(unit["name"] == f"SK_afu_{i}" and unit["control"] % 4096 == 0,
                "CU 名称、顺序或控制地址不符")
        require(bank in (1, 2) and unit["base"] == (4+bank)<<36 and unit["size"] == 16<<30,
                "DDR 基址或容量与 U250 平台不符")
    topology(info)


def check_sample(raw, info, job, model, guard, sample, warmup):
    program, n, mode, _ = job
    count = len(units(info))
    require(len(raw) == count, "样本缺 CU")
    rows = []
    for i, (row, unit, plan) in enumerate(zip(raw, units(info), job.plans(count)), 1):
        require(row["uuid"].lower() == info["uuid"] and row["program"] == kernel(program)
                and int(row["block_words"]) == VECTORS.get(program, 0) and row["mode"] == mode,
                "镜像、程序或运行方式不符")
        r = {k: int(v) for k, v in row.items() if k not in ("uuid", "program", "mode")}
        require((r["size"], r["guard"], r["sample"], r["cu"]) == (n, guard, sample, i)
                and all(r[k] == v for k, v in plan.items()), "样本顺序、BID 或分块区间不符")
        base = r["bo_address"]
        require(group_bank(r["group"]) == unit["bank"] and base%64 == 0
                and unit["base"] <= base <= unit["base"] + unit["size"] - BO_BYTES
                and all(abs(base-p["bo_address"]) >= BO_BYTES for p in rows), "BO 基址、通道或隔离不符")
        a = 0 if program == "bid" else line_bytes(r["words"])
        c = line_bytes(r["words"])
        dma = (BO_BYTES, BO_BYTES) if guard else (a + line_bytes(r["b_words"]) + c, c)
        require((r["h2d_bytes"], r["d2h_bytes"]) == dma and r["offset"]*4%64 == 0, "传输字节或起始行不符")
        require(all(r[k] > 0 for k in PHASES) and r["e2e_ns"] == sum(r[k] for k in PHASES)
                and all(r[k] == p[k] for k in PHASES for p in rows), "主机分段计时不符")
        if r["grid"]:
            require(0 <= r["start_ns"] < r["done_ns"] <= r["run_ns"]
                    and 0 < r["cycles"]*1000 <= (r["done_ns"]-r["start_ns"])*info["mhz"],
                    "CU 计时或时钟不符")
            check_work(r, program, model)
        else:
            # 只有公共计时、固定参数和整窗保护检查的 DMA 量可以非零。
            common = {"size", "block_words", "guard", "sample", "cu", "group", "bo_address",
                      "h2d_bytes", "d2h_bytes", "e2e_ns", *PHASES}
            require(not any(v for k, v in r.items() if k not in common), "计入了空闲 CU")
        rows.append(r)
    require(sum(r["words"] for r in rows) == total(program, n), "总工作量不符")
    if len(rows) == 2 and all(r["grid"] for r in rows):
        a, b = rows[::-1] if (sample+warmup)%2 else rows
        require(a["start_ns"] < b["start_ns"] and
                (a["done_ns"] <= b["start_ns"] if mode == "serial" else b["start_ns"] < a["done_ns"]),
                "启动顺序、串行或并行轮询不符")
    return rows


def read_samples(path, info, job, model, guard, repeat, warmup):
    with path.open() as src:
        raw = list(csv.DictReader(src))
    count = len(units(info))
    require(len(raw) == repeat*count > 0, f"{path} 样本数不符")
    samples = [check_sample(raw[i*count:(i+1)*count], info, job, model, guard, i, warmup)
               for i in range(repeat)]
    require(all(r[k] == samples[0][i][k] for group in samples for i, r in enumerate(group)
                for k in ("bo_address", "group")), "同一进程的 BO 基址或 memory group 变动")
    return samples


def totals(samples):
    first = samples[0]
    return dict(h2d_bytes=sum(r["h2d_bytes"] for r in first), d2h_bytes=sum(r["d2h_bytes"] for r in first),
                run_ns=median(g[0]["run_ns"] for g in samples), e2e_ns=median(g[0]["e2e_ns"] for g in samples))


def run(args):
    info = json.loads((args.link / "audit/manifest.json").read_text())
    validate_link(info)
    image = args.link / "skein.xclbin"
    require(digest(image) == info["xclbin_sha256"], "板测镜像与链接清单不符")
    report = args.grid / "report.json"
    model = json.loads(report.read_text())
    for name in STRIDE:
        require(digest(args.grid / f"{kernel(name)}.bin") == model[name]["sha256"], f"{name} IMEM 与 RTL 不符")
    banks = "".join(str(u["bank"]) for u in units(info))
    out = args.out
    out.mkdir(parents=True)
    host = [HOST, "--xclbin", image, "--banks", banks]
    invoke(out, "smoke", host + ["--smoke"])
    before = examine(out, "before", info)
    rows = []
    jobs = list(cases(len(banks), args.guard))
    for job in reversed(jobs) if args.reverse else jobs:
        program, n, mode, cut = job
        name = job.name
        path = out / f"{name}.csv"
        extra = ["--block-words", str(VECTORS[program])] if program in VECTORS else []
        if cut:
            extra += ["--cu1-blocks", str(cut)]
        invoke(out, name, host + ["--program", kernel(program), "--size", str(n), "--mode", mode,
                                  "--image", args.grid / f"{kernel(program)}.bin", "--csv", path,
                                  "--warmup", str(args.warmup), "--repeat", str(args.repeat)]
               + extra + (["--guard"] if args.guard else []))
        try:
            samples = read_samples(path, info, job, model, args.guard, args.repeat, args.warmup)
        except ValueError as error:
            raise ValueError(f"{path} {error}") from error
        stats = totals(samples)
        rows.append(dict(**job._asdict(), **stats))
        print(f"{name} PASS  启动到完成 {stats['run_ns']/1000:.3f} µs  端到端 {stats['e2e_ns']/1000:.3f} µs",
              flush=True)
    after = examine(out, "after", info)
    dma = traffic(before, after, rows, args.repeat + args.warmup)
    write_csv(out / "summary.csv", rows)
    record = dict(link=info, host_sha256=digest(HOST), model_sha256=digest(report), guard=args.guard,
                  warmup=args.warmup, repeat=args.repeat, dma_bytes=dma, reverse=args.reverse,
                  samples={f.name: digest(f) for f in sorted(out.iterdir()) if f.suffix in (".csv", ".json")})
    (out / "run.json").write_text(json.dumps(record, indent=2) + "\n")
    print(f"{out} 完成，含预热的 DMA 字节数 {dma}")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("link", type=Path, help="含 skein.xclbin 和 audit/manifest.json 的目录")
    parser.add_argument("grid", type=Path, help="make grid-check 生成的 build/grid 目录")
    parser.add_argument("out", type=Path, help="新建的输出目录")
    parser.add_argument("--guard", action="store_true", help="检查整份 BO 和边界，不计入性能对比")
    parser.add_argument("--reverse", action="store_true", help="反序运行各项负载")
    parser.add_argument("--warmup", type=int)
    parser.add_argument("--repeat", type=int)
    args = parser.parse_args()
    if args.warmup is None:
        args.warmup = 0 if args.guard else 5
    if args.repeat is None:
        args.repeat = 2 if args.guard else 51
    if not (1 <= args.repeat <= 65535 and 0 <= args.warmup <= 65535):
        parser.error("请检查预热和采样次数")
    try:
        run(args)
    except (OSError, ValueError, KeyError) as error:
        sys.exit(f"板测失败，{error}")
