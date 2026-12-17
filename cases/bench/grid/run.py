"""为 R8 生成 IMEM 和单块计数参考。每个 BO 经过黄金模型、RTL、独立数学结果三重检查。"""

import json
import os
from pathlib import Path
import shutil
import struct
import subprocess
import sys

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[2]
sys.path.insert(0, str(ROOT / "sw/tests"))
sys.path.insert(0, str(HERE.parent / "sgemm64"))
from board_bench import FIXED, digest, require
from grid_spec import PARTIAL, STRIDE, VECTORS, cases, check_work, kernel, partition
from variants import SENTINEL, SEEDS, grid_program

A, B, C = 0x1000, 0x56000, 0xb0000


def inputs(seed, offset, n):
    for _ in range(offset):
        seed = (1664525*seed + 1013904223) & 0xffffffff
    initial, values = seed, []
    for _ in range(n):
        seed = (1664525*seed + 1013904223) & 0xffffffff
        values.append((seed >> 24) - 128)
    return initial, values


def spec(out, program, n, cu, part):
    source = out / f"{kernel(program)}.s"
    if program in ("batch", "rows"):
        source.write_text(grid_program(program == "rows"))
    else:
        shutil.copyfile(HERE / source.name, source)
    # 分别用两个 DDR 通道的高基址，CU1 还会让地址低 32 位进位。
    base = 0x50fffff000 if cu == 1 else 0x6000100000
    words, offset = part["words"], part["offset"]
    b_offset = 0 if program == "rows" else offset
    (sa, a), (sb, b) = inputs(SEEDS[0], offset, words), inputs(SEEDS[1], b_offset, part["b_words"])
    # C 的首尾各读一条保护行，在 1 MiB 末端时只读到边界。
    end = min(1 << 20, C+((words+15)//16+1)*64)
    span = (end-C+64)//4
    case = out / f"{program}-{n}-{cu}-{part['first']}-{part['grid']}.toml"
    config = f'''program = "{source.name}"
warpsz = 8
nwarp = 4
block_dim = 32
grid = {part["grid"]}
gmem_base = {base}
max_steps = 3000000
max_cycles = 8000000
[sreg]
PTR_A = {A}
PTR_B = {B}
PTR_C = {C}
ARG0 = {n}
ARG1 = {part["first"]}
ARG2 = {VECTORS.get(program, cu)}
'''
    for where, length, gen, params in ((A, words, "random_i32", f"seed={sa}"),
                                       (B, len(b), "random_i32", f"seed={sb}"),
                                       (C-64, span, "fill", f"value={SENTINEL}")):
        if length and (program != "bid" or where == C-64):
            config += f'\n[[init]]\nspace="gmem"\naddr={where}\ngen="{gen}"\nargs={{n={length},{params}}}\n'
    config += f'\n[[check]]\nspace="gmem"\naddr={C-64}\nwords={span}\n[expect]\nstatus="OK"\n'
    case.write_text(config)
    if program == "bid":
        result = [cu<<29 | part["grid"]<<21 | i//32<<13 | (offset+i)//32<<5 | i%32 for i in range(words)]
    elif program in VECTORS:
        result = [x+y for x, y in zip(a, b)]
    else:
        result = [sum(a[i//64*64+k]*b[i//4096*4096+k*64+i%64] for k in range(64)) for i in range(words)]
    expected = [SENTINEL]*span
    expected[16:16+words] = [v & 0xffffffff for v in result]
    return case, expected, () if program == "bid" else (a, b)


def run(build):
    out = build / "grid"
    source = out / "cases"
    source.mkdir(exist_ok=True, parents=True)
    report = out / "report.json"
    report.unlink(missing_ok=True)
    # 对每种块长至少跑一个满块；板测需要的每种非空尾块都另外对拍一次。
    tails = {p: set() for p in VECTORS}
    for count in (1, 2):
        for guard in (True, False):
            for name, n, _, _ in cases(count, guard):
                if name in VECTORS and n%STRIDE[name]:
                    tails[name].add(n%STRIDE[name])
    jobs = [("bid", 1), ("batch", 1), ("rows", 1)]
    for name, lengths in tails.items():
        jobs.extend((name, n) for n in (STRIDE[name], *sorted(lengths)))
    jobs += [("vec1024", 4097), ("vec2048", 4097), ("vec256", 4097)]
    jobs += [(f"vec{step}", 4*step+7) for step in PARTIAL]
    tests = {}
    # 每次只仿真一个硬件 CU。双 CU 同时争用互连留到真机验证。
    for program, n in jobs + [("bid", 255), ("batch", 3), ("vec4096", 8205)]:
        plans = list(partition(program, n, "parallel", 2))
        for cu, part in enumerate(plans, 1):
            if not part["grid"]:
                continue
            case, expected, initial = spec(source, program, n, cu, part)
            tests[case] = program, part, expected, initial
    # 一个 CU 串行处理上下半张，另跑到 BO 窗口的最后一个字。
    for program, n in (("rows", 1), ("batch", 20), ("vec4096", 81919), ("vec4096", 81920), ("vec256", 81920)):
        (part,) = partition(program, n, "one", 1)
        case, expected, initial = spec(source, program, n, 1, part)
        tests[case] = program, part, expected, initial

    model = {p: {"fixed": {}} for p in STRIDE}
    count = 0
    for delay in ("20", "0", "80"):
        work = out / f"latency-{delay}"
        subset = [p for p in tests if delay == "20" or tests[p][1]["words"] <= 3*4096]
        cmd = [os.environ.get("CARGO", "cargo"), "run", "--quiet", "--manifest-path", ROOT/"tools/Cargo.toml",
               "--bin", "skein-case", "--", "--rtl-tb", build/"obj_8x4/tb_core", "--require-all",
               "--axi-latency", delay, "--work-dir", work, *subset]
        subprocess.run(cmd, check=True)
        for case in subset:
            program, part, expected, initial = tests[case]
            data = work / case.stem
            binary = data / f"{case.stem}.bin"
            sha = digest(binary)
            info = model[program]
            if "sha256" not in info:
                info["sha256"] = sha
                shutil.copyfile(binary, out / f"{kernel(program)}.bin")
            require(info["sha256"] == sha, f"{case} IMEM 发生变化")
            state = json.loads((data / "state.json").read_text())
            (memory,) = state["mem"]
            require(state["status"] == 0 and memory == dict(space="gmem", addr=C-64, words=expected),
                    f"{case} 计算结果或保护区不符")
            for i, array in enumerate(initial):
                image = (data / f"{case.stem}.gmem.{i}.bin").read_bytes()
                require(image == struct.pack(f"<{len(array)}i", *array), f"{case} 输入数据不符")
            perf = state["perf"]
            if part["grid"] == 1:
                info["fixed"].setdefault(str(part["words"]), {k: perf[k] for k in FIXED})
            check_work({**part, **perf}, program, model)
            count += 1
    require(len({model[p]["sha256"] for p in VECTORS}) == 1, "不同分块大小必须使用同一份向量 IMEM")
    report.write_text(json.dumps(model, indent=2) + "\n")
    print(f"grid RTL PASS  {count} 项，见 {report}")


if __name__ == "__main__":
    run(Path(sys.argv[1]))
