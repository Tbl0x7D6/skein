#!/usr/bin/env bash
# M5 base 对照，关闭合并器和 L1。使用独立源码副本，连续打包也不会影响仓库配置。
set -euo pipefail

repo=$(cd "$(dirname "$0")/../.." && pwd)
exec "$repo/syn/u250/build_xo.sh" "${1:-$repo/build/u250_lean}" --lean
