"""用连续 ADDI 的实际发射记录验证轮询次序、空拍和收尾。用法见 make fetch。"""

import csv
import json
from pathlib import Path
import subprocess
import sys


def check(tb, image, output, warps):
    trace = output / f"warp{warps}.csv"
    state = output / f"warp{warps}.json"
    for path in (trace, state):
        path.unlink(missing_ok=True)
    subprocess.run([tb, "--image", image, "--bdim", str(4 * warps),
                    "--dump-issue", trace, "--dump-state", state], check=True)

    # 每轮 W0..Wn-1 发出同一 PC，直到 PC=2000 的 EXIT。空拍在时间戳里。
    with trace.open() as file:
        issued = csv.DictReader(file)
        for pc in range(2001):
            for wid in range(warps):
                expected = {"cycle": str(4 * pc + wid), "wid": str(wid), "pc": str(pc)}
                actual = next(issued, None)
                if actual != expected:
                    raise ValueError(f"{trace} 期望 {expected}，读到 {actual}")
        if next(issued, None) is not None:
            raise ValueError(f"{trace} 在 EXIT 之后还有发射")

    data = json.loads(state.read_text())
    if (data["status"], data["warpsz"], data["nwarp"]) != (0, 4, 4):
        raise ValueError(f"{state} 要求 4×4 正常结束")
    for wid in range(4):
        target = 2000 if wid < warps else 0
        if [r[1] for r in data["warps"][wid]["gpr"]] != [target] * 4:
            raise ValueError(f"{state} W{wid} 的 r1 期望 {target}")

    # 末次发射后还要等四拍提交 EXIT、一拍检测结束和 258 拍扫描干净的 L1。
    last = 4 * 2000 + warps - 1
    perf = data["perf"]
    expected = dict(cycles=last + 1 + 4 + 1 + 258, issued=2001 * warps,
                    retired=2001 * warps, replay=0, stall_pipe=2000 * (4 - warps) + 4,
                    stall_no_warp=1, flush_cycles=258)
    for key, want in expected.items():
        if perf[key] != want:
            raise ValueError(f"{state} {key} 期望 {want}，读到 {perf[key]}")
    print(f"{warps} warp 全部 {perf['issued']} 次发射正确，核内 {perf['cycles']} 拍", flush=True)


if __name__ == "__main__":
    tb, image, output = map(Path, sys.argv[1:])
    output.mkdir(parents=True, exist_ok=True)
    for active in range(1, 5):
        check(tb, image, output, active)
