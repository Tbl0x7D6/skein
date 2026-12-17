//! 上板主机程序：XRT 原生 API + AXI-Lite 寄存器访问。
//!
//! 和仿真里 tb_core 走的是同一条主机流程：写 IMEM 镜像 → 写参数（含 BO 的
//! GMEM_BASE）→ 写 CTRL.start → 轮询 CTRL.done → 读 STATUS / 性能计数器 →
//! 比对内存。上面没有 kernel 参数（`krnl(...)`），全部用 `write_register` /
//! `read_register`，寄存器表见 docs/design.md §5.6。
//!
//! 自带两个和 cases/ 一致的负载（vecadd_stream n=1024、sgemm64 int32 64×64），
//! 数据生成器和 tools/src/case.rs 相同，参考值在主机上算，逐位比对。
//!
//! 编译（在板卡机上，XRT 头文件在 /usr/include/xrt）：
//!   g++ -O2 -std=c++17 -Wno-deprecated-declarations skein_run.cpp -o skein_run -lxrt_coreutil -luuid -pthread
//! （read_register/write_register 在 XRT 2.21 里标了 deprecated，但仍然是那条
//!   AXI-Lite 通路；换成 xrt::ip 要另开 user-managed IP，v0.1 不做。）
//!
//! 用法：
//!   ./skein_run --xclbin skein.xclbin --image build/sgemm64.bin --workload sgemm64 --stats
//!   ./skein_run --xclbin skein.xclbin --image build/vecadd.bin --workload vecadd
//!   ./skein_run --xclbin skein.xclbin --smoke      # 只做寄存器读写 + 形状检查
//!   追加 --warmup 3 --repeat 31 --csv samples.csv，预热和正式样本都逐项校验。
//!   矩阵乘可加 --random-first，第一次预热用与 RTL 对拍相同的随机矩阵。

#include <xrt/xrt_bo.h>
#include <xrt/xrt_device.h>
#include <xrt/xrt_kernel.h>
#include "skein_abi.h"

#include <algorithm>
#include <chrono>
#include <cstdint>
#include <cstdio>
#include <cstring>
#include <fstream>
#include <stdexcept>
#include <string>
#include <vector>

