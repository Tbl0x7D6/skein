//! 单发射核的计数器，调试地址见 docs/design.md §13。
//! 每次 launch 清一次。周期按调度器看到的状态互斥分类，访存和译码事件可与它们重叠。
//! 例如 S3 重发的那一拍，S1 仍可能给另一条 warp 发射新指令。

module SK_perf #(
    parameter int LANES = 4
) (
    input  logic        clk,
    input  logic        aresetn,
    input  logic        clear_i,
    input  logic        run_i,
    input  logic        flush_i,
    input  logic        drain_i,
    input  logic        issued_i,
    input  logic        retired_i,
    input  logic        replay_i,
    input  logic        hazard_i,
    input  logic        mem_i,
    input  logic        barrier_i,
    // 只看 RUN 状态的 warp。发不出时，它们或在等访存，或还在流水线里。
    input  logic        any_wait_i,
    input  logic        any_busy_i,
    input  logic        lsu_busy_i,
    input  logic        lds_txn_i,
    input  logic        sts_txn_i,
    input  logic        lds_replay_i,
    input  logic        sts_replay_i,
    input  logic        axi_rd_txn_i,
    input  logic        axi_wr_txn_i,
    input  logic        axi_rd_beat_i,
    input  logic        axi_wr_beat_i,
    input  logic        axi_busy_i,
    input  logic        axi_stall_i,
    input  logic        axi_resp_wait_i,
    input  logic        l1_rd_hit_i,
    input  logic        l1_rd_miss_i,
    input  logic        l1_wr_hit_i,
    input  logic        l1_wr_miss_i,
    input  logic        l1_wb_i,
    input  logic [3:0]  class_i,
    input  logic [$clog2(LANES+1)-1:0] lanes_i,
    input  logic        fma_i,
    input  logic [7:0]  addr_i,
    output logic [31:0] data_o
);

    // 直接用完整的扫描地址作下标，0x44..0x52 保持原来的 15 个指令分类。
    localparam int FIRST = 'h30, CLASS_BASE = 'h44, LAST = 'h5f;
    localparam int ACTIVE_LANES = 'h53, FMA_LANES = 'h5f;
    logic [31:0] cnt_q [FIRST:LAST];
    logic [LAST:FIRST] inc;
    wire no_issue = run_i && !issued_i;

    always_comb begin
        inc = '0;
        inc['h30] = run_i || flush_i || drain_i;
        inc['h31] = issued_i;
        inc['h32] = retired_i;
        inc['h33] = replay_i;
        inc['h34] = barrier_i;
        inc['h35] = no_issue && !any_busy_i && !any_wait_i;  // 没有 RUN
        inc['h36] = lsu_busy_i;
        inc['h37] = lds_txn_i;
        inc['h38] = sts_txn_i;
        inc['h39] = lds_replay_i;
        inc['h3a] = axi_rd_txn_i;
        inc['h3b] = axi_wr_txn_i;
        inc['h3c] = axi_rd_beat_i;
        inc['h3d] = axi_wr_beat_i;
        inc['h3e] = axi_busy_i;  // 保留旧地址的硬件语义，主机改名为 axi_busy
        inc['h3f] = l1_rd_hit_i;
        inc['h40] = l1_rd_miss_i;
        inc['h41] = l1_wr_hit_i;
        inc['h42] = l1_wr_miss_i;
        inc['h43] = l1_wb_i;
        for (int i = 0; i < 15; i++) begin
            inc[CLASS_BASE+i] = retired_i && class_i == 4'(i);
        end
        inc[ACTIVE_LANES] = retired_i;
        inc['h54] = sts_replay_i;
        inc['h55] = no_issue &&  any_busy_i && !any_wait_i;  // 仅流水线
        inc['h56] = no_issue && !any_busy_i &&  any_wait_i;  // 仅等待访存
        inc['h57] = no_issue &&  any_busy_i &&  any_wait_i;  // 两类 warp 都有
        inc['h58] = flush_i;
        inc['h59] = drain_i;
        inc['h5a] = axi_stall_i;
        inc['h5b] = axi_resp_wait_i;
        // 同一条访存也可能读未就绪的操作数，优先归入 scoreboard 冒险。
        inc['h5c] = replay_i &&  hazard_i;
        inc['h5d] = replay_i && !hazard_i &&  mem_i;
        inc['h5e] = replay_i && !hazard_i && !mem_i;  // BAR / EXIT
        inc[FMA_LANES] = retired_i && fma_i;
    end

    always_ff @(posedge clk) begin
        for (int i = FIRST; i <= LAST; i++) begin
            if (!aresetn || clear_i) begin
                cnt_q[i] <= '0;
            end else if ((run_i || flush_i || drain_i) && inc[i]) begin
                cnt_q[i] <= cnt_q[i] + ((i == ACTIVE_LANES || i == FMA_LANES)
                                       ? 32'(lanes_i) : 32'd1);
            end
        end
    end

    always_comb begin
        data_o = '0;
        for (int i = FIRST; i <= LAST; i++) begin
            if (addr_i == 8'(i)) data_o = cnt_q[i];
        end
    end

endmodule
