// R8。用法见 docs/practice.md。每个进程装载一份镜像，可单独、串行或并行启动命名 CU。
#include "skein_device.h"
#include "skein_grid.h"

#include <charconv>
#include <map>

namespace {
using namespace skein;
using namespace skein::grid;

struct Args {
    std::string xclbin, banks, image, csv, program, mode;
    uint32_t n = 0, warmup = 0, repeat = 1, block_words = 4096, cu1_blocks = 0;
    bool smoke = false, guard = false;
};

Args parse(int argc, char** argv) {
    Args a;
    for (int i = 1; i < argc; ++i) {
        std::string key = argv[i];
        if (key == "--smoke") { a.smoke = true; continue; }
        if (key == "--guard") { a.guard = true; continue; }
        if (++i == argc) die(key + " 缺少参数");
        std::string value = argv[i];
        auto number = [&]() {
            uint32_t n = 0;
            const char* end = value.data() + value.size();
            auto result = std::from_chars(value.data(), end, n);
            if (result.ec != std::errc() || result.ptr != end) die(key + " 必须是十进制非负整数");
            return n;
        };
        if (key == "--xclbin") a.xclbin = value;
        else if (key == "--banks") a.banks = value;
        else if (key == "--image") a.image = value;
        else if (key == "--csv") a.csv = value;
        else if (key == "--program") a.program = value;
        else if (key == "--mode") a.mode = value;
        else if (key == "--size") a.n = number();
        else if (key == "--repeat") a.repeat = number();
        else if (key == "--warmup") a.warmup = number();
        else if (key == "--block-words") a.block_words = number();
        else if (key == "--cu1-blocks") a.cu1_blocks = number();
        else die("未知参数 " + key);
    }
    if (a.xclbin.empty() || a.banks.empty() || a.banks.size() > 2 || a.banks.find_first_not_of("12") != std::string::npos)
        die("需要 --xclbin 和 --banks，按 CU 编号给出 DDR 通道，如 2、22 或 21");
    if (!a.smoke && (a.image.empty() || a.csv.empty() || std::ifstream(a.csv) ||
                     !a.repeat || a.repeat > 65535 || a.warmup > 65535))
        die("需要 --image、新文件 --csv 和有效的预热、采样次数");
    if (a.program != "vec" && a.block_words != 4096) die("--block-words 只用于向量加");
    return a;
}

struct Slot {
    ComputeUnit cu;
    Slice plan;
    uint32_t number, arg2;
    uint32_t idle_cycles = 0;
    int64_t start_ns = 0, done_ns = 0;
    std::vector<uint32_t> expected;

    Slot(const Device& board, uint32_t id, Slice p, uint32_t arg)
        : cu(board, id), plan(p), number(id), arg2(arg) {}

    void configure(uint32_t n) {
        if (!plan.blocks) return;
        cu.configure(plan.blocks, THREADS, A, B, C, n);
        cu.write(REG_ARG1, plan.first);
        cu.write(REG_ARG2, arg2);
    }

    void prepare(const Args& args, const Data& data, const std::vector<uint32_t>& image) {
        if (args.guard) std::fill_n(cu.at(0), BO_BYTES/4, SENTINEL ^ number);
        if (plan.blocks) {
            cu.load_imem(image);
            configure(args.n);
            const uint64_t base = cu.read(REG_BASE_LO) | (uint64_t(cu.read(REG_BASE_HI)) << 32);
            if (base != cu.base() || cu.read(REG_GRID) != plan.blocks || cu.read(REG_BLOCK_DIM) != THREADS ||
                cu.read(REG_PTR_A) != A || cu.read(REG_PTR_B) != B || cu.read(REG_PTR_C) != C ||
                cu.read(REG_ARG0) != args.n || cu.read(REG_ARG1) != plan.first || cu.read(REG_ARG2) != arg2)
                die("启动参数或 BO 高低地址读回失败");
            if (plan.a_words) std::copy_n(data.a.data()+plan.offset, plan.a_words, cu.at(A));
            if (plan.b_words) std::copy_n(data.b.data()+plan.b_offset, plan.b_words, cu.at(B));
            std::fill_n(cu.at(C), plan.download()/4, SENTINEL);
        } else {
            idle_cycles = cu.dbg(DBG_PERF_CYCLE);
        }
        // 功能检查保护整份 BO（含空闲核），计时检查保护 C 到最后一条缓存行末尾。
        const uint32_t begin = args.guard ? 0 : C;
        const uint32_t bytes = args.guard ? BO_BYTES : plan.download();
        expected.assign(cu.at(begin), cu.at(begin)+bytes/4);
        if (plan.words) std::copy_n(data.c.data()+plan.offset, plan.words, expected.data()+(C-begin)/4);
    }