namespace {

// 控制寄存器（和 rtl/top/SK_ctrl.sv、docs/design.md §5.6 一致）
constexpr uint32_t REG_CTRL      = 0x000;
constexpr uint32_t REG_GRID      = 0x010;
constexpr uint32_t REG_BLOCK_DIM = 0x014;
constexpr uint32_t REG_PTR_A     = 0x018;
constexpr uint32_t REG_PTR_B     = 0x01C;
constexpr uint32_t REG_PTR_C     = 0x020;
constexpr uint32_t REG_ARG0      = 0x024;
constexpr uint32_t REG_ARG1      = 0x028;
constexpr uint32_t REG_ARG2      = 0x02C;
constexpr uint32_t REG_BASE_LO   = 0x030;
constexpr uint32_t REG_BASE_HI   = 0x034;
constexpr uint32_t REG_IMEM_ADDR = 0x038;
constexpr uint32_t REG_IMEM_DATA = 0x03C;
constexpr uint32_t REG_IMEM_WE   = 0x040;
constexpr uint32_t REG_STATUS    = 0x044;
constexpr uint32_t REG_SHAPE     = 0x048;
constexpr uint32_t REG_DBG_ADDR  = 0x04C;
constexpr uint32_t REG_DBG_SEL   = 0x050;
constexpr uint32_t REG_DBG_DATA  = 0x054;

// 调试扫描地址（docs/design.md §13）
constexpr uint8_t DBG_PERF_CYCLE = 0x30;
constexpr uint8_t DBG_PERF_RETIRED = 0x32;

// kernel.xml 里 `gmem_base`（连 m_axi_gmem 的那个指针参数）的 id 是 8，
// 前面 0..7 全是标量寄存器参数。BO 必须按这个参数的 memory group 分配，
// 早先写成 group_id(0)（= 标量参数 grid_dim）时 XRT 会去分配 host/userptr BO，
// 直接报 "failed to allocate userptr bo: Operation not permitted"。
constexpr int ARG_GMEM_BASE = 8;

// BO 里的布局（字节偏移，通过 S_PTR_* 传给程序）
constexpr uint32_t PTR_A = 0x1000;
constexpr uint32_t BO_BYTES = 1u << 20;
constexpr uint32_t SENTINEL = 0xcafecafeu;  // 两个负载的合法结果都不会取到该值

struct Args {
    std::string xclbin;
    std::string image;
    std::string workload = "vecadd";
    std::string csv;
    uint32_t block_dim = 16;
    uint32_t grid = 1;
    uint32_t warmup = 0;
    uint32_t repeat = 1;
    bool random_first = false;
    bool smoke = false;
    bool stats = false;
};

[[noreturn]] void die(const std::string& message) {
    throw std::runtime_error(message);
}

Args parse_args(int argc, char** argv) {
    Args args;
    for (int i = 1; i < argc; i++) {
        std::string arg = argv[i];
        auto next = [&]() -> std::string {
            if (i + 1 >= argc) die(arg + " 后面还差参数");
            return argv[++i];
        };
        if (arg == "--xclbin") {
            args.xclbin = next();
        } else if (arg == "--image") {
            args.image = next();
        } else if (arg == "--workload") {
            args.workload = next();
        } else if (arg == "--csv") {
            args.csv = next();
            if (args.csv.empty() || std::ifstream(args.csv)) die("--csv 需要新文件名");
        } else if (arg == "--repeat" || arg == "--warmup") {
            auto& n = arg == "--repeat" ? args.repeat : args.warmup;
            if (!skein::parse_dim(next().c_str(), n) || !args.repeat)
                die("--repeat 范围为 1 到 65535，--warmup 范围为 0 到 65535");
        } else if (arg == "--random-first") {
            args.random_first = true;
        } else if (arg == "--bdim" || arg == "--grid") {
            auto& dim = arg == "--bdim" ? args.block_dim : args.grid;
            if (!skein::parse_dim(next().c_str(), dim) || dim == 0)
                die(arg + " 必须是 1 到 65535 的整数");
        } else if (arg == "--stats") {
            args.stats = true;
        } else if (arg == "--smoke") {
            args.smoke = true;
        } else {
            die("不认识的参数：" + arg);
        }
    }
    if (args.xclbin.empty()) die("要给 --xclbin");
    if (args.smoke && (!args.csv.empty() || args.warmup || args.repeat != 1))
        die("--smoke 只做寄存器检查，计时需要提供 --image");
    if (!args.smoke && args.image.empty()) die("要给 --image（IMEM 镜像 .bin）");
    if (!args.smoke && args.workload != "vecadd" && args.workload != "vecadd_pad" && args.workload != "sgemm64")
        die("不认识的 workload：" + args.workload);
    if (args.random_first && (!args.warmup || args.workload != "sgemm64"))
        die("--random-first 需要 --workload sgemm64 和至少一次预热");
    if (args.grid != 1) die("内置负载没有按 BID 分工，只支持 --grid 1");
    return args;
}

// 分别对齐 vecadd_stream、vecadd_pad 和 sgemm64 的 TOML，尤其是 B/C 的 L1 索引。
struct Layout {
    uint32_t b, c, words, arg0;
    size_t bytes() const { return words * sizeof(uint32_t); }
};

Layout layout(const Args& args) {
    if (args.workload == "sgemm64") return {0x6000, 0x10000, 4096, 0};
    return {0x8000, args.workload == "vecadd_pad" ? 0x12000u : 0x10000u, 1024, 1024};
}

std::vector<uint32_t> load_words(const std::string& path) {
    std::ifstream file(path, std::ios::binary);
    if (!file) die("打不开 " + path);
    std::vector<char> bytes((std::istreambuf_iterator<char>(file)),
                            std::istreambuf_iterator<char>());
    if (bytes.size() % 4 != 0) die(path + " 不是 4 字节对齐的镜像");
    if (bytes.empty() || bytes.size() / 4 > skein::IMEM_WORDS)
        die(path + " 的镜像长度必须在 1 到 " + std::to_string(skein::IMEM_WORDS) + " 字之间");
    std::vector<uint32_t> words;
    for (size_t i = 0; i < bytes.size(); i += 4) {
        uint32_t word = 0;
        std::memcpy(&word, bytes.data() + i, 4);
        words.push_back(word);
    }
    return words;
}

class Runner {
  public:
    explicit Runner(const Args& args) : device_(0) {
        uuid_ = device_.load_xclbin(args.xclbin);
        // CU 默认是 shared 访问，XRT 2.21 在 shared 下会拒绝 read_register /
        // write_register（"Cannot read or write kernel with shared access"），
        // 所以显式开 exclusive。
        kernel_ = xrt::kernel(device_, uuid_, "SK_afu", xrt::kernel::cu_access_mode::exclusive);
        shape_ = read(REG_SHAPE);
        if (!lanes() || !warps()) die("无效的 SHAPE");
        group_ = kernel_.group_id(ARG_GMEM_BASE);
        bo_ = xrt::bo(device_, BO_BYTES, group_);
        map_ = bo_.map<uint32_t*>();
        std::memset(map_, 0, BO_BYTES);
    }

