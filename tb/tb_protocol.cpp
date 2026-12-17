// 用真实 SK_top 端口跨 launch 测试。常规 case 每次重建模型，无法覆盖未排空的响应。
// 多笔 64 B 单拍读按 AR 顺序返回，AW / W 可按任意顺序到达，错误数据故意非零。
#include <algorithm>
#include <array>
#include <cstdint>
#include <deque>
#include <iostream>
#include <stdexcept>
#include <string>
#include <vector>

#include "VSK_top.h"
#include "verilated_fst_c.h"

namespace {
using Word = uint32_t;
constexpr Word CTRL = 0, GRID = 0x10, BLOCK = 0x14, PTR_A = 0x18;
constexpr Word IMEM_ADDR = 0x38, IMEM_DATA = 0x3c, IMEM_WE = 0x40, STATUS = 0x44;
constexpr Word DBG_ADDR = 0x4c, DBG_SEL = 0x50, DBG_DATA = 0x54;
constexpr Word OK = 0, BAD_INSN = 1, UNALIGNED = 2, SMEM_OOB = 3, GMEM_OOB = 4;
constexpr Word PC_OOB = 6, BAD_LAUNCH = 7;
constexpr Word EXIT = 0x0400003a, BAR = 0x0200003a, NOP = 0x3a, BAD = 0x3b;
constexpr Word LOAD = 0x62, LOAD64 = 0x04000062;  // LDG r1,[r0] / [r0+64]
constexpr Word STORE = 0x63, SET42 = 0x02a00050;  // STG [r0],r1 / ADDI r1,r0,42
constexpr Word BASE16K = 0x004000d6;             // LUM r3,4
constexpr Word EVICT = 0x1862, STORE_LAST = 0xfc001863;  // LDG [r3] / STG [r3-64]

// RI 操作数位置与 SK_decode 对应。多 warp 的测试都按 4×4 编码。
constexpr Word ri(Word op, Word rd, Word ra, Word imm = 0) {
    return (imm << 20) | (ra << 11) | (rd << 6) | op;
}
constexpr Word WID = ri(0x39, 1, 2), LINE = ri(0x13, 2, 1, 6), LD3 = ri(0x22, 3, 2);

void check(bool ok, const std::string& msg) {
    if (!ok) throw std::runtime_error(msg);
}

void expect(Word got, Word want, const std::string& what) {
    check(got == want, what + " 期望 " + std::to_string(want) + "，实际 " + std::to_string(got));
}

struct Memory {
    std::vector<Word> words = std::vector<Word>((1 << 20) / 4);
    std::array<Word, 16> write_data{};
    uint64_t strb = 0;
    struct Read {
        std::array<Word, 16> data;
        unsigned wait;
        bool error, last;
    };
    std::deque<Read> pending;
    unsigned reads = 0, writes = 0, write_wait = 0;
    unsigned peak = 0, active = 0, sum = 0, held = 0, ar_with_r = 0;
    unsigned fail_at = 0, no_last_at = 0;
    bool burst_return = false; // 只延迟第一笔，后续 R 连续到达
    unsigned rd_delay = 2, wr_delay = 2, ar_stall = 0, aw_stall = 0, w_stall = 0;
    bool have_aw = false, have_w = false;
    bool fail_r = false, fail_b = false;
    size_t wr = 0;

    bool busy() const { return !pending.empty() || have_aw || have_w; }

    void drive(VSK_top& d) const {
        d.m_axi_arready = pending.size() < 8 && !ar_stall;
        d.m_axi_awready = !have_aw && !aw_stall;
        d.m_axi_wready = !have_w && !w_stall;
        d.m_axi_rvalid = !pending.empty() && !pending.front().wait;
        if (d.m_axi_rvalid) {
            const Read& r = pending.front();
            d.m_axi_rlast = r.last;
            d.m_axi_rresp = r.error ? 2 : 0;
            std::copy(r.data.begin(), r.data.end(), &d.m_axi_rdata[0]);
        }
        d.m_axi_bvalid = have_aw && have_w && !write_wait;
        d.m_axi_bresp = fail_b ? 2 : 0;
    }

    size_t line(uint64_t addr, unsigned size, unsigned len) {
        check((addr & 63) == 0 && addr <= words.size() * 4 - 64, "AXI 行地址越界或未对齐");
        check(size == 6 && len == 0, "AXI 事务必须是一行");
        return addr / 4;
    }

