"""R8 板测汇总。重查每轮原始样本，按同频、同程序、同工作量配对单核基线。"""

import argparse
from collections import Counter, defaultdict
import csv
import json
from pathlib import Path
from statistics import median
import sys

from board_bench import digest, group_bank, platform, require, traffic, write_csv
from grid_bench import PHASES, read_samples, topology, totals, units, validate_link
from grid_spec import VECTORS, cases, total


def verify(path, record, model):
    info = record["link"]
    validate_link(info)
    guard = record["guard"]
    repeat, warmup = record["repeat"], record["warmup"]
    require(repeat > 0 and warmup >= 0, f"{path} 采样次数不符")
    jobs = list(cases(len(units(info)), guard))
    if record["reverse"]:
        jobs.reverse()
    files = {"before.json", "after.json", "summary.csv"} | {job.name+".csv" for job in jobs}
    require(set(record["samples"]) == files and all(digest(path / f) == record["samples"][f] for f in files),
            f"{path} 测试项或原始文件摘要不符")
    before, after = (platform(path / f"{when}.json", info) for when in ("before", "after"))
    groups = {}
    rows = []
    for job in jobs:
        samples = read_samples(path / (job.name+".csv"), info, job, model, guard, repeat, warmup)
        groups[job] = samples
        rows.append(dict(**job._asdict(), **totals(samples)))
    with (path / "summary.csv").open() as src:
        require(list(csv.DictReader(src)) == [{k: str(v) for k, v in r.items()} for r in rows],
                f"{path} 原始记录和板测汇总不符")
    dma = traffic(before, after, rows, repeat+warmup)
    require(list(dma) == record["dma_bytes"], f"{path} DMA 总量不符")
    return groups


def per_cu(key, samples, i):
    rows = [g[i] for g in samples]
    first = rows[0]
    r = dict(**key, cu=i+1, bank=group_bank(first["group"]), group=hex(first["group"]), base=hex(first["bo_address"]),
             distinct_bases=len({s["bo_address"] for s in rows}))
    for name in ("first", "grid", "offset", "words", "b_words", "h2d_bytes", "d2h_bytes"):
        r[name] = first[name]
    # 每列单独取中位数。检查计数守恒要在原始样本上做，先取中位数再加会有偏差。
    for field in ("cycles", "issued", "retired", "replay", "replay_dep", "replay_slot", "replay_fence",
                  "stall_no_warp", "stall_pipe", "stall_mem", "stall_mixed", "flush_cycles", "active_lanes",
                  "fma_lanes", "axi_rd_txn", "axi_wr_txn", "axi_busy", "axi_stall", "axi_resp_wait",
                  "axi_rd_active", "axi_rd_peak",
                  "mshr_peak", "mshr_full", "mshr_block", "l1_set_block"):
        r[field] = median(s[field] for s in rows)
    for name, num, den in (("ipc", "retired", "cycles"), ("rd_cycles", "axi_rd_sum", "axi_rd_txn"),
                           ("rd_mean", "axi_rd_sum", "axi_rd_active"), ("rd_all_cycles", "axi_rd_sum", "cycles"),
                           ("mshr_mean", "mshr_sum", "cycles"), ("fma_per_cycle", "fma_lanes", "cycles")):
        r[name] = round(median(s[num]/s[den] for s in rows), 4) if r["grid"] else ""
    return r