    void upload(bool guard) {
        if (guard) return cu.upload(0, BO_BYTES);
        cu.upload(A, Slice::bytes(plan.a_words));
        cu.upload(B, Slice::bytes(plan.b_words));
        cu.upload(C, plan.download());
    }

    void download(bool guard) {
        if (guard) return cu.download(0, BO_BYTES);
        cu.download(C, plan.download());
    }

    void verify(bool guard) {
        if (!plan.blocks && (!(cu.read(REG_CTRL) & 4) || cu.dbg(DBG_PERF_CYCLE) != idle_cycles))
            die("空闲 CU 意外启动");
        const uint32_t begin = guard ? 0 : C;
        auto got = cu.at(begin);
        for (size_t i = 0; i < expected.size(); ++i) {
            if (expected[i] == got[i]) continue;
            std::fprintf(stderr, "CU%u BO[0x%zx] 期望 0x%08x，读到 0x%08x\n",
                         number, begin+4*i, expected[i], got[i]);
            die("计算结果或保护区错误");
        }
    }
};

// 计时从第一个 start 前到最后一个 done 返回。并行模式先发完所有 start，再交替轮询。
// 轮换启动顺序，避免总让同一块较大的子任务占到先手。
int64_t launch(const std::vector<Slot*>& order, Mode mode, Clock::time_point begin) {
    auto start = [&](Slot& slot) {
        slot.start_ns = ns(begin, Clock::now());
        slot.done_ns = 0;
        slot.cu.start();
    };
    auto poll = [&](Slot& slot) {
        if (slot.cu.done()) slot.done_ns = ns(begin, Clock::now());
        else if (Clock::now() - begin > std::chrono::seconds(10)) die("等待 CU 完成超时");
    };
    if (mode == Mode::serial) {
        for (auto slot : order) {
            start(*slot);
            while (!slot->done_ns) poll(*slot);
        }
    } else {
        for (auto slot : order) start(*slot);
        size_t pending = order.size();
        while (pending) {
            for (auto slot : order) {
                if (slot->done_ns) continue;
                poll(*slot);
                if (slot->done_ns) --pending;
            }
        }
    }
    return ns(begin, Clock::now());
}

void measure(const Args& args, const Device& board, std::vector<Slot>& slots, Mode mode) {
    std::ofstream csv;
    csv.exceptions(std::ios::failbit | std::ios::badbit);
    csv.open(args.csv);
    csv << "program,size,block_words,mode,guard,sample,uuid,cu,group,bo_address,first,grid,offset,words,b_words,"
           "h2d_bytes,d2h_bytes,h2d_ns,config_ns,run_ns,status_ns,d2h_ns,e2e_ns,start_ns,done_ns";
    for (const auto& field : PERF) csv << ',' << field.name;
    csv << '\n';
    std::vector<Slot*> order;
    for (auto& slot : slots)
        if (slot.plan.blocks) order.push_back(&slot);
    for (uint32_t i = 0; i < args.warmup + args.repeat; ++i) {
        for (auto slot : order)
            std::fill_n(slot->cu.at(C), slot->plan.download()/4, SENTINEL);
        const auto begin = Clock::now();
        for (auto& slot : slots) slot.upload(args.guard);
        const auto uploaded = Clock::now();
        for (auto slot : order) slot->configure(args.n);
        const auto configured = Clock::now();
        const auto run_ns = launch(order, mode, configured);
        for (auto slot : order) slot->cu.check_status();
        const auto checked = Clock::now();
        for (auto& slot : slots) slot.download(args.guard);
        const auto end = Clock::now();
        for (auto& slot : slots) slot.verify(args.guard);
        std::reverse(order.begin(), order.end());
        if (i < args.warmup) continue;

        for (auto& slot : slots) {
            const auto& p = slot.plan;
            csv << args.program << ',' << args.n << ',' << (args.program == "vec" ? args.block_words : 0)
                << ',' << args.mode << ',' << args.guard << ','
                << i-args.warmup << ',' << board.uuid.to_string() << ',' << slot.number << ','
                << slot.cu.group() << ',' << slot.cu.base() << ',' << p.first << ',' << p.blocks << ','
                << p.offset << ',' << p.words << ',' << p.b_words << ','
                << (args.guard ? BO_BYTES : p.upload()) << ',' << (args.guard ? BO_BYTES : p.download()) << ','
                << ns(begin, uploaded) << ',' << ns(uploaded, configured) << ',' << run_ns << ','
                << ns(configured, checked)-run_ns << ',' << ns(checked, end) << ',' << ns(begin, end) << ','
                << slot.start_ns << ',' << slot.done_ns;
            for (const auto& field : PERF) csv << ',' << (p.blocks ? slot.cu.dbg(field.addr) : 0u);
            csv << '\n';
        }
    }
    csv.close();
    std::printf("%s %u %s PASS，预热 %u 次，正式 %u 次\n", args.program.c_str(), args.n,
                args.mode.c_str(), args.warmup, args.repeat);
}
}  // namespace

