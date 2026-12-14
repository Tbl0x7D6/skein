// 用真实 SK_top 端口跨 launch 测试。常规 case 每次重建模型，无法覆盖未排空的响应。
// 这里只模拟单笔、64 B 的 AXI 行事务，AW / W 可按任意顺序到达，错误数据故意非零。
#include <algorithm>
#include <array>
#include <cstdint>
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
constexpr Word DBG_ADDR = 0x4c, DBG_DATA = 0x54;
constexpr Word OK = 0, BAD_INSN = 1, UNALIGNED = 2, SMEM_OOB = 3, GMEM_OOB = 4;
constexpr Word PC_OOB = 6, BAD_LAUNCH = 7;
constexpr Word EXIT = 0x0400003a, BAR = 0x0200003a, NOP = 0x3a, BAD = 0x3b;
constexpr Word LOAD = 0x62, LOAD64 = 0x04000062;  // LDG r1,[r0] / [r0+64]
constexpr Word STORE = 0x63, SET42 = 0x02a00050;  // STG [r0],r1 / ADDI r1,r0,42
constexpr Word BASE16K = 0x004000d6;             // LUM r3,4
constexpr Word EVICT = 0x1862, STORE_LAST = 0xfc001863;  // LDG [r3] / STG [r3-64]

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
    unsigned reads = 0, writes = 0, read_wait = 0, write_wait = 0;
    unsigned rd_delay = 2, wr_delay = 2, ar_stall = 0, aw_stall = 0, w_stall = 0;
    bool pending_r = false, have_aw = false, have_w = false;
    bool fail_r = false, fail_b = false;
    size_t rd = 0, wr = 0;

    bool busy() const { return pending_r || have_aw || have_w; }

    void drive(VSK_top& d) const {
        d.m_axi_arready = !pending_r && !ar_stall;
        d.m_axi_awready = !have_aw && !aw_stall;
        d.m_axi_wready = !have_w && !w_stall;
        d.m_axi_rvalid = pending_r && !read_wait;
        d.m_axi_rlast = 1;
        d.m_axi_rresp = fail_r ? 2 : 0;
        for (unsigned i = 0; i < 16; i++) d.m_axi_rdata[i] = words[rd + i];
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
        if (read_wait) --read_wait;
        if (write_wait) --write_wait;
        if (d.m_axi_arvalid && ar_stall) --ar_stall;
        if (d.m_axi_awvalid && aw_stall) --aw_stall;
        if (d.m_axi_wvalid && w_stall) --w_stall;
        if (d.m_axi_arvalid && d.m_axi_arready) {
            rd = line(d.m_axi_araddr, d.m_axi_arsize, d.m_axi_arlen);
            pending_r = true;
            read_wait = rd_delay;
            ++reads;
        }
        if (d.m_axi_rvalid && d.m_axi_rready) pending_r = false;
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
    bool cached = mode == "full";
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
            // 每笔另有地址、响应和内部完成各一拍，加上 64 位拆包或组包。
            const Word beats = (cached ? 8 : 1) * (reads + writes);
            expect(b.debug(0x3e), (reads + writes) * 3 + beats + stall + response, "axi_busy");
            expect(b.debug(0x5c), 1, "replay_dep");
            expect(b.debug(0x5d), 1, "replay_slot");
            expect(b.debug(0x5e), 1, "replay_fence");
            expect(b.debug(0x31), 7, "4 条退休指令 + 3 次重发");
            expect(b.debug(0x53), 16, "重发不计活跃 lane");
            expect(b.debug(0x58), cached ? 258 + 2 + 8 + 3 + 11 + 5 : 2, "单脏行结束写回");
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
