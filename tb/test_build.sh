#!/usr/bin/env bash
# 不需要 Vivado 或板卡。用替身检查独立实现、打包和链接的命令行、输入文件与退出码。
set -euo pipefail
cd "$(dirname "$0")/.."
tmp=$(mktemp -d)
trap 'rm -rf -- "$tmp"' EXIT
cp -R Makefile rtl tb syn cases "$tmp/"
mkdir -p "$tmp/sw/runtime" "$tmp/sw/tests" "$tmp/bin"
cp sw/runtime/skein_abi.h "$tmp/sw/runtime/"
cp sw/tests/watch_xclbin.sh "$tmp/sw/tests/"
cd "$tmp"
export PATH="$tmp/bin:$PATH"
unset MAKEFLAGS MFLAGS MAKEOVERRIDES BUILD XO VIVADO BUILD_RC LINK_RC IMPL_MSHRS IMPL_SHAPES IMPL_PERIOD

python3 tb/test_link.py

# Vivado 在目录和正文里各写一次内部约束检查。任意一处非零都不能放行。
PYTHONPATH=syn/u250 python3 - <<'PY'
from check_link import timing
from pathlib import Path

path = Path("timing.rpt")
checks = "checking no_clock (0)\nchecking unconstrained_internal_endpoints (0)\n"
summary = "WNS(ns)\n-------\n0.05 0 0 32 0.01 0 0 32 0.0 0 0 32\nAll user specified timing constraints are met."
path.write_text(checks * 2 + summary)
if timing(path) != dict(wns=0.05, whs=0.01, wpws=0):
    raise ValueError("时序摘要解析错误")
for invalid in (checks + checks.replace("clock (0)", "clock (1)") + summary,
                checks.replace("endpoints (0)", "endpoints (5)") + checks + summary,
                checks * 2 + summary.replace("0.01", "-0.01"), summary):
    path.write_text(invalid)
    try:
        timing(path)
    except ValueError:
        continue
    raise ValueError("接受了错误的时序或约束报告")
PY

# 已构建时不重编。改头文件或核内检查器后，各种模型都应带断言重编。
for model in obj_core/tb_core obj_core_trace/tb_core_trace obj_protocol_coal/tb_protocol obj_4x8/tb_core obj_8x4/tb_core \
             obj_mshr1/tb_core obj_protocol_mshr2/tb_protocol; do
    mkdir -p "build/${model%/*}"
    touch "build/$model"
    make -q "build/$model"
    make -n -W rtl/SK_config.vh "build/$model" | grep 'verilator --cc' >/dev/null
    for checker in tb/tb_fetch_checks.sv tb/tb_lsu_checks.sv tb/tb_global_checks.sv; do
        make -n -W "$checker" "build/$model" >checker.log
        grep -e '--assert' checker.log >/dev/null
        grep -F "$checker" checker.log >/dev/null
    done
done
for depth in 1 2 4; do
    for model in "obj_mshr$depth/tb_core" "obj_protocol_mshr$depth/tb_protocol"; do
        make -n -W rtl/SK_config.vh "build/$model" >model.log
        grep -F -- "-DSK_L1_MSHRS=$depth " model.log >/dev/null
    done
done
make -n build/obj_regfile/tb_regfile | grep 'verilator --binary.*--assert' >/dev/null

# 使构建和用例分别失败，另一条命令总是成功，防止管道或下一组覆盖返回值。
printf '#!/bin/sh\nexit "${BUILD_RC:-0}"\n' > bin/verilator
chmod +x bin/verilator
if BUILD_RC=1 make m5 CARGO=true >compile.log 2>&1; then echo 'm5 漏报构建失败'; exit 1; fi
if make m5 CARGO=false >case.log 2>&1; then echo 'm5 漏报用例失败'; exit 1; fi

# 失败或返回成功却没有生成新的快照，都不能沿用旧的报告。
mkdir -p build/bench/random/sgemm64
touch build/bench/{report.md,report.csv}
if BUILD_RC=1 make -W rtl/SK_config.vh bench CARGO=true >compile.log 2>&1; then echo 'bench 漏报构建失败'; exit 1; fi
test ! -e build/bench/report.md
test ! -e build/bench/report.csv
for cargo in false true; do
    touch build/bench/{report.md,report.csv,random/sgemm64/state.json}
    if make bench CARGO="$cargo" >bench.log 2>&1; then echo "bench 漏报 $cargo"; exit 1; fi
    test ! -e build/bench/report.md
    test ! -e build/bench/report.csv
    test ! -e build/bench/random/sgemm64/state.json
