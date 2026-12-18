"""R7 单 CU 上板。把已审计的链接、对拍过的程序、原始样本和板卡读数关联起来。"""

import argparse
import csv
from hashlib import sha256
import json
from pathlib import Path
from statistics import median
import subprocess
import sys


PROGRAMS = ("vecadd_stream", "vecadd_pad", "vecadd_lines", "sgemm64", "tile", "unroll", "columns", "rowmajor")
LAYOUTS = ("layout_base", "layout_in", "layout_out", "layout_both")
SUITES = {
    "main": PROGRAMS,
    "layout": ("vecadd_stream", "rowmajor", *LAYOUTS),
    "schedule": ("vecadd_stream", "layout_both", "layout_sched"),
}
# 这些计数由指令语义和活跃线程决定，不随 DDR 延迟变化。
FIXED = ("retired", "barriers", "active_lanes", "fma_lanes", "lds_txn", "sts_txn", "lds_replay", "sts_replay")
HOST = Path(__file__).resolve().parents[1] / "runtime/skein_run"


def require(test, message):
    if not test:
        raise ValueError(message)


def digest(path):
    return sha256(path.read_bytes()).hexdigest()


def group_bank(group):
    """U250 的 XRT 2.21 为 memory group 同时编码 slot 和 bank。保留原值用于分配。"""
    require(0 <= group < 1 << 24, "XRT memory group 超出 24 位")
    return group & 0xffff


def placed_slr(unit):
    # R7 的旧清单只有实际放置计数，R8 还保留了显式的 slr 约束。
    regions = [f"SLR{i}" for i in range(4) if int(unit["placement"][f"slr{i}"]) > 0]
    require(len(regions) == 1 and unit.get("slr", regions[0]) == regions[0],
            "CU 的实际放置与 SLR 约束不符")
    return regions[0]


def add_suite(parser):
    extra = parser.add_mutually_exclusive_group()
    parser.set_defaults(suite="main")
    extra.add_argument("--layout", action="store_const", dest="suite", const="layout",
                       help="矩阵读写分工、原 rowmajor 和标定程序")
    extra.add_argument("--schedule", action="store_const", dest="suite", const="schedule",
                       help="独占行下提前读 A 的指令调度对照和标定程序")


def programs(build, shape, suite="main"):
    lanes, warps = map(int, shape.split("x"))
    sizes = [16] if lanes*warps == 16 else [16, 32]
    # 各项实验使用同一份标定程序。在独占行对照中保留原 rowmajor，分离展开本身的影响。
    rows = {}
    sources = ("bench-shapes",) if suite == "main" else ("bench-shapes", "bench-layout")
    for source in sources:
        with (build / source / "report.csv").open() as stream:
            for row in csv.DictReader(stream):
                if row["shape"] == shape and row["delay"] == "20":
                    key = int(row["threads"]), row["program"]
                    require(key not in rows, f"{shape} 重复的 RTL 对照 {key}")
                    rows[key] = row
    for threads in sizes:
        for name in SUITES[suite]:
            row = rows[threads, name]
            path = build / ("bench" if shape == "4x4" else f"bench-{shape}/{threads}")
            if name.startswith("layout_"):
                path = build / "bench-layout" / shape / str(threads)
            binary = path / "latency-20" / name / f"{name}.bin"
            require(digest(binary) == row["image_sha256"], f"{binary} 与 RTL 对拍的镜像不同")
            workload = ("vecadd_pad" if name == "vecadd_pad" else
                        "vecadd" if name.startswith("vecadd") else "sgemm64")
            yield binary, dict(program=name, threads=threads, workload=workload, image_sha256=row["image_sha256"],
                               expected={k: int(row[k]) for k in FIXED})


def platform(path, info):
    (device,) = json.loads(path.read_text())["devices"]
    (card,) = device["platforms"]
    (region,) = device["dynamic_regions"]
    board = device["mem_topology"]["board"]
    (clock,) = [c for c in card["clocks"]["clocks"] if c["id"] == "DATA_CLK"]
    require(card["static_region"]["vbnv"] == "xilinx_u250_gen3x16_xdma_shell_4_1"
            and card["status"]["mig_calibrated"] == "true" and device["device_status"] == "HEALTHY"
            and int(clock["freq_mhz"]) == info["mhz"], f"{path} 平台、DDR 校准或实测 DATA_CLK 不符")
    units = info.get("cus", [info])   # R7 的单 CU 清单在顶层记录 bank
    active = sorted(region["compute_units"], key=lambda cu: cu["name"])
    require(region["xclbin_uuid"].lower() == info["uuid"] and len(active) == len(units),
            f"{path} 已加载的镜像或 CU 数量不符")
    for i, (cu, unit) in enumerate(zip(active, units), 1):
        (mem,) = [m for m in board["memory"]["memories"] if m["tag"] == f"bank{unit['bank']}"]
        require(cu["name"] == f"SK_afu:SK_afu_{i}" and mem["xclbin_uuid"].lower() == info["uuid"]
                and ("control" not in unit or int(cu["base_address"], 0) == unit["control"])
                and mem["enabled"] == "true" and int(mem["base_address"], 0) == unit["base"]
                and int(mem["range_bytes"], 0) == unit["size"], f"{path} CU{i} 或 bank 不符")
    channels = board["direct_memory_accesses"]["metrics"]
    return tuple(sum(int(c[key], 0) for c in channels) for key in ("host_to_card_bytes", "card_to_host_bytes"))


