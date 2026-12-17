"""重放已对拍的 4×4 程序，逐拍检查 LSU 的服务间隔、写口冲突和屏障。见 make lsu。"""

import csv
import json
from pathlib import Path
import subprocess
import sys


def require(condition, message):
    if not condition:
        raise ValueError(message)


def trace(tb, image, out, latency=20, threads=16):
    """这些程序的初态都从各自地址空间的 0 开始。"""
    name = image.name
    path = out / f"{name}-{latency}.csv"
    state = path.with_suffix(".json")
    path.unlink(missing_ok=True)
    state.unlink(missing_ok=True)
    args = [tb, "--image", image / f"{name}.bin", "--bdim", str(threads),
            "--axi-rd-latency", str(latency), "--axi-wr-latency", str(latency),
            "--dump-lsu", path, "--dump-state", state]
    if name in ("lsu_overlap", "mixed"):
        args.extend(["--gmem-init", "0", image / f"{name}.gmem.0.bin",
                     "--smem-init", "0", image / f"{name}.smem.1.bin"])
    else:
        args.extend(["--smem-init", "0", image / f"{name}.smem.0.bin"])
    subprocess.run(args, check=True)
    data = json.loads(state.read_text())
    require(data["status"] == 0, f"{state} 未正常结束")
    with path.open() as file:
        rows = [{key: int(value) for key, value in row.items()} for row in csv.DictReader(file)]
    p = data["perf"]
    require(len(rows) == p["cycles"] - p["flush_cycles"] and
            all(row["cycle"] == i for i, row in enumerate(rows)), f"{path} 周期数不一致")
    require(sum(row["r_wait"] for row in rows) == p["axi_resp_wait"], f"{path} R 等待计数错误")
    return rows, data


def check_overlap(tb, out):
    coverage = set()
    # 扫过返回相对 ADDI 的不同相位。覆盖条件不要求某个事件恰好在固定周期出现。
    for latency in [*range(9), 20, 80]:
        rows, data = trace(tb, out / "lsu_overlap", out, latency, threads=8)
        p = data["perf"]
        require((p["barriers"], p["lds_txn"], p["lds_replay"]) == (1, 3, 9),
                f"delay={latency} 屏障或共享读轮次错误")
        for lane in range(4):
            g, s = (w["gpr"][lane] for w in data["warps"][:2])
            base = 100 + 4 * lane
            require((g[4], g[7], g[8]) == (300 + lane, 6, 306 + lane) and
                    (s[4], s[7], s[8], s[9], s[10]) == (base, 3, base + 3, base + 1, base + 2),
                    f"delay={latency} lane {lane} 并行读或提交写回错误")
        done = [r["cycle"] for r in rows if r["done"] & 2]
        global_done = [r["cycle"] for r in rows if r["gm_done"] == 0]
        bars = {r["bar"]: r["cycle"] for r in rows if r["bar"] >= 0}
        release = [r["cycle"] for r in rows if r["release"]]
        require(len(done) == 3 and len(global_done) == 1 and len(release) == 1
                and bars.keys() == {0, 1} and global_done[0] < bars[0] < release[0]
                and done[-1] < bars[1] < release[0], f"delay={latency} BAR 未等到两路排空")
        if latency == 20:
            require(all(rows[t]["r_wait"] for t in done[:2]) and done[-1] < global_done[0],
                    "20 拍等待窗口应覆盖前两次 LDS，第三次也要早于全局读完成")
        if latency == 80:
            require(all(rows[t]["r_wait"] for t in done) and bars[1] < global_done[0],
                    "W0 等 R 时 W1 应完成三次共享读并先到达屏障")
            print(f"W0 等 R 时 W1 在第 {done} 拍完成 LDS，屏障在第 {release[0]} 拍释放")
        for r in rows:
            for port in ("sm", "gm"):
                if r[f"{port}_hold"] >= 0:
                    require(r[f"{port}_hold"] == r["commit"], f"{port} 停顿原因错误 {r}")
                    coverage.add(port)
            if r["sm_wb"] == 1 and r["gm_wb"] == 0 and r["done"] == 3:
                coverage.add("both")
    require(coverage == {"sm", "gm", "both"}, f"写回争用或同拍完成未覆盖 {coverage}")


def check_streams(tb, out, bench):
    for op in ("lds", "sts"):
        for pattern in ("broadcast", "linear", "conflict"):
            program = f"{op}_{pattern}"
            rows, data = trace(tb, bench / program, out)
            rounds = 4 if pattern == "conflict" else 1
            p = data["perf"]
            require(p[f"{op}_txn"] == 800 and p[f"{op}_replay"] == (rounds - 1) * 800,
                    f"{program} 轮数错误")
            # 用入口次序构造期望服务顺序，包含同拍出入队和所有冲突轮。
            order = [r["push"] for r in rows if r["push"] >= 0]
            require(all(order.count(w) == 200 for w in range(4)), f"{program} warp 请求数错误")
            service = [(r["cycle"], r["sm_issue"]) for r in rows if r["sm_issue"] >= 0]
            expected = [w for w in order for _ in range(rounds)]
            require(service and service == list(enumerate(expected, service[0][0])),
                    f"{program} 出现空拍、插队或丢轮")
            print(f"{program} 连续 {len(service)} 拍，每 {rounds} 拍启动一条请求")

    rows, data = trace(tb, bench / "mixed", out)
    shared = [r for r in rows if r["sm_wb"] >= 0]
    hidden = sum(r["r_wait"] for r in shared)
    starts = [r["cycle"] for r in rows if r["gm_start"] >= 0]
    # 只按同 warp 检查单槽约束。不同 warp 应在等 R 时就能启动。
    ends = [r["cycle"] for r in rows if r["gm_done"] >= 0]
    require(len(shared) == len(starts) == len(ends) == 400 and hidden > 0, "混合程序未重叠执行")
    for wid in (0, 2):
        issue = [r["cycle"] for r in rows if r["gm_start"] == wid]
        done = [r["cycle"] for r in rows if r["gm_done"] == wid]
        require(len(issue) == len(done) == 200 and
                all(a < b for a, b in zip(issue, done)) and
                all(a < b for a, b in zip(done, issue[1:])), f"W{wid} 的全局请求槽过早复用")
    # W0、W2 相距 16 KiB，第一对请求索引相同。下游须等，合并器已能接下一条。
    require(starts[1] < ends[0] and data["perf"]["l1_set_block"] > 0,
            "混合程序未覆盖同索引的在途请求")
    print(f"mixed 共 {data['perf']['cycles']} 拍，等 R 时完成 {hidden}/400 次共享读，"
          f"global 平均启动间隔 {(starts[-1] - starts[0]) / (len(starts) - 1):.2f} 拍")


if __name__ == "__main__":
    model, output, benchmarks = map(Path, sys.argv[1:])
    check_overlap(model, output)
    check_streams(model, output, benchmarks)