    // 只读取上升沿前的端口值。分别记录 AW、W，收到 B 之前不接受下一笔。
    void sample(const VSK_top& d) {
        sum += pending.size();
        if (!pending.empty()) ++active;
        for (auto& read : pending) if (read.wait) --read.wait;
        if (d.m_axi_rvalid && !d.m_axi_rready) ++held;
        if (d.m_axi_rvalid && d.m_axi_rready) pending.pop_front();
        if (write_wait) --write_wait;
        if (d.m_axi_arvalid && ar_stall) --ar_stall;
        if (d.m_axi_awvalid && aw_stall) --aw_stall;
        if (d.m_axi_wvalid && w_stall) --w_stall;
        if (d.m_axi_arvalid && d.m_axi_arready) {
            if (d.m_axi_rvalid && d.m_axi_rready) ++ar_with_r;
            auto rd = line(d.m_axi_araddr, d.m_axi_arsize, d.m_axi_arlen);
            ++reads;
            Read r{{}, (burst_return && reads > 1) ? 0 : rd_delay,
                   fail_r || reads == fail_at, reads != no_last_at};
            std::copy_n(words.begin() + rd, 16, r.data.begin());
            pending.push_back(r);
            peak = std::max(peak, unsigned(pending.size()));
        }
        if (d.m_axi_awvalid && d.m_axi_awready) {
            wr = line(d.m_axi_awaddr, d.m_axi_awsize, d.m_axi_awlen);
            have_aw = true;
            write_wait = wr_delay;
        }
        if (d.m_axi_wvalid && d.m_axi_wready) {
            check(d.m_axi_wlast, "AXI WLAST 缺失");
            std::copy_n(&d.m_axi_wdata[0], 16, write_data.begin());
            strb = d.m_axi_wstrb;
            have_w = true;
            write_wait = wr_delay;
        }
        if (d.m_axi_bvalid && d.m_axi_bready) {
            ++writes;
            if (!fail_b) {
                for (unsigned byte = 0; byte < 64; byte++) {
                    if (!((strb >> byte) & 1)) continue;
                    Word mask = 0xffu << (8 * (byte % 4));
                    Word& dst = words[wr + byte / 4];
                    dst = (dst & ~mask) | (write_data[byte / 4] & mask);
                }
            }
            have_aw = have_w = false;
        }
    }
};

struct Bench {
    VSK_top d;
    Memory mem;
    VerilatedFstC trace;
    uint64_t ticks = 0, deadline = 0;

    void tick() {
        check(ticks < deadline, "等待握手或完成超时");
        mem.drive(d);
        d.clk = 0;
        d.eval();
        if (trace.isOpen()) trace.dump(ticks * 2);
        if (d.aresetn) mem.sample(d);
        d.clk = 1;
        d.eval();
        if (trace.isOpen()) trace.dump(ticks * 2 + 1);
        ++ticks;
    }

    void reset() {
        deadline = ticks + 15000;
        mem = Memory{};
        d.aresetn = 0;
        d.s_awvalid = d.s_wvalid = d.s_bready = d.s_arvalid = d.s_rready = 0;
        d.smem_ld_we = d.smem_rd_en = 0;
        for (unsigned i = 0; i < 4; ++i) tick();
        d.aresetn = 1;
        tick();
        write(BLOCK, 4);
    }

    void write(Word addr, Word data, Word strobe = 15, Word response = 0) {
        d.s_awaddr = addr;
        d.s_awvalid = 1;
        while (!d.s_awready) tick();
        tick();
        d.s_awvalid = 0;
        d.s_wdata = data;
        d.s_wstrb = strobe;
        d.s_wvalid = 1;
        while (!d.s_wready) tick();
        tick();
        d.s_wvalid = 0;
        d.s_bready = 1;
        while (!d.s_bvalid) tick();
        expect(d.s_bresp, response, "AXI-Lite BRESP");
        tick();
        d.s_bready = 0;
    }

    Word read(Word addr, unsigned stall = 0) {
        d.s_araddr = addr;
        d.s_arvalid = 1;
        while (!d.s_arready) tick();
        tick();
        d.s_arvalid = 0;
        while (!d.s_rvalid) tick();
        Word value = d.s_rdata;
        for (unsigned i = 0; i < stall; ++i) {
            tick();
            check(d.s_rvalid, "背压期间撤销了 RVALID");
            expect(d.s_rdata, value, "背压期间 RDATA 改变");
            expect(d.s_rresp, 0, "背压期间 RRESP 改变");
        }
        expect(d.s_rresp, 0, "AXI-Lite RRESP");
        d.s_rready = 1;
        tick();
        d.s_rready = 0;
        return value;
    }

