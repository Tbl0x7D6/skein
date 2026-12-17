#!/usr/bin/env bash
# 把 SK_afu 打进 .xo（RTL kernel）。在安装了 U250 平台的机器上跑。
#
#   ./build_xo.sh [out_dir] [--lean]
#
# 走 Vivado 的 `ipx::package_project` + `package_xo`（见 package_xo.tcl）。手写 RTL
# 不能交给 `v++ -c`：v++ 会把它当 HLS 编，直接报 "Cannot find any design unit to
# elaborate"（P6.3 踩过）。
set -euo pipefail

repo=$(cd "$(dirname "$0")/../.." && pwd)
out=${1:-$repo/build/u250}
mkdir -p "$out"
out=$(cd "$out" && pwd)

# Vivado 会向已有 XO 追加 kernel。用空目录生成，在成功校验前保留上一次的产物。
stage=$(mktemp -d "$out/.package.XXXXXXXX")
trap 'rm -rf -- "$stage"' EXIT
src=$repo
if [[ ${2:-} == --lean ]]; then
    src=$stage/src
    mkdir -p "$src/syn/u250"
    cp -R "$repo/rtl" "$src/rtl"
    cp "$repo/syn/u250/kernel.xml" "$src/syn/u250/"
    sed -Ei 's/^(`define[[:space:]]+SK_(COALESCE|L1)[[:space:]]+)1\b/\10/' "$src/rtl/SK_config.vh"
    for flag in SK_COALESCE SK_L1; do
        grep -E "^.define[[:space:]]+$flag[[:space:]]+0\\b" "$src/rtl/SK_config.vh"
    done
elif [[ $# -gt 1 ]]; then
    echo "用法：$0 [out_dir] [--lean]" >&2
    exit 2
fi

"${VIVADO:-vivado}" -mode batch -nojournal -nolog -source "$repo/syn/u250/package_xo.tcl" \
    -tclargs "$src" "$stage"
for file in "$src"/rtl/{*.vh,*.sv,*/*.sv}; do
    unzip -p "$stage/SK_afu.xo" "*/${file##*/}" | cmp "$file" -
done
# 解包检查平台真正看到的约束，防止 RTL 和 IP 声明不一致。
reads=$(awk '$1 != "`define" {next} $2 == "SK_L1" {cache = $3} $2 == "SK_L1_MSHRS" {depth = $3}
             END {print cache ? depth : 1}' "$src/rtl/SK_config.vh")
unzip -p "$stage/SK_afu.xo" '*/component.xml' >"$stage/component.xml"
for entry in "NUM_READ_OUTSTANDING=$reads" NUM_WRITE_OUTSTANDING=1 MAX_BURST_LENGTH=1; do
    grep -F "BUSIFPARAM_VALUE.M_AXI_GMEM.${entry%=*}\">${entry#*=}</" "$stage/component.xml" >/dev/null ||
        { echo "m_axi_gmem 配置不符，应为 $entry" >&2; exit 1; }
done
mv -f "$stage/SK_afu.xo" "$out/SK_afu.xo"
(cd "$out" && sha256sum SK_afu.xo > SK_afu.xo.sha256)
echo "已校验并打包到 $out/SK_afu.xo"
cat "$out/SK_afu.xo.sha256"
