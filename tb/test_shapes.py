"""检查扫描口和性能计数是否覆盖 SHAPE 声明的全部线程。用法见 make shapes。"""

import json
import os
from pathlib import Path
import subprocess
import sys

from lsu_masks import check_masks
from global_masks import check_global


def check(output, shape, tb):
    lanes, warps = map(int, shape.split("x"))
    capacity = lanes * warps
    spec = json.loads(subprocess.check_output([tb, "--print-shape"]))
    if (spec["warpsz"], spec["nwarp"], spec["max_block_dim"]) != (lanes, warps, capacity):
        raise ValueError(f"{shape} 报告了错误的 SHAPE {spec}")

    # 所有 warp 都要活跃，避免“读错了一个本来就是 0 的寄存器”碰巧通过。
    output.mkdir(parents=True, exist_ok=True)
    header = f"warpsz = {lanes}\nnwarp = {warps}\nblock_dim = {capacity}\n"
    programs = Path("cases").resolve()
    (output / "ids.toml").write_text(header + f"""
program = "{programs}/directed/sreg.s"
[sreg]
ARG0 = 42
PTR_C = 0x3000
[expect]
status = "OK"
barriers = 1
""")
    # 末尾有部分未激活的 lane，覆盖谓词、访存和真实的数据回写。
    (output / "vec.toml").write_text(header + f"""
program = "{programs}/kernels/vecadd/vecadd.s"
[sreg]
PTR_A = 0x1000
PTR_B = 0x2000
PTR_C = 0x3000
ARG0 = 65
[[init]]
space = "gmem"
addr = 0x1000
gen = "vecadd_a"
args = {{ n = 65 }}
[[init]]
space = "gmem"
addr = 0x2000
gen = "vecadd_b"
args = {{ n = 65 }}
[[check]]
space = "gmem"
addr = 0x3000
words = 66
[expect]
status = "OK"
""")
    (output / "last.s").write_text(f"""
    SREAD r1, S_WID
    ADDI r1, r1, -{warps - 1}
    BRNZ r1, ok
    LDG r2, [r0+1]
ok: EXIT
""")
    (output / "last.toml").write_text(header + """
program = "last.s"
[expect]
status = "UNALIGNED"
""")
    # 步长为一个 bank 组，所有地址落在 bank 0 的不同字。每个 warp 屏蔽 lane 0。
    shift = (4 * lanes).bit_length() - 1
    (output / "perf.s").write_text(f"""
    SREAD r1, S_TID
    SREAD r2, S_LANEID
    CMP.NE p0, r2, r0
    SHLI r3, r1, {shift}
    @p0 STS [r3], r1
    @p0 LDS r4, [r3]
    @p0 FMA r5, r4, r4
    EXIT
""")
    (output / "perf.toml").write_text(header + """
program = "perf.s"
[expect]
status = "OK"
""")

    # 奇偶 lane 分别访问同一 bank 的两个字。屏蔽最高 lane 后，两个字的赢家不同。
    # 只有两个 lane 时保留全部，保证两个字都初始化。
    # r8 的第二次读既依赖旧值又覆盖它，r9 的第二次读只覆盖。
    active = lanes - 1 if lanes > 2 else lanes
    (output / "alias.s").write_text(f"""
    SREAD r1, S_TID
    SREAD r2, S_LANEID
    SREAD r3, S_WID
    SHLI r3, r3, 8
    ANDI r4, r2, 1
    SHLI r4, r4, {shift}
    ADD r4, r4, r3
    LI r5, {active}
    CMP.LT p0, r2, r5
    @p0 STS [r4], r1
    LDS r6, [r4]
    ADDI r7, r0, -1
    @p0 LDS r7, [r4]
    STS [r3+192], r4
    LDS r8, [r3+192]
    LDS r8, [r8]
    LDS r9, [r3]
    LDS r9, [r3+192]
    ADDI r10, r9, 1
    EXIT
""")
    (output / "alias.toml").write_text(header + """
program = "alias.s"
[expect]
status = "OK"
""")

    # 逐寄存器、谓词及内存比对由已有 runner 执行。只传本轮生成的文件。
    runner = [
        os.environ.get("CARGO", "cargo"), "run", "--quiet", "--manifest-path",
        "tools/Cargo.toml", "--bin", "skein-case", "--", "--require-all",
        "--rtl-tb", tb,
    ]
    subprocess.run([
        *runner, "--work-dir", output,
        output / "ids.toml", output / "vec.toml", output / "last.toml", output / "perf.toml",
        output / "alias.toml",
    ], check=True)
    # 独立验证物理编号，不依赖黄金模型的 TID 实现或同一条位宽公式。
    state = json.loads((output / "ids/state.json").read_text())
    for wid in range(warps):
        for lane in range(lanes):
            actual = state["warps"][wid]["gpr"][lane][1:6]
            expected = [wid * lanes + lane, lane, wid, lanes, warps]
            if actual != expected:
                raise ValueError(f"{shape} w{wid} lane{lane} 读到 {actual}，应为 {expected}")
    last = json.loads((output / "last/state.json").read_text())
    if last["fault"] != {"wid": warps - 1, "pc": 4}:
        raise ValueError(f"{shape} 末 warp 异常坐标错误 {last['fault']}")
    # 5 条全掩码，3 条只执行 lanes-1 个 lane。第一轮不算额外轮。
    perf = json.loads((output / "perf/state.json").read_text())["perf"]
    expected_counts = {
        "active_lanes": (8 * lanes - 3) * warps,
        "fma_lanes": (lanes - 1) * warps,
        "lds_replay": (lanes - 2) * warps,
        "sts_replay": (lanes - 2) * warps,
    }
    for key, want in expected_counts.items():
        if perf[key] != want:
            raise ValueError(f"{shape} {key} 期望 {want}，读到 {perf[key]}")
    alias = json.loads((output / "alias/state.json").read_text())
    for wid, warp in enumerate(alias["warps"]):
        odd = wid * lanes + (active // 2 * 2 - 1)
        even = wid * lanes + ((active - 1) // 2 * 2)
        pointer = 256 * wid + 4 * lanes
        for lane, regs in enumerate(warp["gpr"]):
            winner = odd if lane % 2 else even
            masked = 0xffff_ffff if lane >= active else winner
            expected = [winner, masked, odd, pointer, pointer + 1]
            if regs[6:11] != expected:
                raise ValueError(f"{shape} w{wid} lane{lane} 别名读写 {regs[6:11]}，应为 {expected}")
    for key, count in dict(lds_txn=6, sts_txn=2, lds_replay=2, sts_replay=1).items():
        if alias["perf"][key] != count * warps:
            raise ValueError(f"{shape} 别名用例 {key} 应为 {count * warps}")
    print(f"{shape} 全部 {capacity} 个线程编号、末 warp 异常坐标、共享访存和性能计数正确", flush=True)
    check_masks(output / "masks", runner, lanes, warps)
    check_global(output / "global", runner, lanes, warps)


if __name__ == "__main__":
    for arg in sys.argv[2:]:
        name, binary = arg.split("=", 1)
        check(Path(sys.argv[1]) / name, name, binary)