def check(row, info, case, sample):
    require(row["uuid"].lower() == info["uuid"], "XRT 返回的镜像 UUID 不符")
    r = {k: int(v) for k, v in row.items() if k != "uuid"}
    require(r["sample"] == sample and r["threads"] == case["threads"]
            and f"{r['lanes']}x{r['warps']}" == info["shape"], "样本序号、线程数或 SHAPE 不符")
    require(group_bank(r["group"]) == info["bank"] and info["base"] <= r["bo_address"]
            and r["bo_address"] + (1 << 20) <= info["base"] + info["size"], "BO 分配到了错误的 bank")
    matrix = case["workload"] == "sgemm64"
    words = 4096 if matrix else 1024
    require(r["ptr_a"] == 0x1000 and r["ptr_b"] == (0x6000 if matrix else 0x8000)
            and r["ptr_c"] == (0x12000 if case["workload"] == "vecadd_pad" else 0x10000)
            and r["checked"] == words and r["h2d_bytes"] == words*12 and r["d2h_bytes"] == words*4,
            "CPU 校验窗口或 PCIe 传输量不符")
    times = (r["h2d_ns"], r["launch_ns"], r["d2h_ns"])
    require(min(times) > 0 and sum(times) == r["e2e_ns"] and r["cycles"] > 0
            and r["cycles"]*1000 <= r["launch_ns"]*info["mhz"], "计时或时钟不符")
    check_counters(r, case["expected"])
    reads, writes = r["axi_rd_txn"], r["axi_wr_txn"]
    if matrix:
        require((reads, writes) == (768, 256), "矩阵乘的 AXI 行数不符")
    else:
        limit = 1024//r["lanes"] if case["program"] == "vecadd_stream" and case["threads"] == 32 else 64
        require(64 <= writes <= limit and reads == 64 + 2*writes, "向量加的 AXI 行数不符")
    return r


def check_counters(r, fixed):
    for key, expected in fixed.items():
        require(r[key] == expected, f"{key} 期望 {expected}，读到 {r[key]}")
    accounted = sum(r[k] for k in ("issued", "stall_no_warp", "stall_pipe", "stall_mem",
                                    "stall_mixed", "flush_cycles", "drain_cycles"))
    require(r["cycles"] == accounted and r["issued"] == r["retired"] + r["replay"]
            and r["flush_cycles"] > 0 and r["drain_cycles"] == 0
            and r["replay"] == r["replay_dep"] + r["replay_slot"] + r["replay_fence"], "周期或发射计数不守恒")
    # 和 skein-case 一致。等待旧 R 与下一笔 AR 被反压可以重叠，不能相加。
    require(0 <= r["lsu_busy"] <= r["cycles"] and 0 <= r["l1_set_block"] <= r["cycles"]
            and 0 <= r["axi_stall"] <= r["axi_busy"] <= r["cycles"]
            and 0 <= r["axi_resp_wait"] <= r["axi_busy"], "LSU 或 AXI 忙周期不符")
    reads, writes = r["axi_rd_txn"], r["axi_wr_txn"]
    require(reads == r["l1_rd_miss"] + r["l1_wr_miss"] and writes == r["l1_wb"]
            and r["axi_rd_beats"] == 8*reads and r["axi_wr_beats"] == 8*writes
            and 1 <= r["axi_rd_peak"] <= min(reads, r["mshr_peak"]) and r["mshr_peak"] <= 4
            and 0 < r["axi_rd_active"] <= r["axi_busy"]
            and max(r["axi_rd_active"], reads) <= r["axi_rd_sum"] <= r["axi_rd_active"]*r["axi_rd_peak"]
            and max(r["axi_rd_sum"] + reads, r["mshr_peak"]) <= r["mshr_sum"] <= r["cycles"]*r["mshr_peak"]
            and 0 <= r["mshr_block"] <= r["mshr_full"] <= min(r["cycles"], r["mshr_sum"]),
            "L1 或 AXI 在途计数不符")


def read_samples(path, info, case, repeat):
    with path.open() as src:
        rows = [check(row, info, case, i) for i, row in enumerate(csv.DictReader(src))]
    require(len(rows) == repeat > 0, f"{path} 样本数不符")
    return rows


