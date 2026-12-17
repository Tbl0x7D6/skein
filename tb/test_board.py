"""用真实 RTL 计数和合成的主机字段测试板测检查器。无需 XRT，不生成任何板测样本。"""

import json
from pathlib import Path
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "sw/tests"))
from board_bench import check, programs


def check_samples(build):
    count = 0
    for shape in ("4x4", "4x8", "8x4"):
        lanes, warps = map(int, shape.split("x"))
        for image, case in programs(build, shape):
            # 轮换 DDR，检查基地址高位，所有时间都只用于检查器的单元测试。
            bank = 1 + count % 2
            info = dict(uuid="test", shape=shape, bank=bank, base=(4+bank) << 36, size=16 << 30, mhz=150)
            matrix = case["workload"] == "sgemm64"
            n = 4096 if matrix else 1024
            header = dict(sample=0, uuid="test", lanes=lanes, warps=warps, threads=case["threads"],
                          group=bank, bo_address=info["base"], ptr_a=0x1000, ptr_b=0x6000 if matrix else 0x8000,
                          ptr_c=0x12000 if case["program"] == "vecadd_pad" else 0x10000, checked=n,
                          h2d_bytes=n*12, d2h_bytes=n*4, h2d_ns=3, d2h_ns=1)
            for delay in (0, 20, 80):
                state = image.parents[2] / f"latency-{delay}" / case["program"] / "state.json"
                perf = json.loads(state.read_text())["perf"]
                perf.pop("class")
                launch = perf["cycles"]*10
                sample = dict(header, launch_ns=launch, e2e_ns=launch+4, **perf)
                check(sample, info, case, 0)
                count += 1
    # 每次只改一个字段，避免一处检测掩盖另一处。
    counters = ("sample", "lanes", "warps", "threads", "group", "ptr_b", "checked", "h2d_bytes",
                "d2h_bytes", "launch_ns", "e2e_ns", "cycles", "issued", "replay", "active_lanes",
                "fma_lanes", "axi_rd_txn", "axi_wr_txn", "axi_rd_beats", "l1_wb", "drain_cycles")
    errors = {k: sample[k]+1 for k in counters}
    errors.update(uuid="wrong", bo_address=info["base"] - 64, mshr_peak=5)
    for field, value in errors.items():
        try:
            check({**sample, field: value}, info, case, 0)
        except ValueError:
            continue
        raise ValueError(f"板测检查器接受了错误的 {field}")
    if count != 120:
        raise ValueError(f"应有 5 组 × 8 个程序 × 3 种延迟，实际 {count}")
    print(f"板测检查器通过 {count} 组 RTL 计数和 {len(errors)} 个反例，无需板卡")


if __name__ == "__main__":
    check_samples(Path(sys.argv[1]))
