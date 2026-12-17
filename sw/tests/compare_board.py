"""合并 R7 的多轮板测。重查原始样本后按形状、bank、程序和线程数取中位数。"""

import argparse
from collections import Counter, defaultdict
import json
from pathlib import Path
import sys

from board_bench import digest, platform, programs, read_samples, require, summarize, traffic, write_csv


CONFIGS = [(bank, shape) for bank in (1, 2) for shape in ("4x4", "4x8", "8x4")]


def sample_name(case):
    return f"{case['threads']}-{case['program']}.csv"


def compare(build, runs, layout=False):
    links, inputs, images = {}, {}, {}
    counts = Counter()
    records = set()
    settings = set()
    groups = defaultdict(list)
    for path in runs:
        record = json.loads((path / "run.json").read_text())
        info = record["link"]
        shape = info["shape"]
        key = info["bank"], shape
        require(key in CONFIGS and info["mhz"] > 0 and min(info["wns"], info["whs"]) >= 0,
                f"{path} 形状、bank 或时序不符")
        require(links.setdefault(key, info) == info, f"{path} 同一配置更换了链接")
        xo = info["xo_sha256"]
        require(images.setdefault(shape, xo) == xo, f"{path} 跨 bank 更换了 .xo")
        repeat, warmup = record["repeat"], record["warmup"]
        settings.add((record["host_sha256"], repeat, warmup, info["mhz"]))
        require(len(settings) == 1 and warmup >= 0, f"{path} 主机程序、采样条件或频率不一致")
        if shape not in inputs:
            inputs[shape] = [case for _, case in programs(build, shape, layout)]
        require(inputs[shape] == record["cases"], f"{path} 与 RTL 对照程序不同")

        first = []
        files = []
        for case in inputs[shape]:
            name = sample_name(case)
            files.append(name)
            rows = read_samples(path / name, info, case, repeat)
            groups[key, name].extend(rows)
            first.append(rows[0])
        checksums = {name: digest(path / name) for name in files + ["before.json", "after.json", "summary.csv"]}
        require(checksums == record["samples"], f"{path} 原始记录的 SHA-256 不符")
        fingerprint = tuple(checksums[name] for name in files)
        require(fingerprint not in records, f"{path} 重复计入了同一轮样本")
        records.add(fingerprint)
        before, after = (platform(path / f"{name}.json", info) for name in ("before", "after"))
        dma = traffic(before, after, first, repeat + warmup)
        require(list(dma) == record["dma_bytes"], f"{path} 汇总的 DMA 字节数不同")
        counts[key] += 1

    require(set(counts) == set(CONFIGS) and len(set(counts.values())) == 1, f"六种配置轮数不齐 {counts}")
    require(len({link["xclbin_sha256"] for link in links.values()}) == len(CONFIGS), "不同配置使用同一镜像")
    result = []
    for key in CONFIGS:
        bank, shape = key
        for case in inputs[shape]:
            row = summarize(groups[key, sample_name(case)], links[key], case)
            row.update(rounds=counts[key], cu_lut=links[key]["area"]["cu"]["lut"])
            result.append(row)

    refs = {(r["bank"], r["program"]): r for r in result if r["shape"] == "4x4"}
    for row in result:
        ref = refs[row["bank"], row["program"]]
        ratio = ref["cycles"] / row["cycles"]
        row.update(speedup=round(ratio, 5), e2e_speedup=round(ref["e2e_us"]/row["e2e_us"], 5),
                   relative_work_per_lut=round(ratio*ref["cu_lut"]/row["cu_lut"], 5))
    return result


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("build", type=Path, help="make board-check 的 BUILD 目录")
    parser.add_argument("output", type=Path, help="新建的汇总 CSV 路径")
    parser.add_argument("runs", type=Path, nargs="+", help="每个目录来自一次 board_bench.py")
    parser.add_argument("--layout", action="store_true", help="汇总单独的矩阵读写分工实验")
    args = parser.parse_args()
    try:
        rows = compare(args.build, args.runs, args.layout)
        write_csv(args.output, rows)
        print(f"{args.output} 共 {len(rows)} 组，每组 {rows[0]['rounds']} 轮、{rows[0]['samples']} 个正式样本")
    except (OSError, ValueError, KeyError) as error:
        sys.exit(f"板测对照失败，{error}")
