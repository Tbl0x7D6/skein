"""不依赖 Vivado 的单/双 CU 连线检查。模拟 CU2 控制地址较小、IP 顺序反过来的情形。"""

import json
from pathlib import Path
import sys
from tempfile import TemporaryDirectory

U250 = Path(__file__).resolve().parents[1] / "syn/u250"
sys.path.insert(0, str(U250))
from check_link import check_interconnect, connectivity, design_label, require
from report_grid import congestion


def check_windows(path):
    header = "2. Router Initial Congestion\n| Level | Cell Names |\n"
    end = "3. SLR Net Crossing Reporting\n"
    rows = ("| 5 | /SK_afu_1/inst/u_regfile(40%),/SK_afu_1/inst/u_l1(35%) |\n"
            "| 3 | /SK_afu_2/inst/u_regfile(15%),/memory_subsystem/inst(6%) |\n")
    path.write_text(header + end + "| 9 | /SK_afu_2/ |\n" + header + rows + end)
    require(congestion(path) == dict(router_windows=2, router_peak_level=5, cu_windows=2, cu1_windows=1,
                                    cu2_windows=1, regfile_windows=2, l1_windows=1, memory_windows=1),
            "布线和放置的表混淆，或按单元重复计算了窗口")
    path.write_text(header + "* No effective congestion windows are found above level 3\n" + end)
    require(congestion(path)["router_windows"] == 0, "未正确处理空表")
    path.write_text(header + end)
    try:
        congestion(path)
    except ValueError:
        return
    raise ValueError("误将损坏的报告当成没有拥塞")


def shared_ddr1(path, units, bridge):
    """两个 CU 可在 SLR2 汇合，也可直接接 DDR[1] 的两个端口。"""
    target = "interconnect_m00_axi_mem00"
    upstream = "interconnect_slr2_m00_axi_mem00"
    ports = [("vip_s01_axi/M_AXI", target+"/S00_AXI"),
             ("S04_AXI", "vip_s04_axi/S_AXI"), ("S05_AXI", "vip_s05_axi/S_AXI")]
    if bridge:
        ports.append((upstream+"/M00_AXI", target+"/S01_AXI"))
    sinks = (upstream+"/S00_AXI", upstream+"/S01_AXI") if bridge else (target+"/S01_AXI", target+"/S02_AXI")

    def connect(a, b):
        pairs = ports + [("vip_s04_axi/M_AXI", a), ("vip_s05_axi/M_AXI", b)]
        nets = {i: dict(interface_ports=p) for i, p in enumerate(pairs)}
        path.write_text(json.dumps(dict(design=dict(components=dict(interconnect=dict(interface_nets=nets))))))
        check_interconnect(path, units)

    connect(*sinks)
    require(tuple(u["smartconnect"] for u in units) == sinks, "DDR[1] 端口不符")
    try:
        connect(*reversed(sinks))
    except ValueError:
        return
    raise ValueError("没有拒绝接反的 DDR[1] 端口")


def metadata(out, label, banks, slrs, config):
    def write(name, **value):
        stem = "SYSTEM_METADATA" if name == "system_diagram_metadata" else name.upper()
        (out / (stem + ".json")).write_text(json.dumps({name: value}))

    cfg = (U250 / f"link_{config}.cfg").read_text().splitlines()
    flags = " ".join("--connectivity." + line.replace("=", " ", 1) for line in cfg if "=" in line)
    options = "--target hw --kernel_frequency 200 " + flags
    write("build_metadata", xclbin={"generated_by": {"options": options}})
    write("clock_freq_topology", m_clock_freq=[dict(m_name="DATA_CLK", m_freq_Mhz="200")])
    memories, layout = [], []
    for i in range(3):
        base = hex((4+i) << 36)
        memories.append(dict(m_tag=f"bank{i}", m_type="MEM_DDR4", m_used="1",
                             m_base_address=base, m_sizeKB="0x1000000"))
        layout.append(dict(tag=f"bank{i}", spTag=f"DDR[{i}]", used="yes", slr=f"SLR{i}",
                           base_address=base, sizeKB="0x1000000"))
    ips, units, links = [], [], []
    for i, slr in enumerate(slrs):
        name = f"SK_afu_{i+1}"
        base = hex((0x1010000 if slr == "1" else 0x1410000) + slrs[:i].count(slr)*4096)
        ips.append(dict(m_type="IP_KERNEL", m_ip_control="AP_CTRL_HS",
                        m_name="SK_afu:"+name, m_base_address=base))
        units.append(dict(kernel_name="SK_afu", cu_name=name, base_address=base,
                          clocks=[dict(port_name="ap_clk", id="0")]))
        # IP_LAYOUT 按 CU2（若有）、DDR 控制器、CU1 排列。
        links.append(dict(m_ip_layout_index="0" if i else str(len(banks)), arg_index="8", mem_data_index=banks[i]))
    write("ip_layout", m_ip_data=ips[1:] + [{"m_type": "IP_DDR4_CONTROLLER"}, ips[0]])
    write("connectivity", m_connection=links[::-1])
    clock = dict(orig_name="ss_ucs_aclk_kernel_00", id=0, achieved_frequency=200, requested_frequency=200)

    def write_memory():
        write("mem_topology", m_mem_data=memories)
        write("system_diagram_metadata", xsa=dict(clocks=[clock], device_topology=layout),
              xclbin=dict(user_regions=[dict(compute_units=units)]))

    write_memory()
    info, _ = connectivity(out)
    require([cu["bank"] for cu in info["cus"]] == list(map(int, banks)), "按 IP 顺序错配了 CU")
    require(design_label(info["cus"]) == label and [cu["slr"] for cu in info["cus"]] == ["SLR"+s for s in slrs],
            "SLR 约束不符")
    if banks == "11":
        shared_ddr1(out/"memory.bd", info["cus"], bridge=label == "d11")

    def reject(fault):
        try:
            connectivity(out)
        except ValueError:
            return
        raise ValueError(f"没有拒绝 {label} 的错误连线 {fault}")

    # 把 CU1 的参数接到控制器，或误指 CU2（单核时给一个不存在的索引）。
    for fault in (dict(arg_index="0"), dict(m_ip_layout_index=str(len(banks)-1)),
                  dict(m_ip_layout_index="0" if len(banks) == 2 else "2"),
                  dict(mem_data_index="1" if banks[0] == "2" else "2")):
        write("connectivity", m_connection=links[1:] + [dict(links[0], **fault)])
        reject(fault)
    write("connectivity", m_connection=links)
    # 即使两份元数据同时写错，地址和容量也必须符合这块 U250 的物理 DDR 窗口。
    bank = int(banks[0])
    for field, bad in (("base_address", "0"), ("sizeKB", "0x800000")):
        orig = layout[bank][field]
        layout[bank][field] = memories[bank]["m_"+field] = bad
        write_memory()
        reject(field)
        layout[bank][field] = memories[bank]["m_"+field] = orig


if __name__ == "__main__":
    with TemporaryDirectory() as tmp:
        check_windows(Path(tmp)/"congestion.rpt")
        for args in (("d1", "1", "2", "slr2"), ("d2", "2", "2", "slr2_ddr2"),
                     ("d1s1", "1", "1", "slr1_ddr1"), ("d11", "11", "22", "dual_11"),
                     ("d22", "22", "22", "dual_22"), ("d21", "21", "22", "dual_21"),
                     ("local", "21", "21", "dual_local"), ("d11s1", "11", "11", "dual_11s1")):
            metadata(Path(tmp), *args)
    print("link metadata PASS  八种 CU 配置、倒序 IP 和 50 项错误连线或 DDR 窗口")