def summarize(info, job, samples):
    p, n, mode, _ = job
    freq = info["mhz"]
    key = dict(design=topology(info), mhz=freq, **job._asdict())
    cores = [per_cu(key, samples, i) for i in range(len(units(info)))]
    first = samples[0]
    stats = totals(samples)
    row = dict(**key, block_words=VECTORS.get(p, ""), samples=len(samples), cus=len(cores), active=sum(bool(r["grid"]) for r in first),
               words=total(p, n), **stats)
    for field in PHASES:
        row[field] = median(g[0][field] for g in samples)
    for field in ("run_ns", "e2e_ns"):
        values = sorted(g[0][field] for g in samples)
        for percent in (10, 90):
            row[f"{field}_p{percent}"] = values[(len(values)-1)*percent//100]
    row["max_core_ns"] = round(median(max(r["cycles"] for r in g)*1000/freq for g in samples), 3)
    # 两个 active 时间区间都落在首个 start 到最后一个 done 之间，交集至少为和减去外框。
    overlap = [max(0, sum(r["cycles"] for r in g)*1000/freq - g[0]["run_ns"]) for g in samples]
    row["overlap_min_ns"] = round(median(overlap), 3)
    row["overlap_samples"] = sum(t > 0 for t in overlap)
    row["overlap_fraction"] = row["start_gap_ns"] = ""
    if row["active"] == 2:
        row["overlap_fraction"] = round(median(t*freq/(1000*min(r["cycles"] for r in g))
                                                for t, g in zip(overlap, samples)), 5)
        row["start_gap_ns"] = median(abs(g[1]["start_ns"]-g[0]["start_ns"]) for g in samples)
    require(mode == "parallel" or not any(overlap), "非并发模式出现重叠")
    for bank in (1, 2):
        # 在同一个公共时间窗内统计各端口实际握手的 64 B 行，不把两个端口的瞬时速率直接相加。
        for op in ("rd", "wr"):
            row[f"d{bank}_{op}_bytes"] = 64 * sum(r[f"axi_{op}_txn"] for r in first if group_bank(r["group"]) == bank)
        wire = row[f"d{bank}_rd_bytes"] + row[f"d{bank}_wr_bytes"]
        row[f"d{bank}_GB_s"] = round(wire/row["run_ns"], 6)
    row["ops"] = n if p in VECTORS else n*2*64**3
    for scope in ("cu", "region"):
        row[scope+"_lut"] = info["area"][scope]["lut"]
    for scope, time in (("run", "run_ns"), ("e2e", "e2e_ns")):
        rate = row["ops"]*1000/row[time]
        row[f"{scope}_Mops_s"] = round(rate, 5)
        for area in ("cu", "region"):
            row[f"{scope}_Mops_s_per_{area}_kLUT"] = round(rate*1000/row[area+"_lut"], 5)
    row.update(xclbin_sha256=info["xclbin_sha256"])
    return row, cores


def normalize(rows):
    groups = {(r["design"], r["mhz"], r["program"], r["size"], r["mode"], r["cut"]): r for r in rows}
    require(len(groups) == len(rows), "重复的板测分组")
    for (label, freq, program, n, mode, cut), row in groups.items():
        # 双通道并行统一相对 CU1 的 d2。单测 CU2 时按它的通道，有同区对照时优先用同区。
        if label in ("d1s1", "d11s1") or (label == "local" and mode == "two"
                                          and ("d1s1", freq, program, n, "one", 0) in groups):
            ref = "d1s1"
        elif label in ("d1", "d11") or (mode == "two" and label in ("d21", "local")):
            ref = "d1"
        else:
            ref = "d2"
        require((ref, freq, program, n, "one", 0) in groups, f"{freq} MHz {label} 缺少 {ref} 单核对照")
        base = groups[ref, freq, program, n, "one", 0]
        require(base["ops"] == row["ops"] and base["words"] == row["words"], "工作量不同")
        row["baseline"] = ref
        serial = groups.get((label, freq, program, n, "serial", cut)) if mode == "parallel" else None
        for timing in ("run", "e2e"):
            key = timing + "_ns"
            speedup = base[key] / row[key]
            row[timing+"_speedup"] = round(speedup, 5)
            row[timing+"_efficiency"] = round(speedup/row["cus"], 5) if mode == "parallel" or row["cus"] == 1 else ""
            row[timing+"_serial_over_parallel"] = round(serial[key]/row[key], 5) if serial else ""


def compare(grid, paths, out):
    report = grid / "report.json"
    model = json.loads(report.read_text())
    model_sha = digest(report)
    links, groups = {}, defaultdict(list)
    runs, guards = [], []
    counts, identities, inputs, settings = Counter(), set(), set(), set()
    for path in paths:
        record = json.loads((path / "run.json").read_text())
        require(record["model_sha256"] == model_sha, f"{path} 与 RTL 对拍版本不同")
        info = record["link"]
        samples = verify(path, record, model)
        label, freq = topology(info), info["mhz"]
        require(links.setdefault((label, freq), info) == info, "同组样本使用了不同链接")
        guard = record["guard"]
        tag = (label, freq, guard)
        identity = (path.resolve(), digest(path/"run.json"))
        require(all(p != identity[0] and h != identity[1] for p, h in identities), "重复使用了同一轮样本")
        identities.add(identity)
        inputs.add((record["host_sha256"], info["xo_sha256"]))
        counts[tag] += 1
        times = record["repeat"] + record["warmup"]
        header = dict(design=label, mhz=freq, guard=int(guard), run=counts[tag])
        runs.append(dict(**header, reverse=int(record["reverse"]), repeat=record["repeat"], warmup=record["warmup"],
                         jobs=len(samples), launches=len(samples)*times,
                         checked_words=sum(total(job.program, job.size) for job in samples)*times,
                         h2d_bytes=record["dma_bytes"][0], d2h_bytes=record["dma_bytes"][1],
                         host_sha256=record["host_sha256"], model_sha256=model_sha, run_sha256=identity[1]))
        for job, series in samples.items():
            if guard:
                for r in series[0]:
                    guards.append(dict(**header, **job._asdict(), cu=r["cu"],
                                       bank=group_bank(r["group"]), group=hex(r["group"]),
                                       base=hex(r["bo_address"]), first=r["first"], grid=r["grid"],
                                       offset=r["offset"], words=r["words"], cycles=r["cycles"]))
            else:
                settings.add((record["repeat"], record["warmup"]))
                groups[label, freq, job].extend(series)
    require(len(inputs) == len(settings) == 1, "主机、XO、预热或采样次数不同")
    for freq in {f for _, f in links}:
        labels = {name for name, f in links if f == freq}
        require({"d1", "d2", "d22", "d21"} <= labels, f"{freq} MHz 缺少单核、共享或双通道对照")
        for guard in (False, True):
            rounds = {counts[label, freq, guard] for label in labels}
            require(len(rounds) == 1 and 0 not in rounds, "缺少边界检查或各镜像测量轮次不同")
    rows, cores = [], []
    for (label, freq, job), series in sorted(groups.items()):
        row, units_data = summarize(links[label, freq], job, series)
        rows.append(dict(**row, image_sha256=model[job.program]["sha256"]))
        cores.extend(units_data)
    normalize(rows)
    out.mkdir(parents=True)
    for name, data in (("board", rows), ("cores", cores), ("runs", runs), ("guards", guards)):
        write_csv(out / f"{name}.csv", data)
    print(f"{len(links)} 个镜像，{len(rows)} 组板测，含预热与边界检查共 {sum(r['launches'] for r in runs)} 次任务")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("grid", type=Path, help="make grid-check 的 build/grid")
    parser.add_argument("out", type=Path, help="新建输出目录")
    parser.add_argument("runs", nargs="+", type=Path, help="各轮输出目录，含 --guard 和性能测试")
    args = parser.parse_args()
    try:
        compare(args.grid, args.runs, args.out)
    except (OSError, ValueError, KeyError) as error:
        sys.exit(f"汇总失败，{error}")
