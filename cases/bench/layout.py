"""矩阵乘的 2×2 缓存行对照。固定最末一种分工，再单独改变 LDS 调度。"""

import argparse
from collections import Counter
import csv
from hashlib import sha256
from pathlib import Path
import struct

from compare import RUNS
from run import DELAYS, measure
from sgemm64 import variants


def check_images(images):
    # RI 的立即数是位 31:20。四份机器码的寄存器、谓词、指令、循环结构必须完全相同。
    if len(set(map(len, images))) != 1:
        raise ValueError("四份指令镜像长度不同")
    changes = set()
    words = [struct.unpack(f"<{len(data)//4}I", data) for data in images]
    for pc, (base, load, store, both) in enumerate(zip(*words)):
        if base == load == store == both:
            continue
        diff = (base ^ load) | (base ^ store) | (base ^ both)
        opcode = base & 63
        if diff & 0xfffff:
            raise ValueError(f"PC={pc} 的差异超出 RI 的立即数")
        if base == store and load == both and opcode in (0x13, 0x22, 0x21):  # SHLI、LDG、STS
            changes.add("in")
        elif base == load and store == both and opcode in (0x13, 0x20, 0x23):  # SHLI、LDS、STG
            changes.add("out")
        else:
            raise ValueError(f"PC={pc} 的输入、输出改动未分离")
    if changes != {"in", "out"}:
        raise ValueError("没有同时覆盖输入和输出的地址变化")


def check_schedule(before, after):
    # 将交替保存 A 的 r30 还原为 r21 后，每条指令的内容和出现次数必须一致。
    def instructions(image):
        for (word,) in struct.iter_unpack("<I", image):
            op = word & 63
            if op == 0x20 and ((word >> 6) & 31) == 30:  # LDS 的 rd
                word ^= (30 ^ 21) << 6
            if op == 0 and ((word >> 25) & 15) == 12 and ((word >> 16) & 31) == 30:  # FMA 的 rb
                word ^= (30 ^ 21) << 16
            yield word

    if before == after or Counter(instructions(before)) != Counter(instructions(after)):
        raise ValueError("调度对照应只改变指令顺序及保存 A 的临时寄存器")


def run(build):
    root = build / "bench-layout"
    root.mkdir(parents=True, exist_ok=True)
    result = root / "report.csv"
    result.unlink(missing_ok=True)
    rows = []
    for shape, threads in RUNS:
        lanes, warps = map(int, shape.split("x"))
        out = root / shape / str(threads)
        tb = build / ("obj_core" if shape == "4x4" else f"obj_{shape}") / "tb_core"
        args = argparse.Namespace(lanes=lanes, warps=warps, threads=threads, out=out, rtl_tb=tb)
        images = {}
        regular = variants.write_cases(out / "programs", threads=threads, lanes=lanes, layout=True)
        random = variants.write_cases(out / "random-programs", True, threads, lanes, layout=True)
        for delay in (*DELAYS, None):
            randomize = delay is None
            cases = random if randomize else regular
            tests = measure(args, cases, cases, 20 if randomize else delay, randomize=randomize)
            folder = out / ("random" if randomize else f"latency-{delay}")
            fixed = ("retired", "active_lanes", "fma_lanes", "barriers", "lds_txn", "sts_txn",
                     "lds_replay", "sts_replay", "axi_rd_txn", "axi_wr_txn")
            if any(len({r[k] for r in tests}) != 1 for k in fixed):
                raise ValueError(f"{folder} 工作量或共享分轮不同")
            for row in tests:
                name = row["program"]
                if name in ("layout_both", "layout_sched") and row["l1_set_block"]:
                    raise ValueError(f"{folder} 独占行的固定延迟对照出现同索引阻塞")
                code = (folder / name / f"{name}.bin").read_bytes()
                if images.setdefault(name, code) != code:
                    raise ValueError(f"{folder} 的指令镜像与零延迟对照不同")
                if not randomize:
                    rows.append(dict(shape=shape, threads=threads, image_sha256=sha256(code).hexdigest(), **row))
        check_images([images[n] for n in variants.LAYOUTS])
        check_schedule(images["layout_both"], images["layout_sched"])
    with result.open("w", newline="") as f:
        writer = csv.DictWriter(f, fieldnames=rows[0].keys(), lineterminator="\n")
        writer.writeheader()
        writer.writerows(rows)
    print(f"{result} 共 {len(rows)} 组，四种分工仅改地址，独占行另验一份提前读 A 的程序")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("build", type=Path)
    run(parser.parse_args().build)
