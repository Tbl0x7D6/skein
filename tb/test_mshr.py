"""核对 4×4 的 1/2/4 个 MSHR 实验。由 make mshr 在各深度对拍后调用。"""

import csv
import json
import os
from pathlib import Path
import subprocess
import sys

from global_masks import check_global


DEPTHS = (1, 2, 4)


def trace(binary, folder, depth, rd, wr):
    """重放同一份镜像，用外部握手复算占用，并拆开读和写的额外延迟。"""
    path = folder / "latency-80/vecadd_lines"
    name = "lines" if rd == wr else f"lines-r{rd}-w{wr}"
    log, result = folder / f"{name}.csv", folder / f"{name}.json"
    log.unlink(missing_ok=True)
    result.unlink(missing_ok=True)
    subprocess.run([
        binary, "--image", path / "vecadd_lines.bin", "--bdim", "16",
        "--axi-rd-latency", str(rd), "--axi-wr-latency", str(wr),
        "--set", "PTR_A=0x1000", "--set", "PTR_B=0x8000", "--set", "PTR_C=0x10000",
        "--set", "ARG0=1024", "--gmem-init", "0x1000", path / "vecadd_lines.gmem.0.bin",
        "--gmem-init", "0x8000", path / "vecadd_lines.gmem.1.bin",
        "--mem-window", "gmem", "0x10000", "1024", "--dump-lsu", log, "--dump-state", result,
    ], check=True)
    state = json.loads(result.read_text())
    original = json.loads((path / "state.json").read_text())
    if (any(state[k] != original[k] for k in ("status", "warps", "mem"))
            or (rd == wr and state["perf"] != original["perf"])):
        raise ValueError(f"{log} 重放与对拍结果不一致")

    # tb_axi_mem 在这里始终接收 AR。地址寄存器里的读已经占用 MSHR，
    # 总线在途要从下一拍才开始计。此程序所有脏行都在结束扫描时写回。
    live = 0
    counts = dict(axi_rd_txn=0, axi_rd_peak=0, axi_rd_active=0, axi_rd_sum=0,
                  mshr_peak=0, mshr_sum=0, mshr_full=0, mshr_block=0,
                  l1_set_block=0, axi_resp_wait=64*wr)
    with log.open() as stream:
        for cycle, row in enumerate(csv.DictReader(stream)):
            ar, r = int(row["ar"]), int(row["r"])
            slots = live + ar
            if (int(row["cycle"]) != cycle or int(row["pending"]) != live or r > live
                    or int(row["mshr"]) != slots or slots > depth):
                raise ValueError(f"{log} 第 {cycle} 拍 AR/R 和占用不符")
            counts["axi_rd_txn"] += ar
            counts["axi_rd_peak"] = max(live, counts["axi_rd_peak"])
            counts["axi_rd_active"] += (live > 0)
            counts["axi_rd_sum"] += live
            counts["mshr_peak"] = max(slots, counts["mshr_peak"])
            counts["mshr_sum"] += slots
            counts["mshr_full"] += (slots == depth)
            counts["mshr_block"] += int(row["mshr_block"])
            counts["l1_set_block"] += int(row["set_block"])
            counts["axi_resp_wait"] += int(row["r_wait"])
            live += ar - r
    p = state["perf"]
    if live or counts["axi_rd_txn"] != 192 or p["axi_wr_txn"] != 64:
        raise ValueError(f"{log} 缺失或多余的读写事务")
    for key, n in counts.items():
        if n != p[key]:
            raise ValueError(f"{log} {key} 逐拍合计 {n}，硬件返回 {p[key]}")
    return p["cycles"]


def compare(build):
    out = build / "mshr"
    rows = []
    reference = {}
    split = []
    for depth in DEPTHS:
        folder = out / str(depth)
        binary = build / f"obj_mshr{depth}/tb_core"
        runner = [os.environ.get("CARGO", "cargo"), "run", "--quiet", "--manifest-path",
                  "tools/Cargo.toml", "--bin", "skein-case", "--", "--require-all", "--rtl-tb", binary]
        check_global(folder / "global", runner, 4, 4)
        zero = json.loads((folder / "latency-0/vecadd_lines/state.json").read_text())["perf"]["cycles"]
        read, write, both = (trace(binary, folder, depth, rd, wr)
                             for rd, wr in ((80, 0), (0, 80), (80, 80)))
        if write - zero != 64 * 80 or both - read != write - zero:
            raise ValueError(f"{folder} 64 笔结束写回应单独贡献 64×80 拍")
        split.append(f"| {depth} | {zero} | {read} | {write} | {both} | {read-zero} | {write-zero} |")
        with (folder / "report.csv").open() as stream:
            group = list(csv.DictReader(stream))
        if {r["delay"] for r in group if r["program"] == "vecadd_lines"} != {"0", "20", "80"}:
            raise ValueError(f"{folder} 延迟对照缺项")
        for row in group:
            name, delay = row["program"], int(row["delay"])
            path = folder / f"latency-{delay}" / name
            image = (path / f"{name}.bin").read_bytes()
            if image != reference.setdefault(name, image):
                raise ValueError(f"{path} 各组程序镜像不一致")
            peak, used = int(row["axi_rd_peak"]), int(row["mshr_peak"])
            if not peak <= used <= depth:
                raise ValueError(f"{path} 在途数超界")
            if name == "vecadd_lines" and delay > 0:
                if peak != depth or not int(row["mshr_full"]) or bool(int(row["mshr_block"])) != (depth < 4):
                    raise ValueError(f"{path} 独立行没有按设计填满队列或产生反压")
            if name == "vecadd_stream" and peak != 1:
                raise ValueError(f"{path} 同一行的请求出现重复填充")
            rows.append(dict(depth=depth, **row))

    rows.sort(key=lambda r: (r["program"], int(r["delay"]), r["depth"]))
    with (out / "report.csv").open("w", newline="") as stream:
        writer = csv.DictWriter(stream, fieldnames=rows[0].keys())
        writer.writeheader()
        writer.writerows(rows)
    lines = [
        "# 4×4 全局访存并发",
        "",
        "峰值和均值按 AXI 上已握手但未收到 R 的读计算。均值的分母只含至少有一笔读的拍。",
        "带宽用外部事务数乘 64 B，除以包含结束写回在内的总周期。详细计数见 report.csv。",
        "",
        "| 程序 | 延迟 | 项数 | 周期 | 读峰值 | 读均值 | 满拍 | 满且阻塞 | 索引阻塞 | 读 B/拍 | 写 B/拍 |",
        "|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|",
    ]
    for row in rows:
        if int(row["axi_rd_txn"]):
            lines.append(
                "| {program} | {delay} | {depth} | {cycles} | {axi_rd_peak} | {rd_mean} | {mshr_full}"
                " | {mshr_block} | {l1_set_block} | {rd_bytes_per_cycle} | {wr_bytes_per_cycle} |".format(**row)
            )
    lines.extend([
        "", "## vecadd_lines 拆开读写延迟", "",
        "表头 R 和 B 后的数字分别表示读和写响应的额外延迟，单位均为拍。", "",
        "| 项数 | R0 B0 | R80 B0 | R0 B80 | R80 B80 | 读增加 | 写增加 |",
        "|---|---:|---:|---:|---:|---:|---:|",
        *split,
    ])
    (out / "report.md").write_text("\n".join(lines) + "\n")
    print(f"全局访存并发对照通过，报告见 {out}/report.md 和 report.csv")


if __name__ == "__main__":
    compare(Path(sys.argv[1]))
