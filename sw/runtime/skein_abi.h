// XRT 和 Verilator 主机共用的硬件接口约定，见 docs/design.md §5.6。
#pragma once

#include <cstdint>
#include <cstdlib>

namespace skein {
constexpr uint32_t IMEM_WORDS = 4096;  // SK_IMEM_KB * 1024 / 4
constexpr uint32_t BO_BYTES = 1u << 20;   // SK_GMEM_KB * 1024，每个 CU 一份
constexpr uint32_t SENTINEL = 0xcafecafeu;  // 未写的输出字

// SK_perf 的调试地址。保留 0x44..0x52 给按指令类的退休计数。
struct PerfCounter {
    uint8_t addr;
    const char* name;
};
constexpr PerfCounter PERF[] = {
    {0x30, "cycles"},        {0x31, "issued"},        {0x32, "retired"},
    {0x33, "replay"},        {0x34, "barriers"},      {0x35, "stall_no_warp"},
    {0x36, "lsu_busy"},      {0x37, "lds_txn"},       {0x38, "sts_txn"},
    {0x39, "lds_replay"},    {0x3a, "axi_rd_txn"},    {0x3b, "axi_wr_txn"},
    {0x3c, "axi_rd_beats"},  {0x3d, "axi_wr_beats"},  {0x3e, "axi_busy"},
    {0x3f, "l1_rd_hit"},     {0x40, "l1_rd_miss"},    {0x41, "l1_wr_hit"},
    {0x42, "l1_wr_miss"},    {0x43, "l1_wb"},
    {0x53, "active_lanes"},  {0x54, "sts_replay"},    {0x55, "stall_pipe"},
    {0x56, "stall_mem"},     {0x57, "stall_mixed"},   {0x58, "flush_cycles"},
    {0x59, "drain_cycles"},  {0x5a, "axi_stall"},     {0x5b, "axi_resp_wait"},
    {0x5c, "replay_dep"},    {0x5d, "replay_slot"},   {0x5e, "replay_fence"},
    {0x5f, "fma_lanes"},     {0x60, "axi_rd_sum"},    {0x61, "axi_rd_peak"},
    {0x62, "axi_rd_active"}, {0x63, "mshr_sum"},      {0x64, "mshr_peak"},
    {0x65, "mshr_full"},     {0x66, "mshr_block"},    {0x67, "l1_set_block"},
};
constexpr uint8_t CLASS_BASE = 0x44;
constexpr int NUM_CLASS = 15;

// SHAPE 的两个计数各占 8 位。和 SK_ctrl 一样，单个元素仍保留 1 位编号。
inline unsigned index_width(uint32_t count) {
    unsigned bits = 1;
    while ((1u << bits) < count) ++bits;
    return bits;
}

inline uint32_t dbg_sel(uint32_t lanes, uint32_t wid, uint32_t lane) {
    return (wid << index_width(lanes)) | lane;
}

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
