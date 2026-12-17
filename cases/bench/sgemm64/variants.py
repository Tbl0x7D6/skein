"""把四次改动展开成普通 Skein 汇编。16 或 32 个线程平分 256 个 4×4 小块。"""

from functools import lru_cache
from pathlib import Path
import struct


HERE = Path(__file__).resolve().parent
SEEDS = (1729, 13007)
SENTINEL = 0xcafecafe

# 最后一版的搬运。共享内存的两个半区分别放行主序的 A、B。
COPY_ROWS = """\
        SREAD   r1, S_PTR_A
        SREAD   r2, S_PTR_B
        SREAD   r3, S_PTR_C
        SREAD   r4, S_TID
        SHLI    r4, r4, 2
        LI      r5, {step}          ; 同一线程相邻两次搬运相距一个 block 的字数
        ADD     r6, r1, r4
        ADD     r7, r2, r4
        LI      r8, 16384
        ADD     r8, r8, r4
        LI      r9, {copies}
copy:
        LDG     r10, [r6]
        ADD     r6, r6, r5
        STS     [r4], r10
        ADD     r4, r4, r5
        LDG     r11, [r7]
        ADD     r7, r7, r5
        STS     [r8], r11
        ADD     r8, r8, r5
        ADDI    r9, r9, -1
        BRNZ    r9, copy
        BAR
"""


def dot_step(k, columns, rowmajor):
    """r22、r23 指向本组的 A、B。先保留四个随 lane 变化的值，再逐个读广播值。"""
    yield f"; k + {k}，r1..r16 按行放 4×4 个累加器"
    if columns:
        # lane 对应列。B 的列号相差 16，A 的行号连续。
        for j in range(4):
            yield f"LDS r{17+j}, [r23+{k*256 + j*64}]"
        for i in range(4):
            offset = i*256 + k*4 if rowmajor else k*256 + i*4
            yield f"LDS r21, [r22+{offset}]"
            for j in range(4):
                yield f"FMA r{1+i*4+j}, r{17+j}, r21"
    else:
        # lane 对应行。A_T[k][i] 的 i 相差 16，B 的列号连续。
        for i in range(4):
            yield f"LDS r{17+i}, [r22+{k*256 + i*64}]"
        for j in range(4):
            yield f"LDS r21, [r23+{k*256 + j*4}]"
            for i in range(4):
                yield f"FMA r{1+i*4+j}, r{17+i}, r21"


def tiles(threads, unroll, columns=False, rowmajor=False):
    """r25 为当前块的 A 或 B 偏移，r26 为剩余块数，r28 为 C 首地址。"""
    yield "SREAD r27, S_TID"
    if threads == 32:
        # 低四位仍指定行或列。高位把每个线程原有的 16 块平分给两组。
        yield "; tid = S_TID % 16，S_TID >= 16 的线程从 t = 8 开始"
        yield "ANDI r25, r27, 16"
        yield "ANDI r27, r27, 15"
        yield "SHLI r25, r25, 3"   # 8 块 × 4 字 × 4 B
    if columns:
        yield "; 第 t 块的坐标为 (4*t + i, tid + 16*j)"
        yield "SHLI r27, r27, 2"
        yield "ADD r28, r27, r3"
        yield "LI r29, 1024"
    else:
        yield "; 第 t 块的坐标为 (tid + 16*i, 4*t + j)"
        yield "SHLI r28, r27, 8"
        yield "ADD r28, r28, r3"
        yield "SHLI r27, r27, 2"
        yield "LI r29, 4096"
    if threads == 16:
        yield "LI r25, 0"
    elif columns:
        # C 的起点前进 32 行，行主序 A 同样处理。转置 A 只前进 32 个字。
        yield "SHLI r24, r25, 6"
        yield "ADD r28, r28, r24"
        if rowmajor:
            yield "MOV r25, r24"
    yield f"LI r26, {256 // threads}"
    yield "tile_loop:"
    for reg in range(1, 17):
        yield f"LI r{reg}, 0"
    yield "MOV r22, r25" if columns else "ADDI r22, r27, 0"
    yield "LI r23, 16384"
    yield "ADD r23, r23, r27" if columns else "ADD r23, r23, r25"
    yield f"LI r24, {64 // unroll}"
    yield "k_loop:"
    for k in range(unroll):
        yield from dot_step(k, columns, rowmajor)
    yield f"ADDI r22, r22, {unroll * (4 if rowmajor else 256)}"
    yield f"ADDI r23, r23, {unroll * 256}"
    yield "ADDI r24, r24, -1"
    yield "BRNZ r24, k_loop"
    if columns:
        for i in range(4):
            for j in range(4):
                yield f"STG [r28+{i*256 + j*64}], r{1+i*4+j}"
        yield "ADD r28, r28, r29"
        yield "ADD r25, r25, r29" if rowmajor else "ADDI r25, r25, 16"
    else:
        # 相邻两行相距 4096 B，超过 STG 的 12 位有符号偏移。
        yield "ADD r30, r28, r25"
        for i in range(4):
            if i:
                yield "ADD r30, r30, r29"
            for j in range(4):
                yield f"STG [r30+{j*4}], r{1+i*4+j}"
        yield "ADDI r25, r25, 16"
    yield "ADDI r26, r26, -1"
    yield "BRNZ r26, tile_loop"
    yield "EXIT"


