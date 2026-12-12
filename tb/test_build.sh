#!/usr/bin/env bash
# 不需要 Vivado 或板卡。替身只覆盖打包与链接脚本的文件操作和外部命令退出码。
set -euo pipefail
cd "$(dirname "$0")/.."
tmp=$(mktemp -d)
trap 'rm -rf -- "$tmp"' EXIT
cp -R Makefile rtl tb syn "$tmp/"
mkdir -p "$tmp/sw/runtime" "$tmp/bin"
cp sw/runtime/skein_abi.h "$tmp/sw/runtime/"
cd "$tmp"
export PATH="$tmp/bin:$PATH"
unset MAKEFLAGS MFLAGS MAKEOVERRIDES BUILD XO VIVADO BUILD_RC LINK_RC

# 已构建时不重编。改头文件后，普通、波形、协议和扩展形状都应重编。
for model in obj_core/tb_core obj_core_trace/tb_core_trace obj_protocol_coal/tb_protocol obj_4x8/tb_core; do
    mkdir -p "build/${model%/*}"
    touch "build/$model"
    make -q "build/$model"
    make -n -W rtl/SK_config.vh "build/$model" | grep 'verilator --cc' >/dev/null
done
make -n build/obj_regfile/tb_regfile | grep 'verilator --binary.*--assert' >/dev/null

# 使构建和用例分别失败，另一条命令总是成功，防止管道或下一组覆盖返回值。
printf '#!/bin/sh\nexit "${BUILD_RC:-0}"\n' > bin/verilator
chmod +x bin/verilator
if BUILD_RC=1 make m5 CARGO=true >compile.log 2>&1; then echo 'm5 漏报构建失败'; exit 1; fi
if make m5 CARGO=false >case.log 2>&1; then echo 'm5 漏报用例失败'; exit 1; fi

cat > bin/vivado <<'PY'
#!/usr/bin/env python3
from pathlib import Path
import sys
import zipfile

rtl = Path(sys.argv[-2]) / "rtl"
if (rtl / "rtl").exists():
    sys.exit("重复打包嵌套了 rtl/rtl")
with zipfile.ZipFile(Path(sys.argv[-1]) / "SK_afu.xo", "x") as xo:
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
export FOREGROUND=1 XILINX_XRT=unused
syn/u250/build_xo_lean.sh >lean.log
syn/u250/build_xo_lean.sh >>lean.log
syn/u250/build_xo.sh >full.log
unzip -p build/u250_lean/SK_afu.xo '*/SK_config.vh' > lean.vh
for flag in SK_L1 SK_COALESCE; do
    grep -Eq "^.define +$flag +0" lean.vh
done
unzip -p build/u250/SK_afu.xo '*/SK_config.vh' | cmp rtl/SK_config.vh -
if VIVADO=false syn/u250/build_xo.sh; then echo '漏报打包失败'; exit 1; fi
(cd build/u250 && sha256sum -c SK_afu.xo.sha256)

XO=build/u250_lean/SK_afu.xo syn/u250/build_xclbin_alt.sh build/target >link.log
cmp build/u250_lean/SK_afu.xo build/target/actual-input.xo
syn/u250/build_xclbin_alt.sh build/target >>link.log
cmp build/u250/SK_afu.xo build/target/actual-input.xo
grep -Fx "sha256=$(sha256sum build/target/actual-input.xo | cut -d' ' -f1)" build/target/link.log >/dev/null
(cd build/target && sha256sum -c SK_afu.xo.sha256)
if LINK_RC=3 syn/u250/build_xclbin.sh >>link.log; then echo '漏报链接失败'; exit 1; fi
echo 'build-check PASS'