    uint32_t read(uint32_t offset) { return kernel_.read_register(offset); }
    void write(uint32_t offset, uint32_t value) { kernel_.write_register(offset, value); }
    uint32_t lanes() const { return shape_ & 0xffu; }
    uint32_t warps() const { return (shape_ >> 8) & 0xffu; }
    std::string uuid() const { return uuid_.to_string(); }
    int group() const { return group_; }
    uint64_t base() const { return bo_.address(); }

    uint32_t dbg(uint8_t addr, uint32_t wid = 0, uint32_t lane = 0) {
        if (wid >= warps() || lane >= lanes()) die("扫描口坐标超出 SHAPE");
        write(REG_DBG_SEL, skein::dbg_sel(lanes(), wid, lane));
        write(REG_DBG_ADDR, addr);
        return read(REG_DBG_DATA);
    }

    void load_imem(const std::vector<uint32_t>& image) {
        if (!(read(REG_CTRL) & 4)) die("写 IMEM 前 CU 仍忙");
        for (size_t i = 0; i < image.size(); i++) {
            write(REG_IMEM_ADDR, (uint32_t)i);
            write(REG_IMEM_DATA, image[i]);
            write(REG_IMEM_WE, 1);
        }
        // 读回同一设备的寄存器，让此前的 PCIe 写先完成。
        if (read(REG_SHAPE) != shape_) die("写 IMEM 后 SHAPE 改变");
    }

    void run(const Args& args, const Layout& data) {
        uint64_t address = base();
        write(REG_BASE_LO, (uint32_t)address);
        write(REG_BASE_HI, (uint32_t)(address >> 32));
        write(REG_GRID, args.grid);
        write(REG_BLOCK_DIM, args.block_dim);
        write(REG_PTR_A, PTR_A);
        write(REG_PTR_B, data.b);
        write(REG_PTR_C, data.c);
        write(REG_ARG0, data.arg0);
        write(REG_CTRL, 1);
        uint32_t ctrl = 0;
        // 每次 AXI-Lite 读 ≈ 1–2 µs（PCIe），2 千万次≈ 20–40 s：sgemm 只要几 ms，
        // 真挂了就早点报出来
        for (long poll = 0; poll < 20000000; poll++) {
            ctrl = read(REG_CTRL);
            if (ctrl & 0x2u) break;             // bit1 = done
        }
        if (!(ctrl & 0x2u)) die("等 done 超时");
        uint32_t status = read(REG_STATUS);
        if (status != 0) {
            char buf[64];
            std::snprintf(buf, sizeof buf, "STATUS = %u（0x%x）", status, status);
            die(buf);
        }
    }

