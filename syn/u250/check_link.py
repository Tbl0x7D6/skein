"""核对 U250 上单核和双核设计的完整链接，输出 audit/manifest.json 和布线报告。

在 Vitis 2022.1 环境中运行 python3 syn/u250/check_link.py <链接目录>。
build_xclbin_alt.sh 需保留 --save-temps。只有收敛且与打包输入一致的链接能生成清单。
"""

import argparse
import csv
from hashlib import sha256
import json
from pathlib import Path
import re
import shlex
import subprocess
from tempfile import TemporaryDirectory
from zipfile import ZipFile


def digest(path):
    h = sha256()
    with path.open("rb") as src:
        for chunk in iter(lambda: src.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def require(test, message):
    if not test:
        raise ValueError(message)


def input_config(link, project):
    xo = link / "SK_afu.xo"
    checksum = digest(xo)
    require(checksum == (link / "SK_afu.xo.sha256").read_text().split()[0]
            and digest(link / "inputs" / checksum / xo.name) == checksum, "链接输入 .xo 哈希不符")
    (actual,) = project.glob("*.gen/my_rm/bd/ulp/ipshared/*/src/SK_config.vh")
    with ZipFile(xo) as archive:
        sources = {Path(n).name: archive.read(n) for n in archive.namelist() if n.endswith((".sv", ".vh"))}
        imported = {f.name: f.read_bytes() for f in actual.parent.glob("*") if f.suffix in (".sv", ".vh")}
        require(imported == sources, "Vivado 工程与 .xo 的 RTL 不同")
    params = dict(re.findall(r"^`define\s+(SK_\w+)\s+(\d+)", actual.read_text(), re.M))
    shape = params["SK_NUM_LANES"] + "x" + params["SK_NUM_WARPS"]
    require(shape in ("4x4", "4x8", "8x4") and params["SK_L1"] == params["SK_COALESCE"] == "1"
            and params["SK_L1_MSHRS"] == "4" and params["SK_GMEM_KB"] == "1024"
            and params["SK_MEM_LINE_BYTES"] == "64" and params["SK_AXI_DATA_W"] == "512",
            f"非 R7 / R8 候选配置 {shape}")
    return shape, checksum


def metadata(image, out):
    sections = ("BUILD_METADATA", "CLOCK_FREQ_TOPOLOGY", "IP_LAYOUT", "MEM_TOPOLOGY", "CONNECTIVITY")
    cmd = ["xclbinutil", "--input", image, "--info", "--force",
           "--dump-section", "SYSTEM_METADATA:RAW:SYSTEM_METADATA.json",
           "--dump-section", "BITSTREAM:RAW:partial.bit"]
    for section in sections:
        cmd += ["--dump-section", f"{section}:JSON:{section}.json"]
    with (out / "xclbin.txt").open("w") as log:
        subprocess.run(cmd, cwd=out, stdout=log, stderr=subprocess.STDOUT, check=True)
    text = (out / "xclbin.txt").read_text()
    uuid = re.search(r"UUID \(xclbin\):\s+([0-9a-fA-F-]{36})", text)[1].lower()
    require("xilinx_u250_gen3x16_xdma_4_1_202210_1" in text and
            "a8880c2311a2a42b5fb76899d385acee" in text.lower(), "平台或接口 UUID 不符")

    info, options = connectivity(out)
    bit = out / "partial.bit"
    info.update(uuid=uuid, bit_sha256=digest(bit))
    bit.unlink()
    return info, options


def design_label(units):
    # 按 CU 名称排序。仅看 bank 无法区分跨区和同区的两个 DDR[1] 对照。
    labels = {
        (("SLR2", 1),): "d1",
        (("SLR2", 2),): "d2",
        (("SLR1", 1),): "d1s1",
        (("SLR2", 1), ("SLR2", 1)): "d11",
        (("SLR2", 2), ("SLR2", 2)): "d22",
        (("SLR2", 2), ("SLR2", 1)): "d21",
        (("SLR2", 2), ("SLR1", 1)): "local",
        (("SLR1", 1), ("SLR1", 1)): "d11s1",
    }
    topology = tuple((u["slr"], u["bank"]) for u in units)
    require(topology in labels, f"未验证的 U250 拓扑 {topology}")
    return labels[topology]


def connectivity(out):
    """按 IP_LAYOUT 索引关联参数和 CU。SLR1 的 CU2 控制地址可能排在 CU1 前面。"""
    def section(name):
        return json.loads((out / (name.upper() + ".json")).read_text())[name]

    options = shlex.split(section("build_metadata")["xclbin"]["generated_by"]["options"])

    def values(key):
        return sorted(options[i+1] for i, arg in enumerate(options) if arg == key)

    clocks = section("clock_freq_topology")["m_clock_freq"]
    (mhz,) = [int(c["m_freq_Mhz"]) for c in clocks if c["m_name"] == "DATA_CLK"]
    system = json.loads((out / "SYSTEM_METADATA.json").read_text())["system_diagram_metadata"]
    (region,) = system["xclbin"]["user_regions"]
    (clk,) = [c for c in system["xsa"]["clocks"] if c["orig_name"] == "ss_ucs_aclk_kernel_00"]
    require(clk["id"] == 0 and clk["achieved_frequency"] == mhz and values("--target") == ["hw"]
            and values("--kernel_frequency") == [str(clk["requested_frequency"])],
            "v++ 选项、ap_clk 与 DATA_CLK 不符")
    ips = section("ip_layout")["m_ip_data"]
    kernels = {i for i, ip in enumerate(ips) if ip["m_type"] == "IP_KERNEL"}
    memories = section("mem_topology")["m_mem_data"]
    links = section("connectivity")["m_connection"]
    count = len(links)
    require(count in (1, 2) and count == len(kernels) == len(region["compute_units"])
            and {int(c["m_ip_layout_index"]) for c in links} == kernels, "参数 8 和 CU 需要一一对应")
    if count == 2:
        require(values("--connectivity.nk") == ["SK_afu:2:SK_afu_1.SK_afu_2"], "双 CU 名称不符")
    assignments = values("--connectivity.slr")
    require(len(assignments) == count, "缺少 CU 的 SLR 约束")
    units = []
    for link in links:
        ip = ips[int(link["m_ip_layout_index"])]
        name = ip["m_name"].partition(":")[2]
        (cu,) = [u for u in region["compute_units"] if u["cu_name"] == name]
        control = int(ip["m_base_address"], 0)
        require(ip["m_name"] == f"SK_afu:{name}" and ip["m_ip_control"] == "AP_CTRL_HS"
                and cu["kernel_name"] == "SK_afu" and int(cu["base_address"], 0) == control
                and cu["clocks"] == [{"port_name": "ap_clk", "id": "0"}]
                and control % 4096 == 0, f"{name} 控制口或时钟不符")
        (slr,) = [s.split(":")[1] for s in assignments if s.startswith(name + ":")]
        bank = int(link["mem_data_index"])
        require(link["arg_index"] == "8" and bank in (1, 2), f"{name} 参数 8 或 DDR 编号不符")
        mem = memories[bank]
        require(mem["m_tag"] == f"bank{bank}" and mem["m_type"] == "MEM_DDR4" and mem["m_used"] == "1"
                and int(mem["m_base_address"], 0) == (4+bank) << 36
                and int(mem["m_sizeKB"], 0) == 16 << 20, f"{name} DDR 映射不符")
        (target,) = [m for m in system["xsa"]["device_topology"] if m["tag"] == mem["m_tag"]]
        require(target["spTag"] == f"DDR[{bank}]" and target["slr"] == f"SLR{bank}" and target["used"] == "yes"
                and int(target["base_address"], 0) == int(mem["m_base_address"], 0)
                and int(target["sizeKB"], 0) == int(mem["m_sizeKB"], 0), "平台与镜像的 DDR 映射不同")
        units.append(dict(name=name, control=control, slr=slr, bank=bank, base=int(mem["m_base_address"], 0),
                          bank_slr=target["slr"], size=int(mem["m_sizeKB"], 0)*1024))
    units.sort(key=lambda u: u["name"])
    require([u["name"] for u in units] == [f"SK_afu_{i+1}" for i in range(count)]
            and len({u["control"] for u in units}) == count
            and values("--connectivity.sp") == [f"{u['name']}.m_axi_gmem:DDR[{u['bank']}]" for u in units],
            "CU 名、独立控制地址或 v++ 的 DDR 参数与实际连线不同")
    design_label(units)
    return dict(cus=units, mhz=mhz, requested_mhz=clk["requested_frequency"]), options


def check_bd(path, units):
    design = json.loads(path.read_text())["design"]
    ports = design["nets"]["ss_ucs_aclk_kernel_00"]["ports"]
    spaces = design["addressing"]["/ii_level1_wire"]["address_spaces"]
    for i, unit in enumerate(units):
        name, slr = unit["name"], unit["slr"][-1]
        reg = spaces[f"ulp_m_axi_ctrl_user_0{slr}"]["segments"]
        (window,) = [v for v in reg.values() if v["address_block"] == f"/{name}/s_axi_control/reg0"]
        require(design["components"][name]["vlnv"] == "skein.com:kernel:SK_afu:1.0"
                and int(window["offset"], 0) == unit["control"] and window["range"] == "4K"
                and window.get("is_excluded") != "TRUE", f"{name} 的 IP 或控制地址不符")
        segments = design["addressing"]["/"+name]["address_spaces"]["m_axi_gmem"]["segments"]
        (active,) = [v for v in segments.values() if v.get("is_excluded") != "TRUE"]
        target = "M00_AXI_MEM00" if unit["bank"] == 1 else "DDR4_MEM01"
        port = f"memory_subsystem/S0{4+i}_AXI"
        data = design["interface_nets"][name+"_m_axi_gmem"]["interface_ports"]
        require(name+"/ap_clk" in ports and "ss_ucs/aclk_kernel_00" in ports
                and set(data) == {name+"/m_axi_gmem", port}
                and active["address_block"] == f"/{port}/{target}"
                and active["range"] == "16G" and unit["size"] == 16 << 30
                and int(active["offset"], 0) == unit["base"], f"{name} 的时钟或数据通路与 xclbin 不符")
        unit["address_block"] = active["address_block"]


def check_interconnect(path, units):
    design = json.loads(path.read_text())["design"]
    nets = design["components"]["interconnect"]["interface_nets"].values()
    ports = [set(n["interface_ports"]) for n in nets]
    banks = [u["bank"] for u in units]
    for i, unit in enumerate(units):
        bank = unit["bank"]
        target = "interconnect_m00_axi_mem00" if bank == 1 else "interconnect_ddr4_mem01"
        require({f"vip_s0{bank}_axi/M_AXI", target+"/S00_AXI"} in ports, "DDR 的主机通路不符")
        # 两个 SLR2 CU 共用 SLR1 DDR 时，Vitis 在跨区之前先汇合，再接目标互连的 S01。
        if banks == [1, 1] and unit["slr"] == "SLR2":
            bridge = "interconnect_slr2_m00_axi_mem00"
            require({bridge+"/M00_AXI", target+"/S01_AXI"} in ports, "缺少跨区桥")
            sink = f"{bridge}/S0{i}_AXI"
        else:
            sink = f"{target}/S0{1+banks[:i].count(bank)}_AXI"
        vip = f"vip_s0{4+i}_axi"
        require({f"S0{4+i}_AXI", vip+"/S_AXI"} in ports and {vip+"/M_AXI", sink} in ports,
                f"{unit['name']} 的内存通路与跨区时序分组不符")
        unit["smartconnect"] = sink


def resources(path):
    text = path.read_text()
    labels = dict(lut="CLB LUTs", lutram="LUT as Distributed RAM", ff="Register as Flip Flop",
                  ramb36="RAMB36/FIFO", ramb18="RAMB18", uram="URAM", dsp="DSPs")
    return {k: int(re.search(rf"\|\s*{label}\*?\s*\|\s*(\d+)", text)[1]) for k, label in labels.items()}


def timing(path):
    text = path.read_text()
    require("All user specified timing constraints are met." in text, f"{path} 时序未通过")
    # Vivado 同时在目录和正文里写检查结果。某一处的零不能掩盖另一处的非零。
    for name in ("no_clock", "unconstrained_internal_endpoints"):
        counts = re.findall(rf"checking {name} \((\d+)\)", text)
        require(counts and set(counts) == {"0"}, f"{path} 缺少 {name} 或存在未约束的内部路径")
    summary = text.split("WNS(ns)", 1)[1].splitlines()[2].split()
    slack = dict(wns=float(summary[0]), whs=float(summary[4]), wpws=float(summary[8]))
    require(all(v >= 0 for v in slack.values()), f"{path} 建立、保持或脉宽检查未通过")
    return slack


def physical(out, units):
    dfx = (out / "hdpr5.rpt").read_text()
    require(re.search(r"Checks:\s+HDPR-5\b", dfx) and re.search(r"Violations found:\s+0\b", dfx),
            "可重配置区域的 HDPR-5 复核未通过")
    skew = (out / "bus_skew.rpt").read_text()
    margins = [float(v) for v in re.findall(r"Slack \(MET\)\s*:\s*([-0-9.]+)ns", skew)]
    require("VIOLATED" not in skew and (min(margins) >= 0 if margins else "No bus skew constraints" in skew),
            "总线偏斜约束未通过或报告不完整")
    slack = timing(out / "timing.rpt")
    with (out / "paths.tsv").open() as src:
        paths = {r["path"]: r for r in csv.DictReader(src, delimiter="\t")}
    wns, whs = (float(paths[k]["slack_ns"]) for k in ("setup", "hold"))
    require((wns, whs) == (slack["wns"], slack["whs"]), "路径与时序报告不符")
    route = (out / "route.rpt").read_text()
    routed = int(re.search(r"fully routed nets\.+\s*:\s+(\d+)", route)[1])
    total = int(re.search(r"routable nets\.+\s*:\s+(\d+)", route)[1])
    require(routed == total > 0 and re.search(r"nets with routing errors\.+\s*:\s+0\s*:", route),
            "布线未完成或存在错误")
    area = {cell: resources(out / f"{cell}.rpt") for cell in ("cu", "region", "memory")}
    for i, unit in enumerate(units, 1):
        suffix = str(i) if len(units) > 1 else ""
        fields = (out / f"placement{suffix}.txt").read_text().splitlines()
        placed = dict(s.split("=", 1) for s in fields)
        name, slr = unit["name"], unit["slr"]
        require(placed["cu"].split("/")[-1] == name and int(placed[slr.lower()]) > 0
                and all(int(placed[f"slr{j}"]) == 0 for j in range(4) if f"SLR{j}" != slr),
                f"{name} 未按约束放在 {slr}")
        for kind in ("setup", "hold"):
            path = paths[f"kernel{suffix}_{kind}"]
            require(float(path["slack_ns"]) >= 0 and any(name+"/" in path[k] for k in ("source", "sink")),
                    f"{name} 缺少收敛的 {kind} 路径")
        unit["placement"] = placed
        unit["area"] = resources(out / f"cu{suffix}.rpt")
    for field in ("ff", "ramb36", "ramb18", "uram", "dsp"):
        require(area["cu"][field] == sum(u["area"][field] for u in units), f"CU 的 {field} 总量不符")
    return dict(**slack, bus_skew_slack_ns=min(margins, default=None), area=area)


def audit(link, checkpoint, out):
    project = link / "_x/link/vivado/vpl/prj"
    image = link / "skein.xclbin"
    if checkpoint is None:
        (checkpoint,) = project.glob("*.runs/impl_1/*_routed.dcp")
    require(project in checkpoint.parents, "检查点应来自本次链接工程")
    shape, checksum = input_config(link, project)
    before = digest(image)
    info, options = metadata(image, out)
    require(info["bit_sha256"] == digest(link / "_x/link/int/partial.bit"), "镜像与链接工程的部分位流不符")
    require(options[options.index("--input_files")+1].endswith(f"inputs/{checksum}/SK_afu.xo"),
            "xclbin 没有引用该 SHA-256 的 .xo")
    (bd,) = project.glob("*.srcs/my_rm/bd/ulp/ulp.bd")
    units = info["cus"]
    require(len(units) == 1 or shape == "8x4", "双核实验需要两份 8×4 CU")
    check_bd(bd, units)
    (memory,) = project.glob("*.gen/my_rm/bd/ulp/ip/ulp_memory_subsystem_0/bd_0/*.bd")
    check_interconnect(memory, units)
    info["memory_bd_sha256"] = digest(memory)
    reports = link / "_x/reports/link/imp"
    final = reports / "impl_1_hw_bb_locked_timing_summary_routed.rpt"
    info["vpp_timing"] = timing(final)
    info["vpp_timing_sha256"] = digest(final)
    info["full_area"] = resources(reports / "impl_1_full_util_routed.rpt")
    board = project.parent / ".local/hw_platform/board"
    with (out / "vivado.log").open("w") as log:
        subprocess.run(["vivado", "-mode", "batch", "-nolog", "-nojournal", "-source",
                        Path(__file__).resolve().with_name("report_link.tcl"),
                        "-tclargs", checkpoint, board, str(len(units))],
                       cwd=out, stdout=log, stderr=subprocess.STDOUT, check=True)
    info.update(physical(out, units))
    require(all(info[key] == value for key, value in info["vpp_timing"].items()),
            "重开布线检查点得到的全局时序余量与 v++ 导出的报告不同")
    # Vivado 以 ps 表示周期，例如 150 MHz 的生成时钟在报告中为 6.666 ns。
    require(all(abs(float(u["placement"]["period_ns"]) - 1000/info["mhz"]) <= 0.002 for u in units),
            "CU 触发器的布线约束与 xclbin 时钟不同")
    if len(units) == 1:
        # R7 的清单把单核字段放在顶层。保留 board_bench 和 compare_board 的输入格式。
        (unit,) = info.pop("cus")
        unit.pop("area")
        info.update(unit)
    require(before == digest(image), "核对期间镜像发生变化")
    info.update(shape=shape, xclbin_sha256=before, xo_sha256=checksum, dcp_sha256=digest(checkpoint),
                bd_sha256=digest(bd), reports={p.name: digest(p) for p in sorted(out.iterdir())
                                             if p.suffix in (".txt", ".tsv", ".json", ".rpt")})
    return info


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("link", type=Path)
    parser.add_argument("--checkpoint", type=Path, help="目录中有多个布线检查点时显式指定")
    args = parser.parse_args()
    link = args.link.resolve()
    dest = link / "audit"
    dest.mkdir(exist_ok=True)
    manifest = dest / "manifest.json"
    manifest.unlink(missing_ok=True)
    # 避免旧报告掩盖新一轮命令失败。最后才发布可上板的清单。
    with TemporaryDirectory(dir=dest) as tmp:
        out = Path(tmp)
        try:
            info = audit(link, args.checkpoint.resolve() if args.checkpoint else None, out)
        finally:
            for file in out.iterdir():
                if file.is_file():
                    file.replace(dest / file.name)
    manifest.write_text(json.dumps(info, indent=2) + "\n")
    banks = "+".join(f"DDR[{u['bank']}]" for u in info.get("cus", [info]))
    print(f"{manifest}  {info['shape']} {banks} {info['mhz']} MHz  "
          f"WNS {info['wns']} ns  WHS {info['whs']} ns  SHA-256 {info['xclbin_sha256']}")