int main(int argc, char** argv) try {
    const auto args = parse(argc, argv);
    const std::map<std::string, Work> jobs = {{"bid",Work::bid}, {"vec",Work::vec},
                                              {"batch",Work::batch}, {"rows",Work::rows}};
    const std::map<std::string, Mode> modes = {{"one",Mode::one}, {"two",Mode::two},
                                              {"serial",Mode::serial}, {"parallel",Mode::parallel}};
    if (!args.smoke && (!jobs.count(args.program) || !modes.count(args.mode)))
        die("需要 --program bid/vec/batch/rows 和 --mode one/two/serial/parallel");
    const auto work = args.smoke ? Work::bid : jobs.at(args.program);
    const auto mode = args.smoke ? Mode::one : modes.at(args.mode);
    const auto plans = partition(work, args.smoke ? 1 : args.n, args.banks.size(), mode,
                                 args.block_words, args.cu1_blocks);
    std::vector<uint32_t> image;
    if (!args.smoke) image = load_words(args.image);
    Device board(args.xclbin);
    std::vector<Slot> slots;
    std::vector<uint64_t> addresses;
    slots.reserve(plans.size());
    for (unsigned i = 0; i < plans.size(); ++i) {
        auto& cu = slots.emplace_back(board, i+1, plans[i], work == Work::vec ? args.block_words : i+1).cu;
        if (cu.lanes() != 8 || cu.warps() != 4 || !(cu.read(REG_CTRL) & 4)) die("CU 仍忙或 SHAPE 不是 8×4");
        std::printf("CU%u group=0x%x bank=%u BO=0x%llx first=%u grid=%u\n", i+1, cu.group(), group_bank(cu.group()),
                    (unsigned long long)cu.base(), plans[i].first, plans[i].blocks);
        check_bo(args.banks[i]-'0', cu.group(), cu.base(), addresses);
        addresses.push_back(cu.base());
        cu.write(REG_ARG2, i+1);
    }
    for (auto& slot : slots)
        if (slot.cu.read(REG_ARG2) != slot.number) die("CU 寄存器访问未隔离");
    if (args.smoke) return 0;
    const auto data = reference(work, plans);
    for (auto& slot : slots) slot.prepare(args, data, image);
    measure(args, board, slots, mode);
    return 0;
} catch (const std::exception& error) {
    std::fprintf(stderr, "错误：%s\n", error.what());
    return 1;
}
