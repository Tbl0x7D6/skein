"""从每个 bank 的一项板测估计读写等待，用固定延迟重跑其余程序。无需 XRT。"""

import argparse
import csv
import json
import os
from pathlib import Path
from statistics import median
import subprocess

from board_bench import digest, programs, require, write_csv
from compare_board import CONFIGS


def delays(build, reference):
    # 只有这项 4×4 普通向量加用于标定。读串行，64 条脏行全部在退出时串行写回。
    # 从 AR 到最早 R 有一拍。写端用零延迟的冲刷周期扣掉扫描与状态机的固定成本。
    path = build / "bench/latency-0/vecadd_stream/state.json"
    zero = json.loads(path.read_text())["perf"]
    require(zero["axi_rd_sum"] == zero["axi_rd_txn"] == 192 and zero["axi_wr_txn"] == 64
            and float(reference["axi_rd_peak"]) == 1 and float(reference["axi_rd_txn"]) == 192
            and float(reference["axi_wr_txn"]) == 64, "标定程序的读并发度或行数不符")
    rd = round(float(reference["read_cycles"]) - 1)
    wr = round((float(reference["flush_cycles"]) - zero["flush_cycles"]) / 64)
    require(0 <= rd <= 255 and 0 <= wr <= 255, "超出仿真从机的延迟范围")
    return rd, wr


def simulate(tb, folder, images, rd, wr):
    inputs = []
    for name, image in images.items():
        path = image.parents[2] / "programs" / f"{name}.toml"
        if name == "vecadd_stream" and not path.exists():
            # 4 lane、16 线程直接使用原始用例。
            path = Path("cases/bench/vecadd_stream/vecadd_stream.toml")
        inputs.append(path)
    subprocess.run([os.environ.get("CARGO", "cargo"), "run", "--quiet", "--manifest-path",
                    "tools/Cargo.toml", "--bin", "skein-case", "--", "--require-all", "--rtl-tb", tb,
                    "--work-dir", folder, "--axi-latency", f"{rd},{wr}", *inputs], check=True)


def memory_inputs(folder):
    return {p.name: digest(p) for p in folder.glob("*.gmem.*.bin")}


def replay(build, source, out, layout=False):
    with source.open() as f:
        rows = list(csv.DictReader(f))
    board = {(int(r["bank"]), r["shape"], int(r["threads"]), r["program"]): r for r in rows}
    cases = {s: list(programs(build, s, layout)) for s in ("4x4", "4x8", "8x4")}
    expected = {(b, s, c["threads"], c["program"]) for b, s in CONFIGS for _, c in cases[s]}
    require(len(rows) == len(board) and set(board) == expected and len({r["mhz"] for r in rows}) == 1,
            "需要同频的六组板测，每个程序和线程数恰好一份")
    out.mkdir(parents=True)
    results = []
    for bank in (1, 2):
        rd, wr = delays(build, board[bank, "4x4", 16, "vecadd_stream"])
        errors = []
        for shape, group in cases.items():
            tb = build / ("obj_core" if shape == "4x4" else f"obj_{shape}") / "tb_core"
            for threads in sorted({c["threads"] for _, c in group}):
                folder = out / f"d{bank}-{shape}-{threads}"
                images = {c["program"]: p for p, c in group if c["threads"] == threads}
                simulate(tb, folder, images, rd, wr)
                for name, image in images.items():
                    ref = board[bank, shape, threads, name]
                    require(digest(folder / name / image.name) == ref["image_sha256"] == digest(image),
                            f"{folder}/{name} 与板测使用的指令不同")
                    require(memory_inputs(folder / name) == memory_inputs(image.parent),
                            f"{folder}/{name} 与原始 RTL 输入不同")
                    state = json.loads((folder / name / "state.json").read_text())
                    require(f"{state['warpsz']}x{state['nwarp']}" == shape
                            and len(state["warps"]) * state["warpsz"] == threads, "重放使用了不同的硬件或线程数")
                    perf = state["perf"]
                    measured = float(ref["cycles"])
                    error = 100 * (perf["cycles"] / measured - 1)
                    calibration = shape == "4x4" and name == "vecadd_stream"
                    if not calibration:
                        errors.append(abs(error))
                    results.append(dict(bank=bank, shape=shape, threads=threads, program=name,
                                        calibration=calibration, rd=rd, wr=wr, board_cycles=measured,
                                        rtl_cycles=perf["cycles"], error_percent=round(error, 4),
                                        rtl_reads=perf["axi_rd_txn"], board_reads=ref["axi_rd_txn"],
                                        rtl_writes=perf["axi_wr_txn"], board_writes=ref["axi_wr_txn"]))
        print(f"DDR[{bank}] 额外等待 R={rd} B={wr}，其余 {len(errors)} 组的周期相对误差绝对值"
              f"中位数 {median(errors):.2f}%，最大 {max(errors):.2f}%", flush=True)
    write_csv(out / "report.csv", results)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("build", type=Path, help="make board-check 的 BUILD 目录")
    parser.add_argument("source", type=Path, help="compare_board.py 的板测 CSV")
    parser.add_argument("out", type=Path, help="新建的重放目录")
    parser.add_argument("--layout", action="store_true", help="重放单独的矩阵读写分工实验")
    args = parser.parse_args()
    replay(args.build, args.source, args.out, args.layout)
