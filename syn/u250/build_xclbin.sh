#!/usr/bin/env bash
# 默认从当前 RTL 重新打包，再按 link.cfg 链接。已有输入需显式指定 XO=/path/to/SK_afu.xo。
# 用法 ./build_xclbin.sh [out_dir]，默认后台运行，FOREGROUND=1 可等待 v++ 退出。
set -euo pipefail

repo=$(cd "$(dirname "$0")/../.." && pwd)
out=${1:-$repo/build/u250}
if [[ -z ${XO:-} ]]; then
    "$repo/syn/u250/build_xo.sh" "$out"
    export XO=$out/SK_afu.xo
fi
exec "$repo/syn/u250/build_xclbin_alt.sh" "$out" "$repo/syn/u250/link.cfg"
