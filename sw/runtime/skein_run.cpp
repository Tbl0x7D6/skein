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

#include "skein_device.h"

namespace {

using namespace skein;
constexpr uint32_t PTR_A = 0x1000;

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

class Runner : public ComputeUnit {
  public:
    using ComputeUnit::ComputeUnit;

    void run(const Args& args, const Layout& data) {
        configure(args.grid, args.block_dim, PTR_A, data.b, data.c, data.arg0);
        start();
        for (long poll = 0; poll < 20000000; poll++) {
            if (done()) return check_status();
        }
        die("等 done 超时");
    }

    void upload(const Layout& data) {
        for (auto offset : {PTR_A, data.b, data.c})
            ComputeUnit::upload(offset, data.bytes());
    }
    void download(const Layout& data) {
        ComputeUnit::download(data.c, data.bytes());
    }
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

void measure(Runner& runner, const Args& args, const std::string& uuid) {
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
            csv << (i - args.warmup) << ',' << uuid << ',' << runner.lanes() << ','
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
    Device board(args.xclbin);
    Runner runner(board);
    auto uuid = board.uuid.to_string();
    const auto ready = Clock::now();
    std::printf("UUID=%s group=%d BO=0x%llx init_us=%.3f\n", uuid.c_str(),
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
    measure(runner, args, uuid);
    return 0;
} catch (const std::exception& error) {
    std::fprintf(stderr, "错误：%s\n", error.what());
    return 1;
}
