"""不依赖 Vivado 的双 CU 连线检查。模拟 CU2 控制地址较小、IP 顺序反过来的情形。"""

import json
from pathlib import Path
import sys
from tempfile import TemporaryDirectory

U250 = Path(__file__).resolve().parents[1] / "syn/u250"
sys.path.insert(0, str(U250))
from check_link import connectivity, require


def metadata(out, label):
    def write(name, **value):
        stem = "SYSTEM_METADATA" if name == "system_diagram_metadata" else name.upper()
        (out / (stem + ".json")).write_text(json.dumps({name: value}))

    cfg = (U250 / f"link_dual_{label}.cfg").read_text().splitlines()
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
    banks = "21" if label == "local" else label
    for i in (0, 1):
        name = f"SK_afu_{i+1}"
        base = "0x1010000" if label == "local" and i else hex(0x1410000 + i*4096)
        ips.append(dict(m_type="IP_KERNEL", m_ip_control="AP_CTRL_HS",
                        m_name="SK_afu:"+name, m_base_address=base))
        units.append(dict(kernel_name="SK_afu", cu_name=name, base_address=base,
                          clocks=[dict(port_name="ap_clk", id="0")]))
        links.append(dict(m_ip_layout_index=str(2-2*i), arg_index="8", mem_data_index=banks[i]))
    write("ip_layout", m_ip_data=[ips[1], {"m_type": "IP_DDR4_CONTROLLER"}, ips[0]])
    write("connectivity", m_connection=links[::-1])
    clock = dict(orig_name="ss_ucs_aclk_kernel_00", id=0, achieved_frequency=200, requested_frequency=200)

    def write_memory():
        write("mem_topology", m_mem_data=memories)
        write("system_diagram_metadata", xsa=dict(clocks=[clock], device_topology=layout),
              xclbin=dict(user_regions=[dict(compute_units=units)]))

    write_memory()
    info, _ = connectivity(out)
    require([cu["bank"] for cu in info["cus"]] == list(map(int, banks)), "按 IP 顺序错配了 CU")
    require([cu["slr"] for cu in info["cus"]] == ["SLR2", "SLR1" if label == "local" else "SLR2"],
            "SLR 约束不符")

    def reject(fault):
        try:
            connectivity(out)
        except ValueError:
            return
        raise ValueError(f"没有拒绝 {label} 的错误连线 {fault}")

    for fault in (dict(arg_index="0"), dict(m_ip_layout_index="0"), dict(m_ip_layout_index="1"),
                  dict(mem_data_index="1" if banks[0] == "2" else "2")):
        write("connectivity", m_connection=[links[1], dict(links[0], **fault)])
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
        for label in ("11", "21", "22", "local"):
            metadata(Path(tmp), label)
    print("link metadata PASS  四种双 CU 配置、倒序 IP 和 24 项错误连线或 DDR 窗口")
