"""核对 U250 上三种单核形状的完整链接，输出 audit/manifest.json 和布线报告。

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
            and params["SK_L1_MSHRS"] == "4", f"非 R7 候选配置 {shape}")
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

    def section(name):
        return json.loads((out / (name.upper() + ".json")).read_text())[name]

    (connection,) = section("connectivity")["m_connection"]
    ip = section("ip_layout")["m_ip_data"][int(connection["m_ip_layout_index"])]
    bank = int(connection["mem_data_index"])
    mem = section("mem_topology")["m_mem_data"][bank]
    require(ip["m_name"] == "SK_afu:SK_afu_1" and connection["arg_index"] == "8"
            and bank in (1, 2) and mem["m_tag"] == f"bank{bank}"
            and mem["m_type"] == "MEM_DDR4" and mem["m_used"] == "1", "CU、参数 8 或 DDR 映射不符")
    clocks = section("clock_freq_topology")["m_clock_freq"]
    (mhz,) = [int(c["m_freq_Mhz"]) for c in clocks if c["m_name"] == "DATA_CLK"]
    system = json.loads((out / "SYSTEM_METADATA.json").read_text())["system_diagram_metadata"]
    (region,) = system["xclbin"]["user_regions"]
    (cu,) = region["compute_units"]
    (clk,) = [c for c in system["xsa"]["clocks"] if c["orig_name"] == "ss_ucs_aclk_kernel_00"]
    require(cu["cu_name"] == "SK_afu_1" and cu["clocks"] == [{"port_name": "ap_clk", "id": "0"}]
            and clk["id"] == 0 and clk["achieved_frequency"] == mhz, "ap_clk 与 DATA_CLK 频率或编号不同")
    (target,) = [m for m in system["xsa"]["device_topology"] if m["tag"] == mem["m_tag"]]
    require(target["spTag"] == f"DDR[{bank}]" and target["slr"] == f"SLR{bank}" and target["used"] == "yes"
            and int(target["base_address"], 0) == int(mem["m_base_address"], 0)
            and int(target["sizeKB"], 0) == int(mem["m_sizeKB"], 0), "平台与镜像的 DDR 映射不同")
    options = shlex.split(section("build_metadata")["xclbin"]["generated_by"]["options"])
    require(options[options.index("--connectivity.sp")+1] == f"SK_afu_1.m_axi_gmem:DDR[{bank}]"
            and options[options.index("--connectivity.slr")+1] == "SK_afu_1:SLR2"
            and options[options.index("--target")+1] == "hw",
            "v++ 没有按 SLR2 和指定 DDR 做完整硬件链接")
    bit = out / "partial.bit"
    checksum = digest(bit)
    bit.unlink()
    return dict(uuid=uuid, bank=bank, base=int(mem["m_base_address"], 0), bank_slr=target["slr"],
                size=int(mem["m_sizeKB"], 0)*1024, mhz=mhz, requested_mhz=clk["requested_frequency"],
                bit_sha256=checksum), options


def check_bd(path, info):
    design = json.loads(path.read_text())["design"]
    segments = design["addressing"]["/SK_afu_1"]["address_spaces"]["m_axi_gmem"]["segments"]
    (active,) = [v for v in segments.values() if v.get("is_excluded") != "TRUE"]
    target = ("M00_AXI_MEM00" if info["bank"] == 1 else "DDR4_MEM01")
    ports = design["nets"]["ss_ucs_aclk_kernel_00"]["ports"]
    data = design["interface_nets"]["SK_afu_1_m_axi_gmem"]["interface_ports"]
    require("SK_afu_1/ap_clk" in ports and "ss_ucs/aclk_kernel_00" in ports
            and set(data) == {"SK_afu_1/m_axi_gmem", "memory_subsystem/S04_AXI"}
            and active["address_block"] == f"/memory_subsystem/S04_AXI/{target}"
            and active["range"] == "16G" and info["size"] == 16 << 30
            and int(active["offset"], 0) == info["base"], "BD 的时钟或数据通路与 xclbin 不符")
    return active["address_block"]


def check_interconnect(path, bank):
    design = json.loads(path.read_text())["design"]
    nets = design["components"]["interconnect"]["interface_nets"].values()
    ports = [set(n["interface_ports"]) for n in nets]
    target = "interconnect_m00_axi_mem00" if bank == 1 else "interconnect_ddr4_mem01"
    require({"S04_AXI", "vip_s04_axi/S_AXI"} in ports and {"vip_s04_axi/M_AXI", target+"/S01_AXI"} in ports
            and {f"vip_s0{bank}_axi/M_AXI", target+"/S00_AXI"} in ports,
            "内存子系统中的 CU 和主机端口与跨区时序分组不符")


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


def physical(out):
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
    placement = dict(s.split("=", 1) for s in (out / "placement.txt").read_text().splitlines())
    require(int(placement["slr2"]) > 0 and all(int(placement[f"slr{i}"]) == 0 for i in (0, 1, 3)),
            "有 CU 原语放在 SLR2 之外，或未找到已放置的核")
    area = {cell: resources(out / f"{cell}.rpt") for cell in ("cu", "region", "memory")}
    return dict(**slack, bus_skew_slack_ns=min(margins, default=None), placement=placement, area=area)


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
    info["address_block"] = check_bd(bd, info)
    (memory,) = project.glob("*.gen/my_rm/bd/ulp/ip/ulp_memory_subsystem_0/bd_0/*.bd")
    check_interconnect(memory, info["bank"])
    info["memory_bd_sha256"] = digest(memory)
    reports = link / "_x/reports/link/imp"
    final = reports / "impl_1_hw_bb_locked_timing_summary_routed.rpt"
    info["vpp_timing"] = timing(final)
    info["vpp_timing_sha256"] = digest(final)
    info["full_area"] = resources(reports / "impl_1_full_util_routed.rpt")
    board = project.parent / ".local/hw_platform/board"
    with (out / "vivado.log").open("w") as log:
        subprocess.run(["vivado", "-mode", "batch", "-nolog", "-nojournal", "-source",
                        Path(__file__).resolve().with_name("report_link.tcl"), "-tclargs", checkpoint, board],
                       cwd=out, stdout=log, stderr=subprocess.STDOUT, check=True)
    info.update(physical(out))
    require(all(info[key] == value for key, value in info["vpp_timing"].items()),
            "重开布线检查点得到的全局时序余量与 v++ 导出的报告不同")
    # Vivado 以 ps 表示周期，例如 150 MHz 的生成时钟在报告中为 6.666 ns。
    require(abs(float(info["placement"]["period_ns"]) - 1000/info["mhz"]) <= 0.002,
            "CU 触发器的布线约束与 xclbin 时钟不同")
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
    print(f"{manifest}  {info['shape']} DDR[{info['bank']}] {info['mhz']} MHz  "
          f"WNS {info['wns']} ns  WHS {info['whs']} ns  SHA-256 {info['xclbin_sha256']}")