def summarize(rows, info, case):
    def mid(key):
        return median(r[key] for r in rows)

    result = {k: info[k] for k in ("shape", "bank", "mhz", "xclbin_sha256")}
    result.update({k: case[k] for k in ("program", "threads", "image_sha256")})
    result.update(samples=len(rows), cycles=mid("cycles"), core_us=round(mid("cycles")/info["mhz"], 3))
    for name in ("h2d", "launch", "d2h", "e2e"):
        result[name + "_us"] = round(mid(name + "_ns")/1000, 3)
    for key in ("cycles", "e2e_ns"):
        values = sorted(r[key] for r in rows)
        for p in (10, 90):
            result[f"{key}_p{p}"] = values[(len(rows)-1)*p//100]
    for key in ("checked", "h2d_bytes", "d2h_bytes", *FIXED, "replay", "replay_dep", "replay_slot",
                "replay_fence", "stall_no_warp", "stall_pipe", "stall_mem",
                "stall_mixed", "flush_cycles", "axi_rd_txn", "axi_wr_txn", "axi_rd_peak", "mshr_peak",
                "mshr_full", "mshr_block", "l1_set_block"):
        result[key] = mid(key)
    result["rd_mean"] = round(median(r["axi_rd_sum"]/r["axi_rd_active"] for r in rows), 4)
    result["read_cycles"] = round(median(r["axi_rd_sum"]/r["axi_rd_txn"] for r in rows), 3)
    return result


def write_csv(path, rows):
    with path.open("x", newline="") as dst:
        writer = csv.DictWriter(dst, fieldnames=rows[0].keys(), lineterminator="\n")
        writer.writeheader()
        writer.writerows(rows)


def traffic(before, after, rows, launches):
    actual = tuple(a - b for a, b in zip(after, before))
    expected = tuple(sum(r[k] for r in rows)*launches for k in ("h2d_bytes", "d2h_bytes"))
    require(actual == expected, f"XRT DMA 字节数 {actual} 与主机提交量 {expected} 不同")
    return actual


def invoke(out, name, cmd):
    path = out / (name + ".log")
    with path.open("w") as log:
        result = subprocess.run(cmd, stdout=log, stderr=subprocess.STDOUT)
    if result.returncode:
        raise SystemExit(f"{name} 失败，见 {path}\n{path.read_text()}")


def examine(out, name, info):
    path = out / (name + ".json")
    invoke(out, name, ["xrt-smi", "examine", "-r", "platform", "memory", "dynamic-regions",
                       "--format", "JSON", "--output", path])
    return platform(path, info)


def run(args):
    info = json.loads((args.link / "audit/manifest.json").read_text())
    require("cus" not in info, "多 CU 镜像请用 grid_bench.py")
    placed_slr(info)
    image = args.link / "skein.xclbin"
    require(min(info["wns"], info["whs"], info["wpws"]) >= 0 and info["mhz"] > 0
            and digest(image) == info["xclbin_sha256"],
            "镜像哈希或时序未通过")
    cases = list(programs(args.build, info["shape"], args.suite))
    out = args.out
    out.mkdir(parents=True)
    host = [HOST, "--xclbin", image]

    invoke(out, "smoke", host + ["--smoke"])
    before = examine(out, "before", info)
    rows = []
    for binary, case in cases:
        name = f"{case['threads']}-{case['program']}"
        csv_path = out / f"{name}.csv"
        extra = ["--random-first"] if args.warmup and case["workload"] == "sgemm64" else []
        invoke(out, name, host + ["--image", binary, "--bdim", str(case["threads"]), "--workload", case["workload"],
                                  "--stats", "--warmup", str(args.warmup), "--repeat", str(args.repeat),
                                  "--csv", csv_path] + extra)
        try:
            row = summarize(read_samples(csv_path, info, case, args.repeat), info, case)
        except ValueError as error:
            raise ValueError(f"{csv_path} {error}") from error
        rows.append(row)
        print(f"{name} PASS  核内 {row['core_us']:.3f} µs  端到端 {row['e2e_us']:.3f} µs", flush=True)
    after = examine(out, "after", info)
    dma = traffic(before, after, rows, args.repeat + args.warmup)
    write_csv(out / "summary.csv", rows)
    record = dict(link=info, host_sha256=digest(HOST), warmup=args.warmup, repeat=args.repeat,
                  dma_bytes=dma, cases=[case for _, case in cases],
                  samples={f.name: digest(f) for f in sorted(out.iterdir()) if f.suffix in (".csv", ".json")})
    (out / "run.json").write_text(json.dumps(record, indent=2) + "\n")
    print(f"{out} 完成，含预热的 DMA 字节数 {dma}")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("link", type=Path, help="含 skein.xclbin 和 audit/manifest.json 的目录")
    parser.add_argument("build", type=Path, help="make bench-shapes 的 BUILD 目录")
    parser.add_argument("out", type=Path, help="新建的板测输出目录")
    parser.add_argument("--warmup", type=int, default=5)
    parser.add_argument("--repeat", type=int, default=51)
    add_suite(parser)
    args = parser.parse_args()
    if not (1 <= args.repeat <= 65535 and 0 <= args.warmup <= 65535):
        parser.error("请检查预热与正式样本次数")
    try:
        run(args)
    except (OSError, ValueError, KeyError) as error:
        sys.exit(f"板测失败，{error}")