    uint32_t* at(uint32_t offset) { return map_ + offset / 4; }
    void upload(const Layout& data) {
        for (auto offset : {PTR_A, data.b, data.c})
            bo_.sync(XCL_BO_SYNC_BO_TO_DEVICE, data.bytes(), offset);
    }
    void download(const Layout& data) {
        bo_.sync(XCL_BO_SYNC_BO_FROM_DEVICE, data.bytes(), data.c);
    }

  private:
    xrt::device device_;
    xrt::uuid uuid_;
    xrt::kernel kernel_{};
    xrt::bo bo_{};
    int group_ = -1;
    uint32_t shape_ = 0;
    uint32_t* map_ = nullptr;
};

// 和 tools/src/case.rs 一样的生成器
uint32_t vecadd_a(uint32_t i) { return (uint32_t)((int32_t)(i * 3u) + 1); }
uint32_t vecadd_b(uint32_t i) { return (uint32_t)((int32_t)(i * 7u) + 2); }
uint32_t matmul_a(uint32_t i) { return (uint32_t)((int32_t)(i % 7) - 3); }
uint32_t matmul_b(uint32_t i) { return (uint32_t)((int32_t)(i % 5) - 2); }

uint32_t random_word(uint32_t& seed) {
    seed = 1664525u * seed + 1013904223u;
    return (seed >> 24) - 128u;
}

std::vector<uint32_t> prepare(uint32_t* a, uint32_t* b, const Layout& data, bool matrix, bool randomize) {
    // 和 cases/bench/sgemm64/variants.py 的 SEEDS、random_input 一致。
    uint32_t seed_a = 1729, seed_b = 13007;
    std::vector<uint32_t> expected(data.words);
    for (uint32_t i = 0; i < data.words; i++) {
        if (!matrix) {
            a[i] = vecadd_a(i);
            b[i] = vecadd_b(i);
            expected[i] = a[i] + b[i];
        } else {
            a[i] = randomize ? random_word(seed_a) : matmul_a(i);
            b[i] = randomize ? random_word(seed_b) : matmul_b(i);
        }
    }
    if (matrix) {
        // 与汇编的分块、转置和累加顺序无关，按行列逐个算点积。uint32_t 自然模 2^32。
        for (int i = 0; i < 64; i++)
            for (int j = 0; j < 64; j++)
                for (int k = 0; k < 64; k++)
                    expected[64*i+j] += a[64*i+k] * b[64*k+j];
    }
    if (std::find(expected.begin(), expected.end(), SENTINEL) != expected.end())
        die("有合法结果与未写哨兵相同");
    return expected;
}

using Clock = std::chrono::steady_clock;
auto ns(Clock::time_point a, Clock::time_point b) {
    return std::chrono::duration_cast<std::chrono::nanoseconds>(b - a).count();
}

void measure(Runner& runner, const Args& args) {
    const Layout data = layout(args);
    auto a = runner.at(PTR_A);
    auto b = runner.at(data.b);
    auto c = runner.at(data.c);
    auto expected = prepare(a, b, data, args.workload == "sgemm64", args.random_first);
    std::ofstream csv;
    if (!args.csv.empty()) {
        csv.exceptions(std::ios::failbit | std::ios::badbit);
        csv.open(args.csv);
        csv << "sample,uuid,lanes,warps,threads,group,bo_address,ptr_a,ptr_b,ptr_c,checked,"
               "h2d_bytes,d2h_bytes,h2d_ns,launch_ns,d2h_ns,e2e_ns";
        for (const auto& field : skein::PERF) csv << ',' << field.name;
        csv << '\n';
    }

    for (uint32_t i = 0; i < args.warmup + args.repeat; i++) {
        if (args.random_first && i == 1) {
            std::printf("首次预热随机矩阵 PASS，切回标准输入\n");
            expected = prepare(a, b, data, true, false);
        }
        // 每轮都将 C 哨兵发回设备，防止漏写时读回上一轮的正确值。
        std::fill_n(c, data.words, SENTINEL);
        const auto start = Clock::now();
        runner.upload(data);
        const auto uploaded = Clock::now();
        runner.run(args, data);
        const auto done = Clock::now();
        runner.download(data);
        const auto end = Clock::now();

        unsigned bad = 0;
        for (uint32_t j = 0; j < data.words; j++) {
            if (c[j] == expected[j]) continue;
            if (++bad <= 5)
                std::fprintf(stderr, "C[%u] 期望 0x%08x 实际 0x%08x\n", j, expected[j], c[j]);
        }
        if (bad) die("第 " + std::to_string(i+1) + " 次启动有 " + std::to_string(bad) + " 项不匹配");
        if (i < args.warmup) continue;

        if (csv.is_open()) {
            csv << (i - args.warmup) << ',' << runner.uuid() << ',' << runner.lanes() << ','
                << runner.warps() << ',' << args.block_dim << ',' << runner.group() << ','
                << runner.base() << ',' << PTR_A << ',' << data.b << ',' << data.c << ','
                << data.words << ',' << 3*data.bytes() << ',' << data.bytes() << ','
                << ns(start, uploaded) << ',' << ns(uploaded, done) << ',' << ns(done, end)
                << ',' << ns(start, end);
            for (const auto& field : skein::PERF) csv << ',' << runner.dbg(field.addr);
            csv << '\n';
        }
    }
    if (csv.is_open()) csv.close();
    std::printf("跑完：cycles=%u retired=%u\n", runner.dbg(DBG_PERF_CYCLE), runner.dbg(DBG_PERF_RETIRED));
    if (args.stats) {
        if (!runner.dbg(0x58)) die("--stats 需要带 R3 计数器的镜像");
        for (const auto& field : skein::PERF)
            std::printf("%s=%u\n", field.name, runner.dbg(field.addr));
    }
    std::printf("%s PASS，预热 %u 次，正式 %u 次，每次比对 %u 项\n",
                args.workload.c_str(), args.warmup, args.repeat, data.words);
}

}  // namespace

