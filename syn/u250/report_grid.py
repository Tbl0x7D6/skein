"""从 check_link.py 的审计目录汇总 R8 的资源、关键路径和跨区连接。无需运行 Vivado。"""

import argparse
import csv
import json
from pathlib import Path
import re

from check_link import design_label, digest, physical, require


def table(path):
    with path.open() as f:
        return list(csv.DictReader(f, delimiter="\t"))


def memory_luts(path, banks, bridge, total):
    """分开统计两个目标互连、d11 的上游互连和用户区内的 DDR[2] 控制器。"""
    rows = ([v.strip() for v in line.split("|")] for line in path.read_text().splitlines() if line.startswith("|"))
    header = next(row for row in rows if "Instance" in row)
    name, attr, lut = (header.index(k) for k in ("Instance", "PR Attribute", "Total LUTs"))
    cells = [r for r in rows if len(r) == len(header) and r[attr] == "Reconfigurable"]

    def usage(instance, present=True):
        matches = [int(r[lut]) for r in cells if r[name] == instance]
        require(len(matches) == int(present), f"{path} 的 {instance} 与预期连接不符")
        return sum(matches)

    parts = dict(d1_interconnect_lut=usage("interconnect_m00_axi_mem00", "1" in banks),
                 d2_interconnect_lut=usage("interconnect_ddr4_mem01", "2" in banks),
                 bridge_lut=usage("interconnect_slr2_m00_axi_mem00", bridge))
    require(sum(parts.values()) == usage("interconnect"), f"{path} 互连 LUT 未对应到端口")
    parts["ddr2_controller_lut"] = usage("ddr4_mem01", "2" in banks)
    require(sum(parts.values()) <= total == usage("memory_subsystem"), f"{path} 内存层次与面积不符")
    return parts


def congestion(path):
    """只读布线开始时的表。窗口可重叠，同一行里也可以同时列出寄存器堆和 L1。"""
    _, found, body = path.read_text().rpartition("2. Router Initial Congestion")
    table, end, _ = body.partition("3. SLR Net Crossing Reporting")
    rows = [[v.strip() for v in line.split("|")] for line in table.splitlines() if line.startswith("|")]
    require(found and end and rows and (len(rows) > 1 or "No effective congestion windows" in table),
            f"{path} 缺少初始拥塞表或空表说明")
    header = rows.pop(0)
    level, cells = (header.index(k) for k in ("Level", "Cell Names"))
    require(all(len(r) == len(header) and int(r[level]) >= 3 for r in rows), f"{path} 拥塞窗口格式或等级不符")
    result = dict(router_windows=len(rows), router_peak_level=max((int(r[level]) for r in rows), default=""))
    for field, match in (("cu", "/SK_afu_"), ("cu1", "/SK_afu_1/"), ("cu2", "/SK_afu_2/"),
                         ("regfile", "/u_regfile"), ("l1", "/u_l1"), ("memory", "/memory_subsystem")):
        result[field+"_windows"] = sum(match in r[cells] for r in rows)
    return result


