// XRT 和 Verilator 主机共用的硬件接口约定，见 docs/design.md §5.6。
#pragma once

#include <cstdint>
#include <cstdlib>

namespace skein {
constexpr uint32_t IMEM_WORDS = 4096;  // SK_IMEM_KB * 1024 / 4

// AXI-Lite 的 GRID_DIM/BLOCK_DIM 为 16 位。允许传 0 检查非法启动。
inline bool parse_dim(const char* text, uint32_t& value) {
    if (!*text || *text == '-') return false;
    char* end = nullptr;
    auto n = std::strtoul(text, &end, 0);
    if (*end || n > 0xffffu) return false;
    value = static_cast<uint32_t>(n);
    return true;
}
}  // namespace skein
