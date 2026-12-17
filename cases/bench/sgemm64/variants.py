"""生成 Skein 分块矩阵乘，以及缓存行分工和共享读调度的独立对照。"""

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


def dot_step(k, columns, rowmajor, column_bytes):
    """r22、r23 指向本组的 A、B。先保留四个随 lane 变化的值，再逐个读广播值。"""
    yield f"; k + {k}，r1..r16 按行放 4×4 个累加器"
    if columns:
        # 读 B 和写 C 使用相同的列间距，A 的行号连续。
        for j in range(4):
            yield f"LDS r{17+j}, [r23+{k*256 + j*column_bytes}]"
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


def scheduled_dot(k, column_bytes):
    """提前一行取 A。用 r21 和 r30 交替保存当前行、下一行的广播值。"""
    yield f"; k + {k}，等待第一次读 A 的结果时先读四个 B"
    yield f"LDS r21, [r22+{k*4}]"
    for j in range(4):
        yield f"LDS r{17+j}, [r23+{k*256 + j*column_bytes}]"
    a = (21, 30, 21, 30)
    for i, reg in enumerate(a):
        if i+1 < len(a):
            yield f"LDS r{a[i+1]}, [r22+{(i+1)*256 + k*4}]"
        for j in range(4):
            yield f"FMA r{1+i*4+j}, r{17+j}, r{reg}"


def tiles(threads, unroll, columns=False, rowmajor=False, *, layout_lanes=None, layout=None, rows=64):
    """r25 为当前块的 A 或 B 偏移，r26 为剩余块数，r28 为 C 首地址。"""
    yield "SREAD r27, S_TID"
    if threads == 32:
        # 低四位仍指定行或列。高位把每个线程原有的 16 块平分给两组。
        yield f"; tid = S_TID % 16，S_TID >= 16 的线程从 t = {rows//8} 开始"
        yield "ANDI r25, r27, 16"
        yield "ANDI r27, r27, 15"
        yield f"SHLI r25, r25, {3 if rows == 64 else 2}"
    column_bytes = 64
    if columns:
        if layout_lanes is None:
            yield "; 第 t 块的坐标为 (4*t + i, tid + 16*j)"
            yield "SHLI r27, r27, 2"
        else:
            # 低四位分成列组 g 和 lane。L 是 warp 宽度，每组仍算 4L 个列位置。
            # 共用行时列号 = g*L + lane + 16*j，独占行时 = g*4L + lane + L*j。
            separate_c = layout in ("layout_out", "layout_both", "layout_sched")
            yield f"ANDI r23, r27, {layout_lanes-1}"
            yield f"ANDI r27, r27, {16-layout_lanes}"
            yield "SHLI r23, r23, 2"
            yield f"SHLI r27, r27, {4 if separate_c else 2}"
            yield "ADD r27, r27, r23"
            if separate_c:
                column_bytes = 4*layout_lanes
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
        # 后 16 个线程负责本 block 的后半行。行主序 A 和 C 都以行宽为步长。
        yield "SHLI r24, r25, 6"
        yield "ADD r28, r28, r24"
        if rowmajor:
            yield "MOV r25, r24"
    yield f"LI r26, {rows*4 // threads}"
    yield "tile_loop:"
    for reg in range(1, 17):
        yield f"LI r{reg}, 0"
    yield "MOV r22, r25" if columns else "ADDI r22, r27, 0"
    yield "LI r23, 16384"
    yield "ADD r23, r23, r27" if columns else "ADD r23, r23, r25"
    yield f"LI r24, {64 // unroll}"
    yield "k_loop:"
    for k in range(unroll):
        if layout == "layout_sched":
            yield from scheduled_dot(k, column_bytes)
        else:
            yield from dot_step(k, columns, rowmajor, column_bytes)
    yield f"ADDI r22, r22, {unroll * (4 if rowmajor else 256)}"
    yield f"ADDI r23, r23, {unroll * 256}"
    yield "ADDI r24, r24, -1"
    yield "BRNZ r24, k_loop"
    if columns:
        for i in range(4):
            for j in range(4):
                yield f"STG [r28+{i*256 + j*column_bytes}], r{1+i*4+j}"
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


