// 独立于 XRT 验证上板主机的分块。包含所有能放进两个 1 MiB BO 的向量长度。
#include "../sw/runtime/skein_grid.h"

#include <cassert>
#include <cstdio>

using namespace skein::grid;

template <typename F> void reject(F fn) {
    try { fn(); } catch (const std::invalid_argument&) { return; }
    throw std::logic_error("没有拒绝非法分块或 BO");
}

static void vector_splits(uint32_t step) {
    for (uint32_t n = 1; n <= 2*MAX_WORDS; ++n) {
        auto p = partition(Work::vec, n, 2, Mode::parallel, step);
        const auto& a = p[0];
        const auto& b = p[1];
        assert(a.first == 0 && a.offset == 0 && a.words > 0 && a.words + b.words == n);
        assert(a.blocks + b.blocks == (n+step-1)/step);
        assert(!b.words || (a.blocks == b.first && b.offset == a.words && b.offset == step*b.first));
        for (const auto& s : p) {
            assert(s.blocks == (s.words+step-1)/step && s.words <= 81920);
            assert(s.upload() == 3*s.download() && s.download() == 64*((s.words+15)/16));
        }
        // 在所有合法的整块切点中，最慢 CU 的工作量应最小。
        for (uint32_t cut = step; cut < n; cut += step)
            assert(std::max(a.words,b.words) <= std::max(cut,n-cut));
        if (n <= MAX_WORDS) {
            auto solo = partition(Work::vec, n, 1, Mode::one, step);
            auto second = partition(Work::vec, n, 2, Mode::two, step);
            assert(!second[0].blocks && second[1].words == n);
            assert(solo[0].upload() == a.upload()+b.upload());
        }
    }
}

int main() {
    for (uint32_t step : {4096, 2048, 1024, 256}) vector_splits(step);
    for (uint32_t step : {0u, 15u, 17u, 81936u, UINT32_MAX})
        reject([&] { partition(Work::vec, 4096, 2, Mode::parallel, step); });
    // 第一份必须在整块边界结束，只有第二份可以用不足一块的空间。
    // 例如块长为 65536 字时，两份 BO 合计最多能容纳 65536 + 81920 字。
    for (uint32_t step = LINE/4; step <= MAX_WORDS; step += LINE/4) {
        const auto cut = MAX_WORDS/step*step;
        const auto limit = cut+MAX_WORDS;
        auto plans = partition(Work::vec, limit, 2, Mode::parallel, step);
        assert(plans[0].words == cut && plans[1].offset == cut && plans[1].words == MAX_WORDS);
        reject([&] { partition(Work::vec, limit+1, 2, Mode::parallel, step); });
    }
    for (auto mode : {Mode::serial, Mode::parallel}) {
        for (uint32_t cut = 1; cut < 32; ++cut) {
            auto p = partition(Work::vec, 65536, 2, mode, 2048, cut);
            assert(p[0].blocks == cut && p[1].blocks == 32-cut && p[1].first == cut);
            assert(p[1].offset == cut*2048 && p[0].words+p[1].words == 65536);
        }
        auto tail = partition(Work::vec, 8193, 2, mode, 4096, 2);
        assert(tail[1].first == 2 && tail[1].offset == 8192 && tail[1].words == 1);
        reject([&] { partition(Work::vec, 65536, 2, mode, 2048, 32); });
        reject([&] { partition(Work::vec, 65536, 2, mode, 2048, UINT32_MAX); });
        for (uint32_t cut : {19u, 21u})
            reject([&] { partition(Work::batch, 40, 2, mode, 4096, cut); });
    }
    reject([] { partition(Work::vec, 65536, 2, Mode::one, 2048, 17); });
    for (auto mode : {Mode::one, Mode::two, Mode::parallel, Mode::serial}) {
        const bool split = mode == Mode::parallel || mode == Mode::serial;
        auto half = partition(Work::rows, 1, 2, mode);
        assert(half[0].words+half[1].words == 4096);
        assert(half[0].b_words+half[1].b_words == (split ? 8192 : 4096));
        assert(half[0].b_offset == 0 && half[1].b_offset == 0);
        auto full = partition(Work::batch, 1, 2, mode);
        assert(reference(Work::batch, full).c == reference(Work::rows, half).c);
        for (uint32_t n = 1; n <= (split ? 40u : 20u); ++n) {
            auto p = partition(Work::batch, n, 2, mode);
            assert(p[0].words + p[1].words == n*4096);
            for (const auto& s : p) {
                assert(s.offset == s.first*4096 && s.words == s.blocks*4096);
                assert(s.b_offset == s.offset && s.b_words == s.words && s.blocks <= 20);
            }
        }
        for (auto work : {Work::bid, Work::vec, Work::batch, Work::rows}) {
            reject([&] { partition(work, 0, 2, mode); });
            reject([&] { partition(work, UINT32_MAX, 2, mode); });
        }
        reject([&] { partition(Work::vec, split ? 163841 : 81921, 2, mode); });
        reject([&] { partition(Work::batch, split ? 41 : 21, 2, mode); });
        reject([&] { partition(Work::bid, 256, 2, mode); });
        reject([&] { partition(Work::rows, 2, 2, mode); });
        if (mode != Mode::one) reject([&] { partition(Work::vec, 1, 1, mode); });
    }
    auto stamps = reference(Work::bid, partition(Work::bid, 255, 2, Mode::parallel));
    assert(stamps.c[128*32] == (2u<<29 | 127u<<21 | 128u<<5));
    assert(stamps.c.back() == (2u<<29 | 127u<<21 | 126u<<13 | 254u<<5 | 31u));

    constexpr uint64_t base = 0x6000000000, end = 0x6400000000;
    check_bo(2, 2, base, {0x5000000000});
    check_bo(2, 2, base+skein::BO_BYTES, {base});
    check_bo(2, 0x10002, base+skein::BO_BYTES, {base});
    check_bo(1, 0x10001, 0x5000000000, {base});
    check_bo(2, 2, end-skein::BO_BYTES, {});
    reject([&] { check_bo(2, 0x10001, base, {}); });
    reject([&] { check_bo(2, 0x10102, base, {}); });
    reject([&] { check_bo(2, 0x1000002, base, {}); });
    reject([&] { check_bo(2, -65534, base, {}); });
    reject([&] { check_bo(2, 0x10002, base, {base}); });
    reject([&] { check_bo(2, 1, base, {}); });
    reject([&] { check_bo(1, 1, base, {}); });
    reject([&] { check_bo(2, 2, base+4, {}); });
    reject([&] { check_bo(2, 2, base+skein::BO_BYTES-64, {base}); });
    reject([&] { check_bo(2, 2, end-skein::BO_BYTES+64, {}); });
    reject([&] { check_bo(2, 2, UINT64_MAX-63, {}); });
    std::puts("grid host PASS  4 × 163840 个向量长度、5120 种块长的容量、空闲 CU、行切分和块号");
}
