"""R8 的固定工作量与独立验算。只用 Python 标准库，可在开发机和板卡机上运行。"""

from typing import NamedTuple

from board_bench import FIXED, check_counters, require


# 所有块长共用 vec.bin，只改 ARG2。2048 字附近加密采样，观察脏行替换开始出现的位置。
GRAINS = (64, 128, 256, 512, 1024, 1536, 1792, 2048, 2304, 2560, 3072, 3584, 4096, 6144, 8192, 16384, 32768, 65536)
# 一轮四个 warp 处理 64 字。整块也可能不足一轮，或包含一轮加一条缓存行。
PARTIAL = (16, 48, 80)
VECTORS = {f"vec{step}": step for step in (*GRAINS, *PARTIAL)}
STRIDE = dict(bid=32, batch=4096, rows=2048, **VECTORS)
TAILS = (*range(1, 66), 4095)
# rows 和 batch 1 的数学结果相同，但 rows 的两个 block 各读一次完整 B。
BENCH = [("batch", 1), ("rows", 1), ("batch", 2), ("batch", 15), ("batch", 16),
         ("vec4096", 8192), ("vec4096", 8193), ("vec4096", 65549)]
BENCH += [(p, n) for p in ("vec256", "vec1024", "vec2048", "vec4096") for n in (4096, 4097)]
BENCH += [(f"vec{step}", 65536) for step in GRAINS]


def kernel(program):
    return "vec" if program in VECTORS else program


class Job(NamedTuple):
    program: str
    size: int
    mode: str
    cut: int = 0  # 非零时指定给 CU1 的完整 block 数

    @property
    def name(self):
        return f"{self.program}-{self.size}-{self.mode}" + (f"-cu1_{self.cut}" if self.cut else "")

    def plans(self, count):
        return partition(self.program, self.size, self.mode, count, self.cut)


def cases(count, guard):
    if guard:
        mode = "parallel" if count == 2 else "one"
        for program, sizes in (("bid", (1, 2, 3, 255)), ("rows", (1,)), ("batch", (1, 3, count*20)),
                               ("vec4096", (*TAILS, 4096, 4097, 8193, count*81920-1, count*81920))):
            for size in sizes:
                yield Job(program, size, mode)
        for program in ("vec1024", "vec2048", "vec256"):
            step = STRIDE[program]
            for n in (step-1, step, step+1, 4097, count*81920):
                yield Job(program, n, mode)
        for step in PARTIAL:
            yield Job(f"vec{step}", 4*step+7, mode)
            yield Job(f"vec{step}", count*(81920//step)*step, mode)
        if count == 2:
            for mode in ("one", "two", "serial"):
                for program, size in (("bid", 5), ("vec4096", 8205), ("batch", 3), ("rows", 1)):
                    yield Job(program, size, mode)
    else:
        for program, size in BENCH:
            if count == 1:
                yield Job(program, size, "one")
                continue
            # 在同一个双核镜像上再测两颗核各自独跑，以及同一份切分串行执行。
            if (program, size) in (("batch", 16), ("vec2048", 65536), ("vec4096", 65536), ("rows", 1)):
                for mode in ("one", "two", "serial"):
                    yield Job(program, size, mode)
            yield Job(program, size, "parallel")
    if count == 2:
        # 32 块从默认的 16:16 向两侧各移一块。串行和并行保持同一份切分。
        for cut in (15, 17):
            for mode in (("parallel",) if guard else ("serial", "parallel")):
                yield Job("vec2048", 65536, mode, cut)


def total(program, n):
    return n if program in VECTORS else n*32 if program == "bid" else n*4096


def partition(program, n, mode, count, cu1_blocks=0):
    """枚举整块切点，选两边最大字数最少的切法。平局让 CU1 多算一块。"""
    words, step = total(program, n), STRIDE[program]
    require(0 < words <= 2*81920 and (program != "bid" or n <= 255) and
            (program != "rows" or n == 1), "不合法的工作量")
    if cu1_blocks:
        cut = cu1_blocks*step
        require(count == 2 and mode in ("serial", "parallel") and 0 < cut < words,
                "指定切点后两个 CU 都要有工作")
    elif mode in ("one", "two"):
        require(count == 2 or mode == "one", "单核镜像不能选择 CU2")
        cut = words if mode == "one" else 0
    else:
        require(count == 2 and mode in ("serial", "parallel"), "无效的多核模式")
        cut = min(range(0, words, step), key=lambda i: (max(i, words-i), -i)) if words > step else words
    for start, length in ((0, cut), (cut, words-cut))[:count]:
        require(length <= 81920, "单个 CU 超出 BO 容量")
        yield dict(first=start//step if length else 0, grid=(length+step-1)//step,
                   offset=start if length else 0, words=length,
                   b_words=0 if program == "bid" or not length else 4096 if program == "rows" else length)


def line_bytes(words):
    return (words+15)//16 * 64


def check_work(r, program, model):
    """每次换 block 都重新开始。退休、活跃 lane 等只由满块数和最后一块的长度决定。"""
    words = r["words"]
    full, tail = divmod(words, STRIDE[program])
    blocks = model[program]["fixed"]
    fixed = {k: full*blocks[str(STRIDE[program])][k] if full else 0 for k in FIXED}
    if tail:
        for k in FIXED:
            fixed[k] += blocks[str(tail)][k]
    check_counters(r, fixed)
    matmul = program in ("batch", "rows")
    require(r["fma_lanes"] == (64*words if matmul else 0)
            and r["barriers"] == (r["grid"] if matmul else 0), "有效乘加或屏障数不符")
    lines = line_bytes(words)//64
    # 每次写 C 先读入一行。rows 有两次完整的 B 读取，即使本地只存了一份 B。
    reads = lines if program == "bid" else 3*lines
    if program == "rows":
        reads = 2*lines + 256*r["grid"]
    require((r["axi_rd_txn"], r["axi_wr_txn"]) == (reads, lines), "AXI 行数不符")