def read(link):
    audit = link / "audit"
    manifest = audit / "manifest.json"
    info = json.loads(manifest.read_text())
    for name, expected in info["reports"].items():
        require(digest(audit/name) == expected, f"{link} 报告摘要不符 {name}")
    units = info.get("cus", [info])
    banks = "".join(str(u["bank"]) for u in units)
    slrs = "".join(u["slr"][-1] for u in units)
    label = design_label(units)
    key = dict(design=label, mhz=info["mhz"], xclbin_sha256=info["xclbin_sha256"])
    require(info["shape"] == "8x4" and info["mhz"] == info["requested_mhz"], "核形状或频率不符")
    actual = [dict(name=u["name"], slr=u["slr"]) for u in units]
    for k, v in physical(audit, actual).items():
        require(v == info[k], f"{link} 与清单的 {k} 不符")
    for unit, checked in zip(units, actual):
        require(checked["placement"] == unit["placement"] and
                checked["area"] == (unit["area"] if len(units) > 1 else info["area"]["cu"]), "CU 报告不符")
    paths = [dict(**key, **r) for r in table(audit/"paths.tsv")]
    report = dict(**key, banks=banks, slrs=slrs)
    for k in ("wns", "whs", "wpws", "bus_skew_slack_ns"):
        report[k] = info[k]
    timing = (audit/"timing.rpt").read_text()
    io = set(re.findall(r"^io_\S+", timing.split("check_timing report")[-1].split("All user specified timing")[0], re.M))
    for direction in ("input", "output"):
        (n,) = set(re.findall(rf"checking no_{direction}_delay \((\d+)\)", timing))
        report[f"no_{direction}_delay"] = int(n)
    require(len(io) == report["no_input_delay"] + report["no_output_delay"], "无法逐个核对外部端口")
    clock = units[0]["placement"]["clock"]
    group = timing.split("| Intra Clock Table")[1].split("| Inter Clock Table")[0]
    (line,) = [line.split() for line in group.splitlines() if line.split()[:1] == [clock]]
    report.update(clock=clock, period_ns=units[0]["placement"]["period_ns"], clock_setup_ns=line[1], clock_hold_ns=line[5])
    for i in (1, 2):
        unit = units[i-1] if i <= len(units) else {}
        report[f"cu{i}_lut"] = actual[i-1]["area"]["lut"] if unit else ""
        report[f"cu{i}_control"] = hex(unit["control"]) if unit else ""
        report[f"cu{i}_port"] = unit.get("smartconnect", "")
        report[f"cu{i}_placed"] = unit["placement"][unit["slr"].lower()] if unit else ""
    for name, area in {**info["area"], "full": info["full_area"]}.items():
        report.update({f"{name}_{k}": v for k, v in area.items()})
    report.update(memory_luts(audit/"hierarchy.rpt", banks, label == "d11", report["memory_lut"]))
    report.update(congestion(audit/"congestion.rpt"))
    slr = (audit/"slr.rpt").read_text()
    lut = re.search(r"\| CLB LUTs\s*\|" + r"\s*(\d+)\s*\|"*4, slr).groups()
    require(sum(map(int, lut)) == report["full_lut"], "四个 SLR 的 LUT 和与完整设计不一致")
    report.update({f"slr{i}_lut": int(n) for i, n in enumerate(lut)})
    wires = re.findall(r"\| SLR(\d) <-> SLR(\d)\s*\|\s*(\d+)", slr)
    require(len(wires) == 3, "缺少 SLL 使用量")
    report.update({f"sll{b}{a}": int(n) for a, b, n in wires})
    routes = table(audit/"crossings.tsv")
    require(len(routes) == len({(r["net"], r["to"]) for r in routes}), "重复统计同一条网到同一 SLR")
    static = set()
    for r in routes:
        text = " ".join((r["net"], r["source"], r["sink"]))
        if "/ulp/" not in text:
            static.add((r["net"], r["from"], r["to"]))
    loads = dict(re.findall(r"^Inter-SLR loads (\w+): (\d+)$", (audit/"vivado.log").read_text(), re.M))
    report.update(crossing_pairs=len(routes), static_pairs=len(static))
    # 早先的单核和无汇合桥的链接未单列 bridge。d11 必须用新脚本重开检查点。
    if label != "d11":
        loads.setdefault("bridge", "0")
    for group in ("crossing", "memory_or_cu", "s01", "s02", "bridge"):
        require(group in loads, f"{link} 缺少 {group} 跨区报告，请重新运行 check_link.py")
        count = int(loads[group])
        for kind in ("setup", "hold"):
            require(bool(count) == any(p["path"] == group+"_"+kind for p in paths),
                    f"{group} 跨区负载和 {kind} 路径不一致")
        report[group+"_loads"] = count
    for k in ("uuid", "xo_sha256", "dcp_sha256", "bit_sha256", "bd_sha256", "memory_bd_sha256", "vpp_timing_sha256"):
        report[k] = info[k]
    report["vivado_log_sha256"] = digest(audit/"vivado.log")
    report["manifest_sha256"] = digest(manifest)
    return report, paths, static, io


def run(out, links):
    rows, paths, shells, ports = [], [], [], {}
    for link in sorted(links):
        row, times, static, io = read(link)
        require(not shells or static == shells[0], "存在不同的静态跨区连接")
        require(ports.setdefault("2" in row["banks"], io) == io, "同一 DDR 控制器配置的外部端口不同")
        rows.append(row)
        paths.extend(times)
        shells.append(static)
    require(len({r["xo_sha256"] for r in rows}) == 1 and
            len({(r["design"], r["mhz"]) for r in rows}) == len(rows), "XO 不一致或重复的设计")
    require(len({r["full_lut"]-r["region_lut"] for r in rows}) == 1, "静态分区的 LUT 数不一致")
    if len(ports) == 2:
        require(ports[True] == ports[False] | {"io_ddr4_02_reset_n"}, "DDR[2] 之外的外部端口发生变化")
    out.mkdir(parents=True)
    for name, data in (("links", rows), ("paths", paths)):
        with (out/f"{name}.csv").open("x", newline="") as dst:
            writer = csv.DictWriter(dst, fieldnames=data[0].keys(), lineterminator="\n")
            writer.writeheader()
            writer.writerows(data)
    print(f"{len(rows)} 份完整链接，{len(paths)} 条时序路径，共有 {len(shells[0])} 组静态跨区连接")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("out", type=Path)
    parser.add_argument("links", nargs="+", type=Path)
    args = parser.parse_args()
    run(args.out, args.links)
