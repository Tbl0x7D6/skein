"""用每个 warp 独占的共享内存区检查广播、同址写和 bank 冲突。由 make shapes 调用。"""

from collections import Counter
import json
import random
import subprocess


TURNS = 64
SEEDS = (8, 1103, 91237, 111111)


def generate(folder, lanes, warps, groups, seed):
    threads = lanes * groups
    name = f"w{groups}seed{seed}"
    rng = random.Random(seed + lanes * warps * groups)
    smem = [rng.randrange(1 << 30) for _ in range(64 * warps)]
    start = smem.copy()
    sums = [0] * threads
    gmem = []
    perf = Counter()
    full = (1 << lanes) - 1

    for turn in range(TURNS):
        for wid in range(groups):
            # 第一组按编号枚举掩码。8×4 满载时 64 次循环恰好走完 256 个掩码。
            if seed == SEEDS[0]:
                mask = (turn * groups + wid) & full
            else:
                mask = rng.randrange(full + 1)
                if turn % 11 < 2:
                    mask = full if turn % 11 else 0
            # 在同址、同 bank 的几个字、不同 bank 和任意地址间轮换。
            stride = lanes if turn % 6 in (1, 2) else 1
            size = min((1, 3, 6, lanes, 32, 64)[turn % 6], 64 // stride)
            indices = [64 * wid + stride * rng.randrange(size) for _ in range(lanes)]
            active = [i for i in range(lanes) if mask & (1 << i)]
            # 低位携带该 lane 的谓词，内核先分离它，再用对齐的字节地址访存。
            gmem.extend(4 * word + ((mask >> i) & 1) for i, word in enumerate(indices))
            for i in active:  # 顺序写，最高活跃 lane 的值最后留下。
                smem[indices[i]] = 1 + wid * lanes + i + 32 * turn
            for i, word in enumerate(indices):
                tid = wid * lanes + i
                sums[tid] = (sums[tid] + smem[word] * (1 + (i in active))) & 0xffff_ffff
            # 每个 bank 每轮能服务一个不同的字，最忙 bank 决定总轮数。
            for op, enabled in (("sts", active), ("lds", range(lanes)), ("lds", active)):
                if enabled:
                    words = {indices[i] for i in enabled}
                    banks = Counter(word % lanes for word in words)
                    perf[op + "_txn"] += 1
                    perf[op + "_replay"] += max(banks.values()) - 1

    (folder / f"{name}.s").write_text(f"""\
    SREAD r1, S_TID
    SHLI r2, r1, 2
    ADDI r3, r1, 1
    LI r4, {TURNS}
loop:
    LDG r5, [r2]
    ANDI r6, r5, 1
    SUB r5, r5, r6
    CMP.NE p0, r6, r0
    @p0 STS [r5], r3
    LDS r7, [r5]
    ADDI r2, r2, {threads * 4}
    ADD r10, r10, r7
    ADDI r7, r0, 0
    @p0 LDS r7, [r5]
    ADDI r3, r3, 32
    ADD r10, r10, r7
    ADDI r4, r4, -1
    BRNZ r4, loop
    BAR
    EXIT
""")
    case = folder / f"{name}.toml"
    case.write_text(f"""program = "{name}.s"
warpsz = {lanes}
nwarp = {groups}
block_dim = {threads}
[[init]]
space = "smem"
addr = 0
words = {start}
[[init]]
space = "gmem"
addr = 0
words = {gmem}
[[check]]
space = "smem"
addr = 0
words = {len(start)}
[expect]
status = "OK"
barriers = 1
""")
    return case, (smem, sums, perf)


def check_masks(output, runner, lanes, warps):
    output.mkdir(parents=True, exist_ok=True)
    cases = dict(generate(output, lanes, warps, groups, seed)
                 for groups in sorted({1, warps - 1, warps}) for seed in SEEDS)
    for delay in (0, 7, 20, 80, 255):
        work = output / str(delay)
        for case in cases:
            (work / case.stem / "state.json").unlink(missing_ok=True)
        result = subprocess.run([*runner, "--axi-latency", str(delay), "--work-dir", work, *cases],
                                stdout=subprocess.PIPE, text=True)
        if result.returncode:
            print(result.stdout)
            result.check_returncode()
        for case, (smem, sums, perf) in cases.items():
            path = work / case.stem / "state.json"
            state = json.loads(path.read_text())
            actual = [regs[10] for w in state["warps"] for regs in w["gpr"]]
            if actual != sums or state["mem"][0]["words"] != smem:
                raise ValueError(f"{path} 共享内存或逐线程累加值错误")
            for key, want in perf.items():
                if state["perf"][key] != want:
                    raise ValueError(f"{path} {key} 期望 {want}，读到 {state['perf'][key]}")
        print(f"{lanes}x{warps} AXI 延迟 {delay} 拍，{len(cases)} 组共享访存掩码检查通过", flush=True)
