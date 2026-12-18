"""用 R8 每颗 CU 独跑 vec2048 的计数标定 RTL，检验其它负载，分开测读写多等一拍和取消额外等待的代价。"""

import argparse
import csv
from functools import lru_cache
import json
import os
from pathlib import Path
import subprocess
from tempfile import TemporaryDirectory

from board_bench import digest, require, write_csv
from grid_spec import STRIDE, check_work, kernel


# 每颗核都只处理完整 block，工作量不同的情形按本地 GRID 折算。
SIZES = dict(vec2048=65536, vec4096=65536, batch=16, rows=1)


def case(program):
    n = STRIDE[program] if kernel(program) == "vec" else 1
    return f"{program}-{n}-1-0-1"


def delays(grid, row):
    def reference(delay):
        path = grid/f"latency-{delay}"/case("vec2048")/"state.json"
        return json.loads(path.read_text())["perf"]

    def mean(perf):
        return perf["axi_rd_sum"]/perf["axi_rd_txn"]

    zero, low, high = (reference(t) for t in (0, 20, 80))
    # 四笔读可以重叠，R 返回后还可能等待接收。用两档已知等待测出在途计数的固定部分。
    require(low["axi_rd_peak"] == high["axi_rd_peak"] == float(row["axi_rd_peak"]) == 4
            and abs(mean(high)-mean(low)-60) < 1e-6, "读并发度或标定斜率变化")
    rd = round(20 + float(row["rd_cycles"]) - mean(low))
    # 此布局的 128 条脏行全部在退出时串行写回。扣掉零等待下的扫描和握手成本。
    require(zero["axi_wr_txn"] == 128 and int(row["grid"]) == 32 and
            high["flush_cycles"]-zero["flush_cycles"] == 80*128, "写回标定条件变化")
    wr = round((float(row["flush_cycles"])/32-zero["flush_cycles"])/128)
    require(0 <= rd < 255 and 0 <= wr < 255, "需要给仿真从机留一拍余量")
    return rd, wr


def simulate(build, model, rd, wr):
    grid = build/"grid"
    with TemporaryDirectory() as tmp:
        root = Path(tmp)
        cmd = [os.environ.get("CARGO", "cargo"), "run", "--quiet", "--manifest-path",
               "tools/Cargo.toml", "--bin", "skein-case", "--", "--rtl-tb", build/"obj_8x4/tb_core",
               "--require-all", "--work-dir", root, "--axi-latency", f"{rd},{wr}"]
        run = subprocess.run(cmd + [grid/"cases"/(case(p)+".toml") for p in SIZES],
                             stdout=subprocess.PIPE, text=True)
        require(run.returncode == 0, f"RTL 重放失败，读写等待为 {rd}、{wr} 拍\n{run.stdout}")
        results = {}
        for p in SIZES:
            name = case(p)
            state = json.loads((root/name/"state.json").read_text())
            ref = json.loads((grid/"latency-20"/name/"state.json").read_text())
            require(digest(root/name/(name+".bin")) == model[p]["sha256"] and state["status"] == 0
                    and state["mem"] == ref["mem"], f"{p} 指令、结果或保护区不符")
            perf = state["perf"]
            check_work(dict(perf, words=STRIDE[p], grid=1), p, model)
            results[p] = perf
        return results


def replay(build, source, out):
    with source.open() as f:
        rows = [r for r in csv.DictReader(f) if r["cut"] == "0" and SIZES.get(r["program"]) == int(r["size"])]
    groups = {(r["design"], int(r["mhz"]), int(r["cu"]), r["program"], r["mode"]): r for r in rows}
    require(rows and len(groups) == len(rows), "核计数为空或重复")
    model = json.loads((build/"grid/report.json").read_text())

    @lru_cache(maxsize=None)
    def rtl(rd, wr):
        return simulate(build, model, rd, wr)

    report = []
    units = {k[:3] for k in groups}
    for design, mhz, cu in sorted(units):
        solo = "one" if cu == 1 else "two"
        dual = (design, mhz, 2) in units
        ref = groups[design, mhz, cu, "vec2048", solo]
        rd, wr = delays(build/"grid", ref)
        for p, n in SIZES.items():
            perf = rtl(rd, wr)[p]
            cycles = perf["cycles"]
            result = dict(design=design, mhz=mhz, cu=cu, bank=ref["bank"], program=p, size=n,
                          calibration=int(p == "vec2048"), rd_wait=rd, wr_wait=wr, rtl_block=cycles,
                          extra_rd=rtl(rd+1, wr)[p]["cycles"]-cycles, extra_wr=rtl(rd, wr+1)[p]["cycles"]-cycles,
                          zero_rd_block=rtl(0, wr)[p]["cycles"], zero_wr_block=rtl(rd, 0)[p]["cycles"],
                          zero_both_block=rtl(0, 0)[p]["cycles"])
            for mode in ("solo", "serial", "parallel"):
                if mode != "solo" and not dual:
                    result[mode+"_block"] = result[mode+"_error_pct"] = ""
                    continue
                row = groups[design, mhz, cu, p, solo if mode == "solo" else mode]
                blocks = int(row["grid"])
                require(blocks > 0 and int(row["words"]) == blocks*STRIDE[p] and row["bank"] == ref["bank"]
                        and all(float(row[k]) == blocks*perf[k] for k in
                                ("retired", "active_lanes", "fma_lanes", "axi_rd_txn", "axi_wr_txn")),
                        f"{design} CU{cu} {p} 有尾块或每块工作量不同")
                actual = float(row["cycles"])/blocks
                result[mode+"_block"] = actual
                result[mode+"_error_pct"] = round(100*(cycles/actual-1), 4)
            report.append(result)
    write_csv(out, report)
    print(f"{out} 共 {len(report)} 组，{rtl.cache_info().misses} 对读写等待，每对重放四个满块")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("build", type=Path, help="make grid-check 的 BUILD 目录")
    parser.add_argument("cores", type=Path, help="compare_grid.py 生成的 cores.csv")
    parser.add_argument("out", type=Path, help="新建的逐块对照 CSV")
    args = parser.parse_args()
    replay(args.build, args.cores, args.out)
