"""用真实 RTL 计数和合成的主机字段测试板测检查器。无需 XRT，不生成任何板测样本。"""

import json
from pathlib import Path
import sys
from tempfile import TemporaryDirectory

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "sw/tests"))
from board_bench import check, programs, summarize, traffic
from compare_board import CONFIGS, add_speedups, check_groups
from replay_board import delays, simulate


def check_comparisons():
    shapes = {(b, s, 150): 3 for b, s in CONFIGS}
    pair = {(b, "8x4", f): 3 for b in (1, 2) for f in (150, 200)}
    check_groups(shapes, False)
    check_groups(pair, True)
    missing = pair.copy()
    del missing[2, "8x4", 150]
    for counts, paired in ((shapes, True), (pair, False), (missing, True),
                           ({**shapes, (1, "4x4", 200): 3}, False), ({**pair, (1, "8x4", 150): 2}, True)):
        try:
            check_groups(counts, paired)
        except ValueError:
            continue
        raise ValueError("未拒绝不完整或混合频率的板测分组")

    # 高频时多花 1/9 的周期，150 → 200 MHz 仍可提速 20%。乱序输入，混入另一线程数。
    rows = [dict(bank=2, shape="8x4", program="test", threads=t, mhz=f, cycles=c, e2e_us=e, cu_lut=u)
            for t, f, c, e, u in ((32, 200, 1000, 10, 120), (16, 150, 1800, 15, 100),
                                   (32, 150, 900, 11, 100), (16, 200, 2400, 15, 120))]
    add_speedups(rows, True)
    if ([r["speedup"] for r in rows] != [1.2, 1, 1, 1]
            or rows[0]["e2e_speedup"] != 1.1 or rows[0]["relative_work_per_lut"] != 1):
        raise ValueError("变频加速比没有按同线程数、实际时间和 LUT 配对")
    same_clock = [rows[2], dict(rows[1], shape="4x4")]
    add_speedups(same_clock, False)
    if [r["speedup"] for r in same_clock] != [2, 1]:
        raise ValueError("同频时应使用 4×4 的时间作为基准")


def check_delays(build):
    # 只用普通向量加反推参数。读写两端取不同值，避免接反后测试仍然通过。
    image, case = next((p, c) for p, c in programs(build, "4x4") if c["program"] == "vecadd_stream")
    with TemporaryDirectory() as tmp:
        simulate(build / "obj_core/tb_core", Path(tmp), {case["program"]: image}, 43, 30)
        perf = json.loads((Path(tmp) / "vecadd_stream/state.json").read_text())["perf"]
    perf["read_cycles"] = perf["axi_rd_sum"] / perf["axi_rd_txn"]
    if delays(build, perf) != (43, 30):
        raise ValueError("读、写延迟重放与标定不符")


def check_samples(build, suite, program_count):
    count = 0
    for shape in ("4x4", "4x8", "8x4"):
        lanes, warps = map(int, shape.split("x"))
        for image, case in programs(build, shape, suite):
            # 轮换 DDR，检查基地址高位，所有时间都只用于检查器的单元测试。
            bank = 1 + count % 2
            info = dict(uuid="test", shape=shape, bank=bank, base=(4+bank) << 36, size=16 << 30,
                        mhz=150, xclbin_sha256="test")
            matrix = case["workload"] == "sgemm64"
            n = 4096 if matrix else 1024
            header = dict(sample=0, uuid="test", lanes=lanes, warps=warps, threads=case["threads"],
                          group=bank, bo_address=info["base"], ptr_a=0x1000, ptr_b=0x6000 if matrix else 0x8000,
                          ptr_c=0x12000 if case["program"] == "vecadd_pad" else 0x10000, checked=n,
                          h2d_bytes=n*12, d2h_bytes=n*4, h2d_ns=3, d2h_ns=1)
            samples = []
            for delay in (0, 20, 80):
                state = image.parents[2] / f"latency-{delay}" / case["program"] / "state.json"
                perf = json.loads(state.read_text())["perf"]
                perf.pop("class")
                launch = perf["cycles"]*10
                sample = dict(header, launch_ns=launch, e2e_ns=launch+4, **perf)
                samples.append(check(sample, info, case, 0))
                count += 1
            # 两轮各 51 个样本，合并后的中位数与“每轮中位数的平均值”不同。
            pooled = [samples[0]]*26 + [samples[1]]*50 + [samples[2]]*26
            summary = summarize(pooled, info, case)
            lo, mid, hi = sorted(r["cycles"] for r in samples)
            if (summary["cycles_p10"], summary["cycles"], summary["cycles_p90"]) != (lo, mid, hi):
                raise ValueError("合并样本的周期分布不符")
            if summary["core_us"] != round(mid/150, 3) or summary["e2e_us"] != (10*mid+4)/1000:
                raise ValueError("核内或端到端时间换算不符")
            traffic((100, 100), (100+n*12*112, 100+n*4*112), [summary], 112)
    # 每次只改一个字段，避免一处检测掩盖另一处。
    counters = ("sample", "lanes", "warps", "threads", "group", "ptr_b", "checked", "h2d_bytes",
                "d2h_bytes", "launch_ns", "e2e_ns", "cycles", "issued", "replay", "active_lanes",
                "fma_lanes", "axi_rd_txn", "axi_wr_txn", "axi_rd_beats", "l1_wb", "drain_cycles")
    errors = {k: sample[k]+1 for k in counters}
    errors.update(uuid="wrong", bo_address=info["base"] - 64, mshr_peak=5,
                  axi_busy=sample["cycles"]+1, lsu_busy=sample["cycles"]+1, l1_set_block=sample["cycles"]+1,
                  axi_stall=sample["axi_busy"]+1, axi_resp_wait=sample["axi_busy"]+1,
                  axi_rd_active=sample["axi_busy"]+1, mshr_sum=sample["cycles"]*sample["mshr_peak"]+1,
                  mshr_full=sample["cycles"]+1, mshr_block=sample["mshr_full"]+1)
    for field, value in errors.items():
        try:
            check({**sample, field: value}, info, case, 0)
        except ValueError:
            continue
        raise ValueError(f"板测检查器接受了错误的 {field}")
    if count != 5*program_count*3:
        raise ValueError(f"应有 5 组 × {program_count} 个程序 × 3 种延迟，实际 {count}")
    print(f"板测检查器通过 {count} 组 RTL 计数和 {len(errors)} 个反例，无需板卡")


if __name__ == "__main__":
    check_comparisons()
    for suite, n in (("main", 8), ("layout", 6), ("schedule", 3)):
        check_samples(Path(sys.argv[1]), suite, n)
    check_delays(Path(sys.argv[1]))
