// R8 的主机分工。坐标和长度用 32 位字表示，传给设备的地址、DMA 长度用字节表示。
// 本文件无需 XRT，普通主机可独立检查分块、输入和写区间。
#pragma once

#include "skein_abi.h"

#include <algorithm>
#include <stdexcept>
#include <string>
#include <vector>

namespace skein::grid {
constexpr uint32_t A = 0x1000, B = 0x56000, C = 0xb0000;
constexpr uint32_t THREADS = 32, MATRIX = 64*64, LINE = 64;
constexpr uint32_t MAX_WORDS = (BO_BYTES-C)/4;
static_assert(A % LINE == 0 && B % LINE == 0 && C % LINE == 0 && BO_BYTES % LINE == 0);
static_assert(A + MAX_WORDS*4 <= B && B + MAX_WORDS*4 <= C && MAX_WORDS == 20*MATRIX);

// 一个向量 block 处理整数条 64 B 行。一张矩阵可占一个 block，或把上下半张各交给一个 block。
enum class Work { bid, vec, batch, rows };
enum class Mode { one, two, serial, parallel };  // 仅 CU1、仅 CU2、分块串行、分块并行

struct Slice {
    uint32_t first = 0, blocks = 0;  // 全局首块和本地 GRID。blocks 为 0 时禁止启动
    uint32_t offset = 0, words = 0;  // 全局输出区间 [offset, offset + words)
    uint32_t a_words = 0, b_words = 0, b_offset = 0;

    static constexpr uint32_t bytes(uint32_t n) { return (4*n + LINE-1) / LINE * LINE; }
    uint32_t upload() const { return bytes(a_words) + bytes(b_words) + bytes(words); }
    uint32_t download() const { return bytes(words); }
};

inline std::vector<Slice> partition(Work work, uint32_t n, unsigned cus, Mode mode,
                                    uint32_t block_words = 4096, uint32_t cu1_blocks = 0) {
    if ((cus != 1 && cus != 2) || (cus == 1 && mode != Mode::one))
        throw std::invalid_argument("CU 数与运行方式不符");
    const unsigned used = mode == Mode::one || mode == Mode::two ? 1 : 2;
    const uint32_t limit = work == Work::bid ? 255 : work == Work::rows ? 1 :
                           used*MAX_WORDS / (work == Work::batch ? MATRIX : 1);
    // 在乘 4096、向上取整或分配空间前检查原始长度。
    if (!n || n > limit) throw std::invalid_argument("工作量越界，上限 " + std::to_string(limit));
    if (work == Work::vec && (!block_words || block_words > MAX_WORDS || block_words % (LINE/4)))
        throw std::invalid_argument("向量块必须能放进单个 BO 且为 16 字的整数倍");
    const uint32_t stride = work == Work::vec ? block_words :
                            work == Work::bid ? THREADS : work == Work::rows ? MATRIX/2 : MATRIX;
    const uint32_t words = work == Work::vec ? n : n*(work == Work::bid ? THREADS : MATRIX);
    const uint32_t blocks = (words+stride-1)/stride;
    std::vector<Slice> plans(cus);
    // 例如 8193 个字占三块。把只含一个字的尾块与一个满块放在一起，
    // 避免 CU1 算 8192 个字、CU2 只算 1 个字。单块任务仍交给 CU1。
    const bool short_tail = blocks > 1 && words % stride != 0;
    // 默认按字数均摊。非零时移动整块切点，比较两条内存路径的服务时间。
    if (cu1_blocks && (used != 2 || cu1_blocks >= blocks))
        throw std::invalid_argument("指定块数时两个 CU 都必须有工作");
    const uint32_t split = cu1_blocks ? cu1_blocks : blocks/used + (blocks%used && !short_tail);
    uint32_t first = 0;
    for (unsigned i = 0; i < used; ++i) {
        auto& p = plans[mode == Mode::two ? 1 : i];
        p.blocks = i == 0 ? split : blocks-first;
        if (!p.blocks) continue;
        p.first = first;
        p.offset = first*stride;
        p.words = std::min(p.blocks*stride, words-p.offset);
        if (work != Work::bid) {
            p.a_words = p.words;
            p.b_words = work == Work::rows ? MATRIX : p.words;
            p.b_offset = work == Work::rows ? 0 : p.offset;
        }
        if (p.offset*4 % LINE || C + p.download() > BO_BYTES ||
            A + Slice::bytes(p.a_words) > B || B + Slice::bytes(p.b_words) > C)
            throw std::invalid_argument("分块未对齐或超出 BO");
        first += p.blocks;
    }
    return plans;
}

// XRT 2.21 的 xcl_bo_flags 把 bank 放在 [15:0]，slot 放在 [23:16]。
// 仅核对 DDR 时提取 bank。向 xrt::bo 传的仍是完整 group_id(8)。
inline unsigned group_bank(int group) {
    if (static_cast<uint32_t>(group) > 0xffffffu)
        throw std::invalid_argument("XRT memory group 超出 24 位");
    return static_cast<uint16_t>(group);
}

// U250 202210_1 的有效 DDR[1]/[2] 范围。上板脚本另从 xclbin 和 xrt-smi 核对。
inline void check_bo(unsigned bank, int group, uint64_t base, const std::vector<uint64_t>& previous) {
    const uint64_t begin = (4ull+bank) << 36;
    if ((bank != 1 && bank != 2) || group_bank(group) != bank || base % LINE ||
        base < begin || base > begin + (16ull<<30) - BO_BYTES)
        throw std::invalid_argument("CU 的 group 或 BO 地址与 DDR 映射不符");
    for (auto other : previous)
        if (base < other + BO_BYTES && other < base + BO_BYTES)
            throw std::invalid_argument("CU 的 BO 重叠");
}

struct Data {
    std::vector<uint32_t> a, b, c;
};

// 先算一份完整输入和参考输出，再给各 CU 拷子区间，保证改变 CU 数不改变问题。
inline Data reference(Work work, const std::vector<Slice>& plans) {
    uint32_t words = 0;
    for (const auto& p : plans) words += p.words;
    Data data;
    data.c.resize(words);
    if (work == Work::bid) {
        unsigned cu = 0;
        for (const auto& p : plans) {
            ++cu;
            for (uint32_t i = 0; i < p.words; ++i) {
                const uint32_t bid = i/THREADS;
                data.c[p.offset+i] = cu<<29 | p.blocks<<21 | bid<<13 | (p.first+bid)<<5 | i%THREADS;
            }
        }
        return data;
    }
    // 与 skein-case 的 random_i32、R7 的两颗种子相同。每个矩阵取序列的下一段。
    auto fill = [words](auto& dst, uint32_t seed) {
        dst.resize(words);
        for (auto& x : dst) {
            seed = 1664525u * seed + 1013904223u;
            x = (seed >> 24) - 128u;
        }
    };
    fill(data.a, 1729);
    fill(data.b, 13007);
    if (work == Work::vec) {
        for (uint32_t i = 0; i < words; ++i) data.c[i] = data.a[i] + data.b[i];
    } else {
        for (uint32_t m = 0; m < words; m += MATRIX)
            for (unsigned i = 0; i < 64; ++i)
                for (unsigned j = 0; j < 64; ++j)
                    for (unsigned k = 0; k < 64; ++k)
                        data.c[m+64*i+j] += data.a[m+64*i+k] * data.b[m+64*k+j];
    }
    return data;
}
}  // namespace skein::grid
