"""核对三种形状的实际输入、程序和有效工作。可选 --impl 指定同一时钟的布线结果。"""

import argparse
import csv
from hashlib import sha256
import json
from pathlib import Path
import re

from run import DELAYS, LDS_STRIDES, STS_STRIDES
from sgemm64 import variants


RUNS = (("4x4", 16), ("4x8", 16), ("8x4", 16), ("4x8", 32), ("8x4", 32))
PROGRAMS = ("vecadd_stream", "vecadd_pad", "vecadd_lines", *dict(variants.programs()),
            "alu", *LDS_STRIDES, *STS_STRIDES, "mixed")


def bench_dir(build, shape, threads):
    return build / ("bench" if shape == "4x4" else f"bench-{shape}/{threads}")


def resources(impl, shape):
    text = (impl / shape / "summary.txt").read_text()
    header = re.match(rf"SK_afu xcu250-figd2104-2L-e {shape} ([0-9.]+) ns MSHRs=default Vivado (\S+)", text)
    if not header:
        raise ValueError(f"{shape} 需要默认在途深度的 U250 独立实现")
    area = dict(re.findall(r"(\w+)=(\d+)", text.splitlines()[1]))
    slack = dict(re.findall(r"(WNS|WHS)=([-0-9.]+) ns", text))
    return dict(ns=header[1], vivado=header[2], **area, **slack)


def compare(build, impl):
    out = build / "bench-shapes"
    out.mkdir(parents=True, exist_ok=True)
    for name in ("report.csv", "report.md"):
        (out / name).unlink(missing_ok=True)
    rows, inputs, images, groups = [], {}, {}, {}
    base = RUNS[0]
    area = {s: resources(impl, s) for s, _ in RUNS} if impl else {}
    if area and (len({(a["ns"], a["vivado"]) for a in area.values()}) != 1
                 or any(float(a[k]) < 0 for a in area.values() for k in ("WNS", "WHS"))):
        raise ValueError("每种形状都需在相同 Vivado 版本、相同周期下通过建立和保持检查")
    for shape, threads in RUNS:
        lanes, warps = map(int, shape.split("x"))
        path = bench_dir(build, shape, threads)
        group = groups[shape, threads] = {}
        with (path / "report.csv").open() as stream:
            for row in csv.DictReader(stream):
                name, delay = key = row["program"], int(row["delay"])
                if key in group:
                    raise ValueError(f"{path} 重复结果 {key}")
                group[key] = row
                folder = path / f"latency-{delay}" / name
                state = json.loads((folder / "state.json").read_text())
                if ((state["status"], state["warpsz"], state["nwarp"], len(state["warps"]))
                        != (0, lanes, warps, threads//lanes)
                        or any(str(v) != row[k] for k, v in state["perf"].items() if k != "class")):
                    raise ValueError(f"{folder} 快照与形状、线程数或计数不符")

                data = {p.name: sha256(p.read_bytes()).hexdigest() for p in folder.glob(f"{name}.*mem.*.bin")}
                if data != inputs.setdefault(name, data):
                    raise ValueError(f"{folder} 输入不同")
                # 原矩阵乘和普通向量加动态读取 blockDim。分块版和展开的微程序按线程数编译。
                # 独立行向量加按 lane 数展开。mixed 和同址 STS 同时依赖两个参数。
                image = sha256((folder / f"{name}.bin").read_bytes()).hexdigest()
                width = lanes if name in ("vecadd_lines", "mixed", "sts_broadcast") else 0
                size = 0 if name in ("sgemm64", "vecadd_stream", "vecadd_pad", "vecadd_lines") else threads
                if image != images.setdefault((name, width, size), image):
                    raise ValueError(f"{folder} 预期复用的程序镜像不同")
                ref = groups[base][key]
                if (row["work"], row["unit"]) != (ref["work"], ref["unit"]):
                    raise ValueError(f"{folder} 工作量不相等")
                speedup = int(ref["cycles"]) / int(row["cycles"])
                result = dict(shape=shape, threads=threads, active_warps=threads//lanes,
                              speedup=round(speedup, 5), image_sha256=image, **row)
                if area:
                    result.update(area[shape])
                    result["relative_work_per_lut"] = round(speedup*int(area["4x4"]["LUT"])/int(result["LUT"]), 5)
                rows.append(result)
        if set(group) != {(p, d) for p in PROGRAMS for d in DELAYS}:
            raise ValueError(f"{path} 基准程序或延迟组不完整")

    lines = ["# 固定工作量的 RTL 周期", "",
             "每列写 lane × warp / 活跃线程。前三列等线程，第一列与末两列用满硬件。",
             "CSV 的 speedup 相对同一程序、同一延迟的 4×4。周期含结束写回。", ""]
    if area:
        lines.extend(["relative_work_per_lut 为相对加速比乘以 4×4 与本形状的独立布线 LUT 数之比。", ""])
    lines += ["| 程序 | AXI 延迟 | " + " | ".join(f"{s} / {t}" for s, t in RUNS) + " |",
              "|---|---:|" + "---:|"*len(RUNS)]
    for program in PROGRAMS:
        for delay in DELAYS:
            counts = " | ".join(groups[r][program, delay]["cycles"] for r in RUNS)
            lines.append(f"| {program} | {delay} | {counts} |")
    with (out / "report.csv").open("w", newline="") as stream:
        writer = csv.DictWriter(stream, fieldnames=rows[0].keys())
        writer.writeheader()
        writer.writerows(rows)
    (out / "report.md").write_text("\n".join(lines) + "\n")
    print(f"{out} 共 {len(rows)} 组固定工作量结果，程序、输入和快照通过交叉检查")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("build", type=Path)
    parser.add_argument("--impl", type=Path)
    args = parser.parse_args()
    compare(args.build, args.impl)