def copy_lines(threads, lanes, separate, *, grid=False, rows=64):
    """每轮每 warp 搬 16 个 A 字和 16 个 B 字。两种分工只改变地址立即数。"""
    pieces = 16//lanes
    stride = 4*(lanes if separate else threads)
    yield "SREAD r1, S_PTR_A"
    yield "SREAD r2, S_PTR_B"
    yield "SREAD r3, S_PTR_C"
    if grid:
        # BO 只存本 CU 的连续子区间。半矩阵模式的两个 block 读同一个完整 B。
        yield "SREAD r12, S_BID"
        yield f"SHLI r12, r12, {14 if rows == 64 else 13}"
        yield "ADD r1, r1, r12"
        if rows == 64:
            yield "ADD r2, r2, r12"
        yield "ADD r3, r3, r12"
    yield "SREAD r4, S_WID"
    yield f"SHLI r4, r4, {6 if separate else (4*lanes).bit_length()-1}"
    yield "SREAD r6, S_LANEID"
    yield "SHLI r6, r6, 2"
    yield "ADD r4, r4, r6"
    yield f"LI r5, {64*(threads//lanes)}"
    yield "ADD r6, r1, r4"
    yield "ADD r7, r2, r4"
    yield "LI r8, 16384"
    yield "ADD r8, r8, r4"
    yield f"LI r9, {rows*64//threads//pieces}"
    yield "copy:"
    for i in range(pieces):
        # 共用行按 block 跨步，独占行只跨一个 warp。片上布局仍为行主序。
        yield f"LDG r10, [r6+{i*stride}]"
        yield f"STS [r4+{i*stride}], r10"
        yield f"LDG r11, [r7+{i*stride}]"
        yield f"STS [r8+{i*stride}], r11"
    for reg in (6, 4, 7, 8):
        yield f"ADD r{reg}, r{reg}, r5"
    yield "ADDI r9, r9, -1"
    yield "BRNZ r9, copy"
    if rows == 32:
        yield f"LI r9, {32*64//threads//pieces}"
        yield "copy_b:"
        for i in range(pieces):
            yield f"LDG r11, [r7+{i*stride}]"
            yield f"STS [r8+{i*stride}], r11"
        yield "ADD r7, r7, r5"
        yield "ADD r8, r8, r5"
        yield "ADDI r9, r9, -1"
        yield "BRNZ r9, copy_b"
    yield "BAR"


def render(threads, name, prefix, body, *, grid="1"):
    source = f"; {name}    int32 64×64，要求 block_dim = {threads}，grid = {grid}\n" + prefix + "\n"
    for line in body:
        if line.endswith(":") or line.startswith(";"):
            source += line + "\n"
        else:
            op, _, args = line.partition(" ")
            source += f"        {op:<8}{args}".rstrip() + "\n"
    return source


def grid_program(split_rows=False):
    """R8 复用 8×4 的 layout_sched。每个 block 算一整张矩阵或半张矩阵。"""
    rows = 32 if split_rows else 64
    copy = copy_lines(32, 8, True, grid=True, rows=rows)
    body = tiles(32, 4, columns=True, rowmajor=True, layout_lanes=8, layout="layout_sched", rows=rows)
    return render(32, "rows" if split_rows else "batch", "", (*copy, *body),
                  grid="本地半矩阵数 (1 或 2)" if split_rows else "本地矩阵数")


LAYOUTS = ("layout_base", "layout_in", "layout_out", "layout_both")


def programs(threads=16, *, layout_lanes=None):
    if threads not in (16, 32):
        raise ValueError("分块只支持 16 或 32 线程")
    if layout_lanes is not None:
        if layout_lanes not in (4, 8):
            raise ValueError("独占行实验只支持 4 或 8 lane")
        for name in (*LAYOUTS, "layout_sched"):
            copy = copy_lines(threads, layout_lanes, name in ("layout_in", "layout_both", "layout_sched"))
            body = tiles(threads, 4, columns=True, rowmajor=True, layout_lanes=layout_lanes, layout=name)
            yield name, render(threads, name, "", (*copy, *body))
        return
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
        yield name, render(threads, name, prefix, body)


def write_cases(directory, randomize=False, threads=16, lanes=4, *, layout=False):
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
    for name, source in programs(threads, layout_lanes=lanes if layout else None):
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
