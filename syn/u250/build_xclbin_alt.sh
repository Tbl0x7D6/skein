#!/usr/bin/env bash
# 备用链接：换一个 connectivity 配置再链一遍，输出到单独的目录，
# 和正在跑的主链接互不干扰（各自的 build 目录 + --temp_dir）。
#
#   ./build_xclbin_alt.sh [out_dir] [cfg] [额外的 v++ 参数...]
#
# 默认是 link_slr0.cfg（CU 钉在 SLR0，DDR[0]）。换 SLR 试的时候传别的 cfg，
# 比如 ./build_xclbin_alt.sh build/u250_slr2 syn/u250/link_slr2.cfg。
# 后面跟的额外参数原样传给 v++ -l，比如换布局指令：
#   ./build_xclbin_alt.sh build/u250_ssi syn/u250/link_slr0.cfg \
#       --vivado.prop run.impl_1.STEPS.PLACE_DESIGN.ARGS.DIRECTIVE=SSI_SpreadLogic_high
# 要换核时钟就设 KERNEL_FREQ（默认 200 MHz，改成 150 能让时序/布线都松一点）。
# 默认输入是 build/u250/SK_afu.xo。精简核等其他输入用 XO 显式指定。
set -euo pipefail

repo=$(cd "$(dirname "$0")/../.." && pwd)
out=${1:-$repo/build/u250_slr0}
cfg=${2:-$repo/syn/u250/link_slr0.cfg}
extra=("${@:3}")
freq=${KERNEL_FREQ:-200}
platform=${PLATFORM:-/opt/xilinx/platforms/xilinx_u250_gen3x16_xdma_4_1_202210_1/xilinx_u250_gen3x16_xdma_4_1_202210_1.xpfm}
xo=$(realpath -e "${XO:-$repo/build/u250/SK_afu.xo}")
cfg=$(realpath -e "$cfg")
if [[ -f $platform ]]; then platform=$(realpath "$platform"); fi

mkdir -p "$out"
cd "$out"
out=$PWD
log=$out/link.log

# 链接可能在后台跑几小时。按内容保留独立输入，重新打包不会更换正在链接的文件。
sha=$(sha256sum "$xo" | cut -d' ' -f1)
input=$out/inputs/$sha/SK_afu.xo
mkdir -p "$(dirname "$input")"
if [[ ! "$xo" -ef "$input" ]]; then
    cp "$xo" "$input.tmp"
    mv -f "$input.tmp" "$input"
fi
echo "$sha  $input" | sha256sum -c -
# 上板脚本通过输出目录中的 SK_afu.xo 发现链接任务。
if [[ ! "$xo" -ef SK_afu.xo ]]; then
    cp "$input" SK_afu.xo.tmp
    mv -f SK_afu.xo.tmp SK_afu.xo
fi
echo "$sha  SK_afu.xo" > SK_afu.xo.sha256
sha256sum -c SK_afu.xo.sha256
printf 'source=%s\ninput=%s\nsha256=%s\nconfig=%s\nfrequency_MHz=%s\n' \
    "$xo" "$input" "$sha" "$cfg" "$freq" > "$log"

echo "链接日志：$log（config=$cfg，${freq} MHz，SHA256=$sha）"
# Vitis 2022.1 自带 xclbinutil，避免混用板卡机的 XRT，见 practice.md §2.1。
cmd=(env -u XILINX_XRT v++ -l --platform "$platform" --target hw
    --config "$cfg" --kernel_frequency "$freq" "${extra[@]}"
    --temp_dir "$out/_x" -o "$out/skein.xclbin" "$input")
if [[ ${FOREGROUND:-0} == 1 ]]; then
    exec "${cmd[@]}" >> "$log" 2>&1
fi
setsid nohup "${cmd[@]}" >> "$log" 2>&1 </dev/null &
echo "已在后台启动（pid $!），用 tail -f $log 看进度"