int main(int argc, char** argv) try {
    Args args = parse_args(argc, argv);
    std::vector<uint32_t> image;
    if (!args.smoke) image = load_words(args.image);
    const auto init = Clock::now();
    Runner runner(args);
    const auto ready = Clock::now();
    std::printf("UUID=%s group=%d BO=0x%llx init_us=%.3f\n", runner.uuid().c_str(),
                runner.group(), (unsigned long long)runner.base(), ns(init, ready) / 1e3);

    std::printf("xclbin: %s\n", args.xclbin.c_str());
    std::printf("SHAPE：%u lane/warp × %u warp\n", runner.lanes(), runner.warps());

    if (args.smoke) {
        // 寄存器读写 smoke：GMEM_BASE_HI 是普通的 R/W 寄存器，写回原值就行
        uint32_t saved = runner.read(REG_BASE_HI);
        runner.write(REG_BASE_HI, 0xDEADBEEFu);
        uint32_t got = runner.read(REG_BASE_HI);
        runner.write(REG_BASE_HI, saved);
        std::printf("寄存器读写：%s（写了 0xdeadbeef，读回 0x%08x）\n",
                    got == 0xDEADBEEFu ? "PASS" : "FAIL", got);
        return got == 0xDEADBEEFu ? 0 : 1;
    }

    if (args.block_dim > runner.lanes() * runner.warps() || args.block_dim % runner.lanes() != 0)
        die("--bdim 需要为 lane 数的整数倍，且不超过 SHAPE 的线程容量");
    const auto begin = Clock::now();
    runner.load_imem(image);
    std::printf("imem_words=%zu imem_us=%.3f\n", image.size(), ns(begin, Clock::now()) / 1e3);
    measure(runner, args);
    return 0;
} catch (const std::exception& error) {
    std::fprintf(stderr, "错误：%s\n", error.what());
    return 1;
}
