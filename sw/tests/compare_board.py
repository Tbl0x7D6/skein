"""合并 R7 的多轮板测。重查原始样本后按形状、bank、实际频率、程序和线程数取中位数。"""

import argparse
from collections import Counter, defaultdict
import json
from pathlib import Path
import sys

from board_bench import add_suite, digest, placed_slr, platform, programs, read_samples, require, summarize, traffic, write_csv


CONFIGS = [(bank, shape) for bank in (1, 2) for shape in ("4x4", "4x8", "8x4")]


def sample_name(case):
    return f"{case['threads']}-{case['program']}.csv"


def check_groups(counts, clock_pair):
    clocks = {mhz for _, _, mhz in counts}
    if clock_pair:
        # 固定形状和 .xo，只改变频率。每个参与实验的 bank 都要有同一对时钟。
        configs = {(bank, shape) for bank, shape, _ in counts}
        require(len({shape for _, shape in configs}) == 1 and len(clocks) == 2,
                "频率对照需要一种形状和两个实际频率")
    else:
        configs = CONFIGS
        require(len(clocks) == 1, "六种配置要使用同一频率")
    expected = {(bank, shape, mhz) for bank, shape in configs for mhz in clocks}
    require(set(counts) == expected and len(set(counts.values())) == 1, f"配置或轮数不齐 {counts}")


def add_speedups(rows, clock_pair):
    if clock_pair:
        low = min(r["mhz"] for r in rows)
        refs = {(r["bank"], r["program"], r["threads"]): r for r in rows if r["mhz"] == low}
    else:
        refs = {(r["bank"], r["program"]): r for r in rows if r["shape"] == "4x4"}
    for row in rows:
        key = row["bank"], row["program"]
        if clock_pair:
            key += (row["threads"],)
        ref = refs[key]
        # 按实际时间计算，DDR 等待可能随核频增加而多花几拍。
        ratio = ref["cycles"] * row["mhz"] / (row["cycles"] * ref["mhz"])
        row.update(speedup=round(ratio, 5), e2e_speedup=round(ref["e2e_us"]/row["e2e_us"], 5),
                   relative_work_per_lut=round(ratio*ref["cu_lut"]/row["cu_lut"], 5))


def compare(build, runs, suite="main", clock_pair=False):
    links, inputs, images = {}, {}, {}
    counts = Counter()
    records = set()
    settings = set()
    groups = defaultdict(list)
    for path in runs:
        record = json.loads((path / "run.json").read_text())
        info = record["link"]
        shape = info["shape"]
        key = info["bank"], shape, info["mhz"]
        require(key[:2] in CONFIGS and info["mhz"] > 0 and min(info["wns"], info["whs"], info["wpws"]) >= 0,
                f"{path} 形状、bank 或时序不符")
        require(links.setdefault(key, info) == info, f"{path} 同一配置更换了链接")
        xo = info["xo_sha256"]
        require(images.setdefault(shape, xo) == xo, f"{path} 同一形状更换了 .xo")
        repeat, warmup = record["repeat"], record["warmup"]
        settings.add((record["host_sha256"], repeat, warmup, placed_slr(info)))
        require(len(settings) == 1 and warmup >= 0, f"{path} 主机程序、CU 放置或采样条件不一致")
        if shape not in inputs:
            inputs[shape] = [case for _, case in programs(build, shape, suite)]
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

    check_groups(counts, clock_pair)
    require(len({link["xclbin_sha256"] for link in links.values()}) == len(counts), "不同配置使用同一镜像")
    result = []
    for key in sorted(counts):
        shape = links[key]["shape"]
        for case in inputs[shape]:
            row = summarize(groups[key, sample_name(case)], links[key], case)
            row.update(rounds=counts[key], cu_lut=links[key]["area"]["cu"]["lut"])
            result.append(row)

    add_speedups(result, clock_pair)
    return result


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("build", type=Path, help="make board-check 的 BUILD 目录")
    parser.add_argument("output", type=Path, help="新建的汇总 CSV 路径")
    parser.add_argument("runs", type=Path, nargs="+", help="每个目录来自一次 board_bench.py")
    parser.add_argument("--clock-pair", action="store_true", help="固定一种形状，每个 bank 比较两种实际频率")
    add_suite(parser)
    args = parser.parse_args()
    try:
        rows = compare(args.build, args.runs, args.suite, args.clock_pair)
        write_csv(args.output, rows)
        print(f"{args.output} 共 {len(rows)} 组，每组 {rows[0]['rounds']} 轮、{rows[0]['samples']} 个正式样本")
    except (OSError, ValueError, KeyError) as error:
        sys.exit(f"板测对照失败，{error}")