done
for target in bench-4x8 bench-8x4; do
    mkdir -p "build/$target"/{16,32}
    touch "build/$target"/{16,32}/report.{md,csv}
    if make "$target" CARGO=false >"$target.log" 2>&1; then echo "$target 漏报对拍失败"; exit 1; fi
    for report in "build/$target"/{16,32}/report.{md,csv}; do
        test ! -e "$report"
    done
done
mkdir -p build/bench-shapes
touch build/bench-shapes/report.{md,csv}
if make bench-shapes CARGO=false >compare.log 2>&1; then echo 'bench-shapes 漏报失败'; exit 1; fi
test ! -e build/bench-shapes/report.md
test ! -e build/bench-shapes/report.csv
mkdir -p build/mshr build/obj_protocol_mshr1
printf '#!/bin/sh\nexit 0\n' >build/obj_protocol_mshr1/tb_protocol
chmod +x build/obj_protocol_mshr1/tb_protocol
touch build/mshr/report.{md,csv}
if make mshr-1 CARGO=false >mshr.log 2>&1; then echo 'mshr 漏报对拍失败'; exit 1; fi
test ! -e build/mshr/report.md
test ! -e build/mshr/report.csv

cat > bin/vivado <<'PY'
#!/usr/bin/env python3
from pathlib import Path
import sys
import zipfile
import os
import re

if any(p.endswith("/impl_afu.tcl") for p in sys.argv):
    shape, period, *sources = sys.argv[sys.argv.index("-tclargs") + 1:]
    out = Path.cwd()
    depth = ""
    if sources[0] == "-mshrs":
        _, depth, *sources = sources
        assert depth in ("1", "2", "4")
    root = Path(sources[0]).parents[1]
    base = root / "build" / "impl" / f"{period}ns"
    assert out == (base / f"mshr{depth}" if depth else base) / shape
    expected = root / "rtl/core" / "SK_regfile.sv"
    assert [Path(s) for s in sources if s.endswith("/SK_regfile.sv")] == [expected]
    assert all(Path(s).is_file() for s in sources)
    Path("summary.txt").write_text(f"{shape} {period}\n")
    sys.exit(0)

rtl = Path(sys.argv[-2]) / "rtl"
if (rtl / "rtl").exists():
    sys.exit("重复打包嵌套了 rtl/rtl")
with zipfile.ZipFile(Path(sys.argv[-1]) / "SK_afu.xo", "x") as xo:
    config = (rtl / "SK_config.vh").read_text()
    def define(name):
        return int(re.search(r"^`define\s+" + name + r"\s+(\d+)", config, re.M)[1])
    depth = define("SK_L1_MSHRS") if define("SK_L1") else 1
    params = dict(MAX_BURST_LENGTH=1, NUM_READ_OUTSTANDING=os.getenv("BAD_DEPTH", depth),
                  NUM_WRITE_OUTSTANDING=1)
    xo.writestr("ip/component.xml", "".join(
        f'<value id="BUSIFPARAM_VALUE.M_AXI_GMEM.{key}">{value}</value>' for key, value in params.items()))
    for path in rtl.rglob("*.vh"):
        xo.write(path, "src/" + path.name)
    for path in rtl.rglob("*.sv"):
        xo.write(path, "src/" + path.name)
PY
cat > bin/v++ <<'SH'
#!/usr/bin/env bash
set -eu
[[ -z ${XILINX_XRT+x} ]]
# 记录真正传进命令的输入。
cp "${!#}" actual-input.xo
exit "${LINK_RC:-0}"
SH
chmod +x bin/vivado bin/v++
# 多种形状各自生成报告。已有旧报告也不能掩盖实现失败。
make -j2 impl VIVADO=vivado IMPL_SHAPES="4x8 8x4" IMPL_PERIOD=6.667 >impl.log
grep -Fx '4x8 6.667' impl.log >/dev/null
grep -Fx '8x4 6.667' impl.log >/dev/null
make impl VIVADO=vivado IMPL_MSHRS=2 >/dev/null
test -f build/impl/5.000ns/mshr2/4x4/summary.txt
if make impl VIVADO=false IMPL_SHAPES=4x8 IMPL_PERIOD=6.667 >impl.log 2>&1; then
    echo '漏报实现失败'
    exit 1
