"""用实际的合并器请求重放 256 组直接映射 L1，区分运行中的脏行驱逐与结束写回。"""

from collections import deque
import csv
import json
from pathlib import Path
import subprocess
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "sw/tests"))
from board_bench import require


def replay(path, blocks):
    cache, dirty = {}, set()
    reads, victims, evicted = deque(), deque(), []
    write = None
    block, pending, scans = -1, 0, 0

    def drained():
        require(not (dirty or reads or victims or write or pending), f"{path} 块间仍有未完成的事务")

    with path.open() as stream:
        for row in csv.DictReader(stream):
            op = row["event"]
            cycle, bid, addr, flush = (int(row[k]) for k in ("cycle", "bid", "addr", "flush"))
            if bid != block:
                drained()
                require(bid == block+1, "BID 不连续")
                cache.clear()
                block = bid
            if op in ("LD", "ST"):
                line = addr & ~63
                idx = (line//64)%256
                old = cache.get(idx)
                if old != line:
                    victim = None
                    if old in dirty:
                        dirty.remove(old)
                        victim = dict(request=cycle, old=hex(old), new=hex(line))
                        victims.append(victim)
                    reads.append((line, victim))
                    cache[idx] = line
                if op == "ST":
                    dirty.add(line)
            elif op == "AW":
                require(not write and not pending, "写回前没有排空读")
                if flush:
                    dirty.remove(addr)
                    scans += 1
                    write = dict(flush=True)
                else:
                    write = victims.popleft()
                    require(write["old"] == hex(addr), "驱逐行地址与 AXI AW 不符")
                    write["aw"] = cycle
            elif op == "B":
                require(write and bool(flush) == bool(write.get("flush")), "AXI B 缺少对应的 AW")
                write["b"] = cycle
                write = None
            elif op == "AR":
                line, victim = reads.popleft()
                require(line == addr and not write, "替换读地址或顺序错误")
                if victim:
                    require(victim["request"] < victim["aw"] < victim["b"] < cycle, "替换读没有等到 B")
                    victim["ar"] = cycle
                    evicted.append(victim)
                pending += 1
            elif op == "R":
                pending -= 1
                require(pending >= 0, "R 缺少对应的 AR")
            else:
                raise ValueError(op)
    drained()
    require(block+1 == blocks, "没有覆盖全部 block")
    return evicted, scans


def test(build, out, step, b, delay):
    # 所有试验使用完全相同的 4096 个输入字、保护区、IMEM 和 CPU 结果。
    grid = build/"grid"
    case = grid/"latency-20/vec4096-4096-1-0-1"
    expected = json.loads((case/"state.json").read_text())["mem"]
    blocks = 4096//step
    name = f"{step}-{b:x}-{delay}"
    path, state = out/(name+".csv"), out/(name+".json")
    cmd = [build/"obj_8x4/tb_core", "--image", grid/"vec.bin", "--bdim", "32", "--grid", str(blocks),
           "--gmem-base", "0x50fffff000", "--axi-rd-latency", str(delay), "--axi-wr-latency", str(delay),
           "--dump-lines", path, "--dump-state", state, "--mem-window", "gmem", "0xaffc0", "4128"]
    for k, v in dict(PTR_A=0x1000, PTR_B=b, PTR_C=0xb0000, ARG0=4096, ARG1=0, ARG2=step).items():
        cmd += ["--set", f"{k}={v}"]
    for i, base in enumerate((0x1000, b, 0xaffc0)):
        cmd += ["--gmem-init", str(base), case/f"{case.name}.gmem.{i}.bin"]
    subprocess.run(cmd, check=True)
    data = json.loads(state.read_text())
    require(data["status"] == 0 and data["mem"] == expected, f"{path} 输出或保护区不同")
    victims, scans = replay(path, blocks)
    # B 的索引比 C 超前 128 或 192 行，回绕后才会撞上先前写的 C。
    distance = 256 - (b//64)%256
    require(len(victims) == blocks*max(0, step//16-distance), f"{path} 驱逐次数与行映射不符")
    perf = data["perf"]
    require(perf["axi_rd_txn"] == 768 and len(victims)+scans == perf["axi_wr_txn"] == 256,
            f"{path} AXI 事务总数发生变化")
    result = dict(block_words=step, ptr_b=hex(b), delay=delay, blocks=blocks,
                  evictions=len(victims), flush_writes=scans)
    for k in ("cycles", "flush_cycles", "retired", "stall_mem", "stall_mixed", "axi_rd_txn", "axi_wr_txn"):
        result[k] = perf[k]
    for k in ("old", "new", "request", "aw", "b", "ar"):
        result["first_"+k] = victims[0][k] if victims else ""
    return result


if __name__ == "__main__":
    build = Path(sys.argv[1])
    out = build / "grid/lines"
    out.mkdir(exist_ok=True)
    report = out / "report.csv"
    report.unlink(missing_ok=True)
    rows = [test(build, out, step, b, delay) for delay in (20, 80) for b in (0x56000, 0x57000)
            for step in (256, 512, 1024, 2048, 4096)]
    with report.open("x", newline="") as stream:
        writer = csv.DictWriter(stream, fieldnames=rows[0].keys(), lineterminator="\n")
        writer.writeheader()
        writer.writerows(rows)
    print(f"grid L1 PASS  {len(rows)} 组驱逐、结束写回及替换顺序，见 {report}")
