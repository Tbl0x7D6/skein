"""给真实多块 RTL 计数配上人造主机时间，测试板测检查器。不会输出板测报告。"""

from copy import deepcopy
import json
from pathlib import Path
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "sw/tests"))
from grid_bench import check_sample, topology, validate_link
from compare_grid import normalize, summarize
from grid_spec import Job, STRIDE, VECTORS, cases, kernel
from replay_grid import delays, simulate


def reject(fn):
    try:
        fn()
    except ValueError:
        return
    raise ValueError("没有拒绝错误的双 CU 样本")


def test(build):
    root = build / "grid"
    model = json.loads((root / "report.json").read_text())
    placed = dict(slr0="0", slr1="0", slr2="10", slr3="0")
    unit = dict(name="SK_afu_1", control=0x1410000, slr="SLR2", bank=2, base=0x6000000000, size=16 << 30,
                placement=placed)
    other = dict(unit, name="SK_afu_2", control=0x1411000)
    timing = dict(wns=0.05, whs=0.01, wpws=0)
    info = dict(uuid="unit-test", xclbin_sha256="unit-test", shape="8x4", mhz=200, requested_mhz=200,
                vpp_timing=timing, **timing, cus=[unit, other])
    validate_link(info)
    reject(lambda: validate_link(dict(info, mhz=150)))
    reject(lambda: validate_link(dict(info, whs=-0.01)))
    reject(lambda: validate_link(dict(info, vpp_timing={})))
    for bad in ([unit], [other, unit], [unit, dict(other, control=unit["control"])],
                [dict(unit, bank=1), other], [unit, dict(other, slr="SLR1")],
                [unit, dict(other, placement=dict(placed, slr1="1"))]):
        reject(lambda: validate_link(dict(info, cus=bad)))
    for count in (1, 2):
        for guard in (True, False):
            jobs = list(cases(count, guard))
            if len({j.name for j in jobs}) != len(jobs):
                raise ValueError("不同分工写入同一个文件")
            for job in jobs:
                for p in job.plans(count):
                    tail = p["words"]%STRIDE[job.program]
                    if job.program in VECTORS and tail and str(tail) not in model[job.program]["fixed"]:
                        raise ValueError(f"向量尾块 {job} 缺少 RTL 对拍")

    def sample(job, second_base):
        rows = []
        for i, plan in enumerate(job.plans(2), 1):
            name = f"{job.program}-{job.size}-{i}-{plan['first']}-{plan['grid']}"
            if plan["grid"]:
                perf = json.loads((root / "latency-20" / name / "state.json").read_text())["perf"]
                perf = {k: v for k, v in perf.items() if isinstance(v, int)}
            else:
                perf = dict.fromkeys(rows[0], 0)
            size = (plan["words"]+15)//16*64
            perf.update(plan, program=kernel(job.program), block_words=STRIDE[job.program], mode=job.mode,
                        uuid=info["uuid"], size=job.size, sample=0, guard=0,
                        cu=i, group=2 if i == 1 else 0x10002, bo_address=unit["base"] if i == 1 else second_base,
                        h2d_bytes=3*size, d2h_bytes=size, h2d_ns=17, config_ns=19, run_ns=1000000,
                        status_ns=21, d2h_ns=23, e2e_ns=1000080, start_ns=i*50 if size else 0,
                        done_ns=i*300000 if size else 0)
            rows.append(perf)
        return rows

    job = Job("vec4096", 8205, "parallel")
    raw = sample(job, unit["base"] + (1 << 20))

    def check(rows, task=job, warmup=0):
        return check_sample(rows, info, task, model, False, 0, warmup)

    check(raw)
    check(raw, job._replace(cut=1))
    reject(lambda: check(raw, job._replace(cut=2)))
    reject(lambda: list(job._replace(cut=3).plans(2)))
    reject(lambda: check(raw, warmup=1))
    reject(lambda: check(raw[:1]))
    reject(lambda: check(raw[::-1]))
    for key, bad in (("cu", 1), ("sample", 1), ("uuid", "unknown"), ("program", "batch"), ("block_words", 1024),
                     ("group", 1), ("group", 0x10001), ("group", 0x10102), ("group", 0x1000002),
                     ("group", -65534), ("bo_address", 0x60000fffc0), ("bo_address", 0x6000100004),
                     ("bo_address", 0x63fff00040), ("grid", 0), ("first", 2), ("offset", 4097),
                     ("words", 4096), ("d2h_bytes", 4096*4), ("h2d_bytes", 0), ("retired", 1),
                     ("active_lanes", 1), ("axi_wr_txn", 1), ("cycles", 1), ("start_ns", 300001),
                     ("done_ns", 100), ("run_ns", 2000000), ("e2e_ns", 1)):
        changed = [raw[0], dict(raw[1], **{key: bad})]
        reject(lambda: check(changed))

    serial = job._replace(mode="serial")
    rows = sample(serial, unit["base"] + (1 << 20))
    reject(lambda: check(rows, serial))
    rows[1]["start_ns"] = 300001
    check(rows, serial)
    single = job._replace(size=1)
    rows = sample(single, unit["base"] + (1 << 20))
    check(rows, single)
    for key in ("cycles", "axi_rd_sum", "replay", "flush_cycles"):
        reject(lambda: check([rows[0], dict(rows[1], **{key: 1})], single))
    split = deepcopy(raw)
    split[1].update(group=0x10001, bo_address=0x5000000000)
    reject(lambda: check(split))
    info["cus"][1] = dict(other, bank=1, base=0x5000000000)
    validate_link(info)
    local = dict(info, cus=[unit, dict(info["cus"][1], slr="SLR1", control=0x1010000,
                                      placement=dict(placed, slr1="10", slr2="0"))])
    validate_link(local)
    if topology(local) != "local" or topology(info) != "d21":
        raise ValueError("双通道的两种放置没有分开")
    local1 = dict(local["cus"][1], name="SK_afu_1")
    local2 = dict(local["cus"][1], control=0x1011000)
    same = dict(info, cus=[local1, local2])
    solo = dict(info, **local1)
    del solo["cus"]
    validate_link(same)
    validate_link(solo)
    if topology(same) != "d11s1" or topology(solo) != "d1s1":
        raise ValueError("没有分开同一 DDR[1] 的两种放置")
    reject(lambda: validate_link(dict(info, cus=[local1, info["cus"][1]])))
    check(split)
    # 两个核的计数共用一次启动区间。DDR[1] 只接第二个核（满块 + 13 个字）。
    info["area"] = dict(cu=dict(lut=40000), region=dict(lut=80000))
    stats, cores = summarize(info, job, [split])
    if (cores[1]["group"], cores[1]["bank"]) != ("0x10001", 1):
        raise ValueError("CU2 的 XRT group 和物理通道混淆")
    if (stats["d2_rd_bytes"], stats["d1_wr_bytes"], stats["e2e_ns"]) != (3*16384, 16384+64, 1000080):
        raise ValueError("通道流量或端到端时间重复累计")
    if stats["overlap_min_ns"] != 0 or cores[1]["words"] != 4109:
        raise ValueError("分块或执行重叠计算错误")
    split[0]["run_ns"] = split[1]["run_ns"] = 5*max(r["cycles"] for r in split)
    stats, _ = summarize(info, job, [split])
    if stats["overlap_min_ns"] != 5*min(r["cycles"] for r in split):
        raise ValueError("重叠下界没有用两个核的周期之和减去公共时间")
    # 给低频和同频单核放不同的用时，验证不会跨频率或跨 bank 配对。
    def row(design, freq, elapsed):
        return dict(stats, design=design, mhz=freq, mode="one", cus=1, run_ns=elapsed, e2e_ns=elapsed)

    comparison = [row("d2", 150, 900), row("d1", 200, 600), row("d2", 200, 400),
                  dict(stats, run_ns=250, e2e_ns=320)]
    normalize(comparison)
    pair = comparison[-1]
    if (pair["run_speedup"], pair["run_efficiency"], pair["e2e_speedup"]) != (1.6, 0.8, 1.25):
        raise ValueError("加速比、扩展效率或单核基准错误")
    reject(lambda: normalize(comparison + [pair]))
    reject(lambda: normalize([comparison[2], dict(pair, words=1)]))
    near = dict(pair, design="d11s1")
    two = dict(pair, design="local", mode="two")
    reject(lambda: normalize(comparison + [near]))
    normalize(comparison + [two])
    if two["baseline"] != "d1":
        raise ValueError("缺少同区单核时，CU2 应按 DDR[1] 配对")
    normalize(comparison + [near, two, row("d1s1", 200, 450)])
    if near["run_speedup"] != 1.8 or two["baseline"] != "d1s1" or pair["baseline"] != "d2":
        raise ValueError("同区双核与同区单核没有正确配对")
    biased = dict(pair, cut=1)
    normalize([comparison[2], biased, dict(pair, mode="serial", run_ns=550),
               dict(pair, mode="serial", cut=1, run_ns=500)])
    if biased["run_serial_over_parallel"] != 2:
        raise ValueError("没有按相同的切点比较串行和并行")
    # 读写取不同的已知延迟，用单块结果合成 32 块，验证标定没有混用每块和整次启动的计数。
    perf = simulate(build, model, 43, 30)["vec2048"]
    probe = dict(grid=32, flush_cycles=32*perf["flush_cycles"], axi_rd_peak=perf["axi_rd_peak"],
                 rd_cycles=perf["axi_rd_sum"]/perf["axi_rd_txn"])
    if delays(root, probe) != (43, 30):
        raise ValueError("多块标定没有还原 RTL 读写延迟")
    reject(lambda: delays(root, dict(probe, grid=31)))
    reject(lambda: delays(root, dict(probe, axi_rd_peak=1)))
    print("grid 样本检查通过，覆盖并发、串行、空闲、同通道、双通道和异常输入")


if __name__ == "__main__":
    test(Path(sys.argv[1]))