    Word debug(Word addr) {
        write(DBG_ADDR, addr);
        return read(DBG_DATA);
    }

    Word reg(Word w, Word lane, Word index) {
        write(DBG_SEL, w * 4 + lane);
        return debug(index);
    }

    void load(const std::vector<Word>& code) {
        for (unsigned pc = 0; pc < code.size(); ++pc) {
            write(IMEM_ADDR, pc);
            write(IMEM_DATA, code[pc]);
            write(IMEM_WE, 1);
        }
    }

    void start(const std::vector<Word>& code) {
        load(code);
        write(CTRL, 1);
    }

    void finish(Word status) {
        while (!(read(CTRL) & 2)) {}
        expect(read(STATUS), status, "STATUS");
    }

    void run(const std::vector<Word>& code, Word status = OK) {
        start(code);
        finish(status);
    }
};

}  // namespace

int main(int argc, char** argv) {
    Verilated::commandArgs(argc, argv);
    if (argc < 2) return 2;
    std::string mode = argv[1];
    bool cached = mode != "base" && mode != "coal";
    unsigned depth = mode.rfind("mshr", 0) == 0 ? std::stoul(mode.substr(4)) : 4;
    Verilated::traceEverOn(argc > 2);
    Bench b;
    if (argc > 2) {
        b.d.trace(&b.trace, 99);
        b.trace.open(argv[2]);
    }
    unsigned passed = 0, failed = 0;
    auto test = [&](const std::string& name, auto body) {
        try {
            b.reset();
            body();
            check(!b.mem.busy(), "done 后仍有未完成的 AXI 事务");
            ++passed;
        } catch (const std::exception& err) {
            std::cerr << mode << " / " << name << " FAIL " << err.what() << '\n';
            ++failed;
        }
    };
    Memory& mem = b.mem;
    test("单独启动 B", [&] {
        mem.rd_delay = 180;
        mem.words[0] = 77;
        mem.words[16] = 88;
        b.run({LOAD64, EXIT});
        expect(b.debug(1), 88, "r1");
    });
    for (unsigned delay : {180u, 0u, 80u}) {
        test("连续启动 / 读延迟 " + std::to_string(delay), [&] {
            mem.rd_delay = delay;
            mem.ar_stall = delay == 180 ? 0 : 27;
            mem.words[0] = 77;
            mem.words[16] = 88;
            b.run({LOAD, NOP, BAD, EXIT}, BAD_INSN);
            bool pending = mem.busy();
            b.run({LOAD64, EXIT});
            expect(b.debug(1), 88, "B 的 r1");
            check(!pending, "A 报完成时仍在等 R");
            expect(mem.reads, mode == "base" ? 5 : 2, "读事务数");
        });
    }
    test("排空期间的读错不覆盖首错", [&] {
        mem.rd_delay = 100;
        mem.fail_r = true;
        b.run({LOAD, NOP, BAD, EXIT}, BAD_INSN);
        expect(b.debug(0x2b), 3, "trap PC");
        check(b.debug(0x59) > 0, "没有记录异常排空");
        expect(b.debug(0x5b), 100, "异常排空仍需等待 R");
        expect(b.debug(0x58), 0, "异常不启动正常 flush");
        check(!mem.busy(), "读错误尚未返回");
        mem.fail_r = false;
        b.run({EXIT});
        expect(b.debug(0x59), 0, "异常重启清零 drain_cycles");
        expect(b.debug(0x5b), 0, "异常重启清零 axi_resp_wait");
    });
    test("共享读异常时排空另一 warp 的 AXI 读", [&] {
        b.write(BLOCK, 8);
        mem.rd_delay = 120;
        mem.fail_r = true;
        // W0 等 LDG。W1 跳到 PC 5，等 AR 握手后才执行未对齐的 LDS r2,[r0+1]。
        b.run({0x00001079, 0x00001871, LOAD, BAR, EXIT, NOP, NOP, NOP, 0x001000a0, BAR, EXIT},
              UNALIGNED);
        expect(b.debug(0x2a), 1, "共享读异常 warp");
        expect(b.debug(0x2b), 9, "共享读异常 PC");
        expect(mem.reads, 1, "排空期间不能发新请求");
        check(b.debug(0x59) > 0 && !mem.busy(), "AXI 读没有完成异常排空");
        mem.fail_r = false;
        mem.words[16] = 88;
        b.write(BLOCK, 4);
        b.run({LOAD64, EXIT});
        expect(b.debug(1), 88, "重启后全局读");
        expect(b.debug(0x29), 0, "重启后清除异常");
    });
    test("整条 STS 先检查所有 lane", [&] {
        b.d.smem_ld_addr = 0;
        b.d.smem_ld_wdata = 0x5a17;
        b.d.smem_ld_we = 1;
        b.tick();
        b.d.smem_ld_we = 0;
        // r3 = (lane << 15) + (lane & 2)。lane 0 合法，lane 1 越界，lane 2 未对齐。
        // 先遇到的越界优先，lane 0 的合法写也不能生效。
        b.run({0x00000879, 0x00f00893, 0x002008d1, 0x000310c0, 0x00001861, EXIT}, SMEM_OOB);
        expect(b.debug(0x2b), 5, "STS 异常 PC");
        expect(b.debug(0x38), 0, "STS 不应生效");
        b.d.smem_rd_addr = 0;
        b.d.smem_rd_en = 1;
        b.tick();
        expect(b.d.smem_rd_data, 0x5a17, "合法 lane 也不应写入");
        b.d.smem_rd_en = 0;
    });
    test("四个 warp 报错后只启动一个 warp", [&] {
        b.write(BLOCK, 16);
        b.run({BAD, EXIT}, BAD_INSN);
        b.write(BLOCK, 4);
        b.run({EXIT, BAD});
        expect(b.debug(0x29), 0, "trap valid");
        expect(b.debug(0x32), 1, "retired");
    });
    test("W3 的分支重发、屏障等待和异常重启", [&] {
        // W0..2 跳到 PC 6 等屏障。W3 等 LDG 数据，重发 PC 4 的分支。
        const std::vector<Word> code = {
            0x00001079, 0xffd00850, 0x00001871,  // SREAD r1,S_WID / ADDI r1,r1,-3 / BRNZ r1,+3
            0x000000a2, 0x000008b1, BAD,        // LDG r2,[r0] / BRNZ r2,+1 / 非法指令
            BAR, EXIT
        };
        b.write(BLOCK, 16);
        mem.rd_delay = 60;
        mem.words[0] = 0;
        b.run(code, BAD_INSN);
        expect(b.debug(0x29), 1, "trap valid");
        expect(b.debug(0x2a), 3, "trap warp");
        expect(b.debug(0x2b), 6, "非法指令的下一 PC");
        expect(b.debug(0x5c), 1, "分支等待 r2");
        expect(b.debug(0x34), 0, "未到齐不能放行");

        mem.words[0] = 1;
        b.run(code);
        expect(b.debug(0x29), 0, "重启清除 trap");
        expect(b.debug(0x34), 1, "四个 warp 只放行一次");
        expect(b.debug(0x5c), 1, "重启后分支仍需重发");
        expect(b.debug(0x32), 22, "三个 warp 各退休 5 条，W3 退休 7 条");
        expect(b.debug(0x31), 23, "仅多发一次分支");
    });
    test("仅 EXIT", [&] {
        b.run({EXIT});
        expect(b.debug(0x2c), 0, "结束时的 flush 状态");
    });
    test("性能计数 / 多 block 累加、冻结和重启清零", [&] {
        // 单 warp：NOP、BAR、EXIT 在第 0、4、10 拍发射。9 拍放行，15 拍检测结束。
        const Word flush = cached ? 258 : 2;
        b.write(GRID, 2);
        b.run({NOP, BAR, EXIT});
        expect(b.debug(0x30), 2 * (16 + flush), "两轮核内周期");
        expect(b.debug(0x31), 6, "issued");
        expect(b.debug(0x32), 6, "retired");
        expect(b.debug(0x33), 0, "replay");
        expect(b.debug(0x34), 2, "barriers");
        expect(b.debug(0x35), 4, "stall_no_warp");
        expect(b.debug(0x53), 24, "active_lanes");
        expect(b.debug(0x55), 22, "stall_pipe");
        expect(b.debug(0x56), 0, "stall_mem");
        expect(b.debug(0x57), 0, "stall_mixed");
        expect(b.debug(0x58), 2 * flush, "flush_cycles");
        expect(b.debug(0x30), 2 * (16 + flush), "done 后冻结");
        b.write(GRID, 1);
        b.run({EXIT});
        expect(b.debug(0x30), 6 + flush, "新 launch 的核内周期");
        expect(b.debug(0x53), 4, "新 launch 的 active_lanes");
        expect(b.debug(0x58), flush, "新 launch 的 flush_cycles");
        expect(b.debug(0x70), 0, "扫描地址高位不能别名到周期数");
    });
    for (bool aw_first : {false, true}) {
        test(aw_first ? "性能计数 / AW 先到" : "性能计数 / W 先到", [&] {
            mem.ar_stall = 7;
            mem.aw_stall = aw_first ? 4 : 11;
            mem.w_stall = aw_first ? 11 : 4;
            mem.rd_delay = 3;
            mem.wr_delay = 5;
            constexpr Word LOAD64_R2 = 0x040000a2;
            // 第二次读等请求槽，STORE 同时等 r1 和请求槽，优先归为数据依赖。
            b.run({LOAD64_R2, LOAD, STORE, EXIT});
            const Word reads = mode == "base" ? 8 : 2, writes = mode == "base" ? 4 : 1;
            expect(mem.reads, reads, "外部读");
            expect(mem.writes, writes, "外部写");
            expect(b.debug(0x3a), reads, "axi_rd_txn");
            expect(b.debug(0x3b), writes, "axi_wr_txn");
            // 首笔 AR 等 7 拍。AW 和 W 同时受阻的 4 拍不能加两次。
            const Word stall = 7 + 11, response = 3 * reads + 5 * writes;
            expect(b.debug(0x5a), stall, "axi_stall");
            expect(b.debug(0x5b), response, "axi_resp_wait");
            // 单 warp 没有重叠。AR/R 各一拍，AW+W/B/内部完成各一拍。
            expect(b.debug(0x3e), reads * 2 + writes * 3 + stall + response, "axi_busy");
            expect(b.debug(0x3c), (cached ? 8 : 1) * reads, "读 8 B 单位");
            expect(b.debug(0x3d), (cached ? 8 : 1) * writes, "写 8 B 单位");
            expect(b.debug(0x60), (3 + 1) * reads, "从 AR 到 R 的在途积分");
            expect(b.debug(0x5c), 1, "replay_dep");
            expect(b.debug(0x5d), 1, "replay_slot");
            expect(b.debug(0x5e), 1, "replay_fence");
            expect(b.debug(0x31), 7, "4 条退休指令 + 3 次重发");
            expect(b.debug(0x53), 16, "重发不计活跃 lane");
            expect(b.debug(0x58), cached ? 258 + 1 + 3 + 11 + 5 : 2, "单脏行结束写回");
        });
    }
    test("短镜像不能执行旧镜像的尾部", [&] {
        b.run({NOP, EXIT});
        b.run({NOP}, PC_OOB);
        expect(b.debug(0x2b), 1, "短镜像末尾");
    });
    test("IMEM 容量、空洞和地址片选", [&] {
        b.write(IMEM_ADDR, 1);
        b.write(IMEM_WE, 1, 15, 2);  // 字 0 还未装载
        b.deadline = b.ticks + 60000;
        std::vector<Word> program(4096, BAD);
        program[0] = (4094u << 6) | 0x32;  // JMP 到最后一个有效字
        program.back() = EXIT;
        b.load(program);
        b.write(IMEM_ADDR, 0, 0);
        b.write(IMEM_ADDR, 0x1000, 2);
        b.write(IMEM_DATA, BAD);
        b.write(IMEM_WE, 1, 15, 2);
        b.write(IMEM_ADDR, 4096);
        b.write(IMEM_WE, 1, 15, 2);  // 不能回绕改写字 0
        b.write(CTRL, 1);
        b.finish(OK);
        expect(b.debug(0x32), 2, "JMP 和 EXIT");
    });
    test("两个 block，首末行都写回", [&] {
        b.write(GRID, 2);
        mem.wr_delay = 60;
        b.run({SET42, BASE16K, STORE, STORE_LAST, EXIT});
        expect(mem.words[0], 42, "首行");
        expect(mem.words[(16384 - 64) / 4], 42, "末行");
        expect(mem.writes, mode == "base" ? 16 : 4, "每个 block 的写次数");
    });
    test("读响应错误", [&] {
        mem.fail_r = true;
        mem.words[0] = 99;
        b.run({LOAD, EXIT}, GMEM_OOB);
        expect(b.debug(1), 0, "错误数据写入了 r1");
        expect(b.debug(0x2b), 1, "trap PC");
        expect(mem.reads, 1, "读请求数");
        mem.fail_r = false;
        b.run({LOAD, EXIT});
        expect(b.debug(1), 99, "重启后的 r1");
    });
    for (bool last : {false, true}) {
        test(last ? "末行写错" : "首行写错", [&] {
            mem.wr_delay = 50;
            mem.fail_b = true;
            b.run({SET42, BASE16K, last ? STORE_LAST : STORE, EXIT}, GMEM_OOB);
            expect(mem.writes, 1, "写请求数");
            expect(b.debug(0x29), cached ? 0 : 1, "写错的 trap valid");
            mem.fail_b = false;
            b.run({LOAD, EXIT});
            expect(b.debug(1), 0, "不应重试旧的脏数据");
            expect(mem.writes, 1, "重启后写请求数");
        });
    }
    if (cached) {
        test("脏行替换写错", [&] {
            mem.fail_b = true;
            b.run({SET42, STORE, BASE16K, EVICT, EXIT}, GMEM_OOB);
            expect(mem.reads, 1, "失败后不应发起填充");
            expect(mem.writes, 1, "替换写回次数");
            mem.fail_b = false;
            b.run({EXIT});
        });
    }
    for (bool aw_first : {false, true}) {
        test(aw_first ? "只握手 AW 时异常" : "只握手 W 时异常", [&] {
            (aw_first ? mem.w_stall : mem.aw_stall) = 120;
            mem.wr_delay = 25;
            // 有 L1 时先写脏，再用同索引的 load 触发替换。无 L1 时直接写。
            std::vector<Word> code{SET42, STORE};
            if (cached) code.insert(code.end(), {BASE16K, EVICT});
            code.insert(code.end(), 5, NOP);
            code.push_back(BAD);
            b.start(code);
            while (!b.debug(0x29)) {}
            check(mem.have_aw == aw_first && mem.have_w != aw_first, "未命中预期的半笔写");
            b.finish(BAD_INSN);
            check(!mem.busy(), "AXI 写尚未排空");
            expect(mem.writes, 1, "异常写请求数");
            expect(mem.words[0], 42, "写回内容");
            b.run({LOAD, EXIT});
            expect(b.debug(1), 42, "重启读回");
        });
    }
    if (cached) {
        auto check_bus = [&] {
            expect(b.debug(0x60), mem.sum, "总线读在途积分");
            expect(b.debug(0x61), mem.peak, "总线读峰值");
            expect(b.debug(0x62), mem.active, "至少一笔读在途的周期");
            expect(b.debug(0x64), depth, "MSHR 峰值");
            check(b.debug(0x65) > 0, "缺失队列没有填满");
        };
        auto restart = [&] {
            check(!mem.busy(), "旧 launch 仍占用总线");
            mem.fail_r = mem.fail_b = false;
            mem.ar_stall = 0;
            mem.rd_delay = 2;
            mem.words[16] = 88;
            b.write(BLOCK, 4);
            b.run({LOAD64, EXIT});
            expect(b.reg(0, 0, 1), 88, "异常重启后的 r1");
            expect(b.debug(0x29), 0, "清除 trap");
            expect(b.debug(0x60), 3, "读积分没有清零");
            expect(b.debug(0x61), 1, "读峰值没有清零");
            expect(b.debug(0x64), 1, "缺失峰值没有清零");
        };
        test("同拍接受下一笔 AR 和上一笔 R", [&] {
            b.write(BLOCK, 16);
            mem.rd_delay = 2;  // 首笔 R 在 AR 后第三拍到，恰逢下一条独立行
            for (Word w = 0; w < 4; w++) mem.words[16*w] = 190 + w;
            b.run({WID, LINE, LD3, EXIT});
            expect(mem.ar_with_r, depth == 1 ? 0 : 3, "同拍 AR/R 对数");
            expect(mem.reads, 4, "读次数");
            expect(mem.peak, 1, "同拍出入不会增加总线在途数");
            expect(b.debug(0x60), 12, "在途积分");
            expect(b.debug(0x61), 1, "AXI 峰值");
            expect(b.debug(0x64), depth == 1 ? 1 : 2, "内部地址提前占据一项");
            for (Word w = 0; w < 4; w++)
                expect(b.reg(w, 0, 3), 190 + w, "重叠握手的返回顺序");
        });
        test("四条独立行 / 连续 R 背压和 RAW", [&] {
            b.write(BLOCK, 16);
            mem.rd_delay = 80;
            mem.burst_return = true;
            for (Word w = 0; w < 4; w++) mem.words[16*w] = 100 + w;
            b.run({WID, LINE, LD3, ri(0x10, 4, 3, 1), BAR, EXIT});
            expect(mem.reads, 4, "独立读次数");
            expect(mem.peak, depth, "实际未收 R 的请求数");
            if (depth > 1) check(mem.held != 0, "连续 R 没有形成反压");
            check_bus();
            expect(b.debug(0x5a), mem.held, "R 背压拍数");
            expect(b.debug(0x66) != 0, depth < 4, "队列满是否真的挡住下一次缺失");
            for (Word w = 0; w < 4; w++)
                for (Word l = 0; l < 4; l++)
                    expect(b.reg(w, l, 4), 101 + w, "读依赖或响应标签错误");
        });
        test("四条独立写分配 / 部分行与结束写回", [&] {
            b.write(BLOCK, 16);
            mem.rd_delay = 60;
            mem.wr_delay = 19;
            mem.aw_stall = 9;
            std::fill_n(mem.words.begin(), 64, 0x5555);
            b.run({WID, LINE, ri(0x10, 3, 1, 42), ri(0x23, 3, 2), EXIT});
            expect(mem.peak, depth, "写分配的读峰值");
            check_bus();
            expect(mem.reads, 4, "四笔写分配");
            expect(mem.writes, 4, "四笔脏行写回");
            for (Word i = 0; i < 64; i++)
                expect(mem.words[i], i % 16 == 0 ? 42 + i/16 : 0x5555, "未写字被破坏");
        });
        test("命中越过较老的缺失", [&] {
            // 预热地址 128。BAR 后 W0 读 64 缺失，W1 读 128 能先写回。
            b.write(BLOCK, 8);
            mem.rd_delay = 200;
            mem.words[16] = 21;
            mem.words[32] = 45;
            b.start({ri(0x22, 5, 0, 128), BAR, WID, LINE, ri(0x22, 3, 2, 64), BAR, EXIT});
            while (mem.reads < 2) b.tick();
            for (unsigned i = 0; i < 30; ++i) b.tick();
            expect(b.reg(1, 0, 3), 45, "命中未提前返回");
            expect(b.reg(0, 0, 3), 0, "缺失过早写回");
            check(mem.busy(), "本应仍在等 W0");
            b.finish(OK);
            expect(b.reg(0, 0, 3), 21, "缺失数据");
            expect(mem.reads, 2, "多余的填充");
            expect(b.debug(0x34), 2, "屏障次数");
        });
        for (bool alias : {false, true}) {
            test(alias ? "同一索引四个不同脏行" : "四个 warp 修改同一行的不同字", [&] {
                b.write(BLOCK, 16);
                mem.rd_delay = 43;
                mem.wr_delay = 27;
                unsigned shift = alias ? 14 : 2;
                b.run({WID, ri(0x13, 2, 1, shift), ri(0x10, 3, 1, 42), ri(0x23, 3, 2),
                       BAR, ri(0x22, 4, 2), EXIT});
                for (Word w = 0; w < 4; w++) {
                    expect(mem.words[(w << shift)/4], 42 + w, "同索引写回");
                    expect(b.reg(w, 0, 4), 42 + w, "同索引读回");
                }
                expect(mem.peak, 1, "重复填充同索引");
                check(b.debug(0x67) > 0, "没有看到索引冲突");
                if (!alias) expect(mem.reads, 1, "同一行只应有一次写分配");
                expect(mem.writes, alias ? 4 : 1, "脏行写回次数");
            });
        }
        for (unsigned nth : {1u, 2u, 3u, 4u}) {
            test("不同位置的错误 R / " + std::to_string(nth), [&] {
                b.write(BLOCK, 16);
                mem.rd_delay = 50;
                if (nth == 3) mem.no_last_at = nth;
                else mem.fail_at = nth;
                for (Word w = 0; w < 4; ++w) mem.words[w*16] = 200 + w;
                b.run({WID, LINE, LD3, EXIT}, GMEM_OOB);
                expect(mem.peak, depth, "错误注入前在途读数");
                check_bus();
                expect(b.debug(0x2a), nth - 1, "错误 R 的 warp");
                expect(b.debug(0x2b), 3, "错误 R 的 PC");
                for (Word w = 0; w < 4; ++w)
                    expect(b.reg(w, 0, 3), w < nth - 1 ? 200 + w : 0, "错误或排空响应污染 GPR");
                restart();
            });
        }
        test("首个 R 报错时下一笔地址被反压", [&] {
            b.write(BLOCK, 16);
            mem.fail_at = 1;
            mem.rd_delay = 20;
            b.start({WID, LINE, LD3, EXIT});
            while (!mem.reads) b.tick();
            mem.ar_stall = 60;
            b.finish(GMEM_OOB);
            expect(mem.reads, depth == 1 ? 1 : 2, "只排空已经拉高 VALID 的请求");
            expect(b.debug(0x5a), depth == 1 ? 0 : 60, "AR 必须保持到握手");
            expect(b.debug(0x2a), 0, "首错所属 warp");
            expect(b.debug(0x2b), 3, "首错 PC");
            restart();
        });
        test("多笔读后脏行替换写错", [&] {
            // 先写脏索引 3。W0..2 的缺失必须先完成，W3 换出该索引，B 报错。
            b.write(BLOCK, 16);
            mem.rd_delay = 60;
            mem.w_stall = 11;
            mem.wr_delay = 37;
            mem.fail_b = true;
            for (Word w = 0; w < 4; ++w) mem.words[16*w] = 100 + w;
            b.run({SET42, BASE16K, ri(0x23, 1, 3, 192), BAR, WID, LINE, LD3, EXIT}, GMEM_OOB);
            expect(mem.peak, std::min(depth, 3u), "替换前的在途读峰值");
            expect(mem.reads, 4, "写分配和三笔读，B 失败后不能再填充");
            expect(mem.writes, 1, "写错后不得再次写回");
            expect(b.debug(0x2a), 3, "替换请求所属 warp");
            expect(b.debug(0x2b), 7, "替换请求 PC");
            for (Word w = 0; w < 4; ++w)
                expect(b.reg(w, 0, 3), w < 3 ? 100 + w : 4u << 12, "脏行替换前的写回");
            restart();
        });
        test("满队列中一笔 AR 被挡住时出现 trap", [&] {
            b.write(BLOCK, 16);
            mem.fail_r = true;
            mem.rd_delay = 180;
            b.start({WID, LINE, LD3, NOP, NOP, NOP, NOP, NOP, NOP, BAD});
            while (mem.reads < depth - 1) b.tick();
            mem.ar_stall = 90;
            while (!b.debug(0x29)) {}
            check(b.d.m_axi_arvalid && !b.d.m_axi_arready, "trap 时没有暂停的 AR");
            b.finish(BAD_INSN);
            expect(b.debug(0x2b), 10, "排空错误覆盖首错");
            expect(mem.reads, depth, "异常后新发或漏接 AR");
            expect(b.debug(0x5a), 90, "AR 背压周期");
            check(b.debug(0x59) > 180, "没有等完最后一笔 R");
            check_bus();
            restart();
        });
    }
    test("读响应背压", [&] {
        b.start({EXIT});
        expect(b.read(CTRL, 400), 0, "控制状态快照");
        b.finish(OK);
    });
    test("AXI-Lite 字节使能", [&] {
        for (Word reg : {GRID, BLOCK, PTR_A}) {
            b.write(reg, 0x1234);
            b.write(reg, 0x5678, 0);
            expect(b.read(reg), 0x1234, "WSTRB=0");
            b.write(reg, 0xabcd, 2);
            expect(b.read(reg), 0xab34, "WSTRB=2");
        }
        b.write(GRID, 1);
        b.write(BLOCK, 4);
        b.load({EXIT});
        b.write(IMEM_DATA, BAD);
        b.write(IMEM_WE, 1, 0);
        b.write(CTRL, 1, 0);
        expect(b.read(CTRL), 12, "零使能不能启动");
        b.write(CTRL, 1, 1);
        b.finish(OK);
    });
    test("非法 grid 清除旧 trap", [&] {
        b.run({BAD}, BAD_INSN);
        b.write(GRID, 0);
        b.run({EXIT}, BAD_LAUNCH);
        expect(b.debug(0x29), 0, "BAD_LAUNCH 的 trap valid");
    });
    if (b.trace.isOpen()) b.trace.close();
    b.d.final();
    std::cout << "protocol " << mode << ": " << passed << " PASS, " << failed << " FAIL\n";
    return failed ? 1 : 0;
}
