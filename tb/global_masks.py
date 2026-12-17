"""用带谓词、分散地址的 LDG/STG 检查回写标签、载荷保留以及同索引替换。"""

import json
import random
import subprocess


TURNS = 64
BASE = (0x8000, 0xC000)  # 两个区间同索引
SEEDS = (17, 8039)
DELAYS = (0, 7, 20, 80, 255)


def generate(folder, lanes, warps, seed):
    name = f"global{seed}"
    rng = random.Random(seed + lanes * warps)
    threads = lanes * warps
    size = 16 * (4 + lanes * warps)
    data = [[rng.getrandbits(32) for _ in range(size)] for _ in BASE]
    initial = [words.copy() for words in data]
    addresses = []
    sums = [[0, 0] for _ in range(threads)]
    full = (1 << lanes) - 1

    for turn in range(TURNS):
        for w in range(warps):
            mask = ((turn * warps + w) & full) if seed == SEEDS[0] else rng.randrange(full + 1)
            if seed != SEEDS[0] and turn % 8 == 0:
                mask = full
            # 相邻 warp 可写同一行的不同字。其它模式每个 warp 独占若干行，
            # 避免用黄金模型的调度次序规定有数据竞争的结果。
            targets = []
            for lane in range(lanes):
                tid = w * lanes + lane
                region = (turn + w) % 2
                line = 4 + w * lanes
                kind = turn % 8
                if kind < 2:
                    index = tid
                    region = turn % 2
                elif kind == 2:
                    index = 16 * line + 15                 # 同址广播，最高活跃 lane 胜出
                elif kind == 3:
                    index = 16 * line + 15 * (lane % 2)    # 横跨整行，中间有空 beat
                elif kind == 4:
                    index = 16 * (line + lane) + lane      # 每个 lane 一行
                else:
                    region = rng.randrange(2)
                    index = 16 * line + rng.randrange(16 * (kind - 4))
                enabled = (mask >> lane) & 1
                addresses.append(BASE[region] + 4 * index + enabled)
                targets.append((region, index, enabled))
                if enabled:
                    data[region][index] = 1 + tid + 32 * turn
            for lane, (region, index, enabled) in enumerate(targets):
                row = sums[w * lanes + lane]
                value = data[region][index]
                row[0] = (row[0] + value) & 0xFFFF_FFFF
                row[1] = (row[1] + (value if enabled else -1)) & 0xFFFF_FFFF

    # 地址低位是谓词。奇偶 warp 使用不同目的寄存器，-1 检查未激活 lane。
    (folder / f"{name}.s").write_text(f"""\
    SREAD r1, S_TID
    SHLI r2, r1, 2
    ADDI r3, r1, 1
    LI r4, {TURNS}
    SREAD r12, S_WID
    ANDI r12, r12, 1
loop:
    LDG r5, [r2]
    ANDI r6, r5, 1
    SUB r5, r5, r6
    CMP.NE p0, r6, r0
    @p0 STG [r5], r3
    LDG r7, [r5]
    ADD r10, r10, r7
    BRNZ r12, odd
    ADDI r8, r0, -1
    @p0 LDG r8, [r5]
    ADD r11, r11, r8
    JMP next
odd:
    ADDI r9, r0, -1
    @p0 LDG r9, [r5]
    ADD r11, r11, r9
next:
    ADDI r2, r2, {threads * 4}
    ADDI r3, r3, 32
    ADDI r4, r4, -1
    BRNZ r4, loop
    BAR
    EXIT
""")
    case = folder / f"{name}.toml"
    text = f"""program = "{name}.s"
warpsz = {lanes}
nwarp = {warps}
block_dim = {threads}
gmem_base = 0x123450000
max_cycles = 4000000
[[init]]
space = "gmem"
addr = 0
words = {addresses}
"""
    for base, words in zip(BASE, initial):
        text += f"""[[init]]
space = "gmem"
addr = {base}
words = {words}
[[check]]
space = "gmem"
addr = {base}
words = {size}
"""
    case.write_text(text + '[expect]\nstatus = "OK"\nbarriers = 1\n')
    return case, (data, sums)


def check_global(folder, runner, lanes, warps):
    folder.mkdir(parents=True, exist_ok=True)
    cases = dict(generate(folder, lanes, warps, seed) for seed in SEEDS)
    for delay in DELAYS:
        out = folder / str(delay)
        for case in cases:
            (out / case.stem / "state.json").unlink(missing_ok=True)
        subprocess.run([*runner, "--work-dir", out, "--axi-latency", str(delay), *cases], check=True)
        for case, (memory, sums) in cases.items():
            path = out / case.stem / "state.json"
            state = json.loads(path.read_text())
            results = [regs[10:12] for warp in state["warps"] for regs in warp["gpr"]]
            windows = [dict(space="gmem", addr=addr, words=words) for addr, words in zip(BASE, memory)]
            if results != sums or state["mem"] != windows:
                raise ValueError(f"{path} 分散访存的逐 lane 校验和或写回窗口错误")
    print(f"{lanes}×{warps} 全局访存通过 {len(SEEDS)*len(DELAYS)} 组掩码、分组和替换检查")