def programs(threads=16):
    if threads not in (16, 32):
        raise ValueError("分块只支持 16 或 32 线程")
    original = (HERE / "sgemm64.s").read_text()
    # 前三版与原版逐条共用到 BAR 为止的协作搬运。跳过只描述原版的文件头。
    lines = original.splitlines(keepends=True)
    begin = next(i for i, line in enumerate(lines) if line.lstrip().startswith("SREAD"))
    end = next(i for i, line in enumerate(lines) if line.strip() == "BAR")
    transpose = "".join(lines[begin:end+1])
    yield "sgemm64", original
    for name, prefix, body in (
        ("tile", transpose, tiles(threads, 1)),
        ("unroll", transpose, tiles(threads, 4)),
        ("columns", transpose, tiles(threads, 4, columns=True)),
        ("rowmajor", COPY_ROWS.format(step=threads*4, copies=4096//threads),
         tiles(threads, 4, columns=True, rowmajor=True)),
    ):
        source = f"; {name}    int32 64×64，要求 block_dim = {threads}，grid = 1\n" + prefix + "\n"
        for line in body:
            if line.endswith(":") or line.startswith(";"):
                source += line + "\n"
            else:
                op, _, args = line.partition(" ")
                source += f"        {op:<8}{args}".rstrip() + "\n"
        yield name, source


def write_cases(directory, randomize=False, threads=16, lanes=4):
    """沿用原版的启动参数、矩阵地址、C 的哨兵和读回窗口。"""
    directory.mkdir(parents=True, exist_ok=True)
    spec = (HERE / "sgemm64.toml").read_text().split('program = "sgemm64.s"', 1)[1]
    spec = spec.replace("warpsz = 4", f"warpsz = {lanes}").replace("nwarp = 4", f"nwarp = {threads//lanes}")
    spec = spec.replace("block_dim = 16", f"block_dim = {threads}")
    if randomize:
        for matrix, seed in zip("ab", SEEDS):
            spec = spec.replace(
                f'gen = "matmul64_{matrix}"\nargs = {{ n = 4096 }}',
                f'gen = "random_i32"\nargs = {{ n = 4096, seed = {seed} }}',
            )
    cases = {}
    for name, source in programs(threads):
        (directory / f"{name}.s").write_text(source)
        case = directory / f"{name}.toml"
        case.write_text(f'program = "{name}.s"{spec}')
        cases[name] = case
    return cases


def random_input(seed):
    """独立核对 random_i32 生成器实际交给 RTL 的输入。"""
    values = []
    for _ in range(4096):
        seed = (1664525 * seed + 1013904223) & 0xffffffff
        values.append((seed >> 24) - 128)
    return values


@lru_cache(maxsize=2)
def reference(randomize):
    if randomize:
        a, b = map(random_input, SEEDS)
    else:
        a = [i % 7 - 3 for i in range(4096)]
        b = [i % 5 - 2 for i in range(4096)]
    # CPU 逐行、逐列点积，独立于汇编分块和黄金模型的指令解释。
    c = [sum(a[64*i+k] * b[64*k+j] for k in range(64)) & 0xffffffff
         for i in range(64) for j in range(64)]
    if SENTINEL in c:
        raise ValueError("合法结果与未写哨兵冲突")
    return (struct.pack("<4096i", *a), struct.pack("<4096i", *b),
            struct.pack("<4096I", *([SENTINEL] * 4096))), c


def check(directory, state, randomize):
    images, expected = reference(randomize)
    for index, image in enumerate(images):
        if (directory / f"{directory.name}.gmem.{index}.bin").read_bytes() != image:
            raise ValueError(f"{directory} 的 {'ABC'[index]} 初态不一致")
    (window,) = state["mem"]
    if (window["space"], window["addr"], len(window["words"])) != ("gmem", 0x10000, 4096):
        raise ValueError(f"{directory} 没有完整读回 C")
    for index, (got, want) in enumerate(zip(window["words"], expected)):
        if got != want:
            detail = "未写" if got == SENTINEL else f"读到 {got:#x}"
            raise ValueError(f"{directory} C[{index//64}][{index%64}] {detail}，应为 {want:#x}")
    if state["perf"]["fma_lanes"] != 64**3:
        raise ValueError(f"{directory} 有效乘加数错误")