fi

export FOREGROUND=1 XILINX_XRT=unused
syn/u250/build_xo_lean.sh >lean.log
syn/u250/build_xo_lean.sh >>lean.log
syn/u250/build_xo.sh >full.log
unzip -p build/u250_lean/SK_afu.xo '*/SK_config.vh' > lean.vh
for flag in SK_L1 SK_COALESCE; do
    grep -Eq "^.define +$flag +0" lean.vh
done
unzip -p build/u250/SK_afu.xo '*/SK_config.vh' | cmp rtl/SK_config.vh -
for shape in 4x4 4x8 8x4; do
    syn/u250/build_xo.sh "build/$shape" --shape "$shape" >>full.log
    unzip -p "build/$shape/SK_afu.xo" '*/SK_config.vh' >shape.vh
    grep -Eq "^.define +SK_NUM_LANES +${shape%x*}\\b" shape.vh
    grep -Eq "^.define +SK_NUM_WARPS +${shape#*x}\\b" shape.vh
    grep -Eq '^.define +SK_L1 +1\b' shape.vh
done
for args in '--shape' '--shape 8x8' '--shape 4x8 --shape 4x4' '--lean --bad'; do
    if syn/u250/build_xo.sh build/u250 $args >>full.log 2>&1; then
        echo "漏报错误打包参数 $args"
        exit 1
    fi
done
unzip -p build/u250/SK_afu.xo '*/SK_config.vh' | cmp rtl/SK_config.vh -
if BAD_DEPTH=99 syn/u250/build_xo.sh; then echo '漏报在途深度不符'; exit 1; fi
if VIVADO=false syn/u250/build_xo.sh; then echo '漏报打包失败'; exit 1; fi
(cd build/u250 && sha256sum -c SK_afu.xo.sha256)

XO=build/u250_lean/SK_afu.xo syn/u250/build_xclbin_alt.sh build/target >link.log
cmp build/u250_lean/SK_afu.xo build/target/actual-input.xo
syn/u250/build_xclbin_alt.sh build/target >>link.log
cmp build/u250/SK_afu.xo build/target/actual-input.xo
grep -Fx "sha256=$(sha256sum build/target/actual-input.xo | cut -d' ' -f1)" build/target/link.log >/dev/null
(cd build/target && sha256sum -c SK_afu.xo.sha256)
if LINK_RC=3 syn/u250/build_xclbin.sh >>link.log; then echo '漏报链接失败'; exit 1; fi

# P6 入口必须看每步的退出码。smoke 成功不能掩盖矩阵乘失败，同目录换镜像也需要重测。
mkdir -p build/board
touch build/board/{vecadd,sgemm64}.bin
cat >bin/ssh <<'SH'
#!/usr/bin/env bash
case "${!#}" in
    'ls -d '*) echo /compile/build/test/SK_afu.xo ;;
    'if pgrep '*) echo 'SIZE 4' ;;
    'cat '*) printf '%s' "$IMAGE" ;;
    *'tar xzf'*) cat >/dev/null ;;
    *'xrt-smi'*) echo 'platform' ;;
    *' | tail'*) echo '远端管道吞掉了退出码'; exit 0 ;;
    *'--workload sgemm64'*) echo attempt >>attempts; exit "$MATRIX_RC" ;;
    *'skein_run'*) echo PASS ;;
    *) exit 2 ;;
esac
SH
printf '#!/bin/sh\nexit 0\n' >bin/sleep
chmod +x bin/ssh bin/sleep
export BUILD_HOST=compile BOARD_HOST=board BUILD_REPO=/compile BOARD_REPO=/board IMAGE=0001
watch=(bash sw/tests/watch_xclbin.sh 1 600)
if MATRIX_RC=1 "${watch[@]}" >watch.log; then echo '漏报板测失败'; exit 1; fi
test ! -e build/p6_watch/test.done
MATRIX_RC=0 "${watch[@]}" >>watch.log
test -s build/p6_watch/test.done
MATRIX_RC=1 "${watch[@]}" >>watch.log
if IMAGE=0002 MATRIX_RC=1 "${watch[@]}" >>watch.log; then echo '复用了旧镜像的 PASS'; exit 1; fi
test ! -e build/p6_watch/test.done
test "$(wc -l <attempts)" = 3
echo 'build-check PASS'
