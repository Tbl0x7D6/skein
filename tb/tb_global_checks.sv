// 独立于 RTL 的 MSHR 指针和命中结果。由合并器握手序列重放直接映射缓存，
// 用总线握手重算在途读。base/coal 也检查反压、响应标签和结束排空。
`include "SK_config.vh"

module tb_global_checks #(
    parameter int WARPS = 4,
    parameter int WARP_W = 2,
    parameter int META_W = 22,
    parameter int MISS_W = 3
) (
    input logic clk, aresetn, start_pulse, lsu_flush, perf_clear_i, done_o,
    input logic c2l_valid, c2l_ready, c2l_we, c2l_done, c2l_fault,
    input logic [31:3] c2l_addr,
    input logic [META_W-1:0] c2l_req_meta, c2l_rsp_meta,
    input logic [2:0] c2l_beat, c2l_len,
    input logic c2l_rready, c2l_rvalid,
    input logic [63:0] c2l_rdata,
    input logic l1_flush_done, l1_flush_fault, l1_busy, axi_busy,
    input logic ev_l1_rd_hit, ev_l1_rd_miss, ev_l1_wr_hit, ev_l1_wr_miss,
    input logic m_axi_arvalid_o, m_axi_arready_i, m_axi_rvalid_i, m_axi_rready_o,
    input logic m_axi_awvalid_o, m_axi_awready_i,
    input logic m_axi_bvalid_i, m_axi_bready_o, l1_flush_busy,
    input logic [63:0] gmem_base_i, m_axi_awaddr_o, m_axi_araddr_o,
    input logic [31:0] bid,
    input logic [MISS_W-1:0] axi_rd_pending, mshr_used,
    input logic l2a_valid, l2a_ready, l2a_we,
    input logic [31:0] rd_sum, rd_peak, rd_active, miss_sum, miss_peak, miss_full
);
    localparam int LIMIT = (`SK_L1 != 0) ? `SK_L1_MSHRS : 1;
    wire ar = m_axi_arvalid_o && m_axi_arready_i;
    wire r  = m_axi_rvalid_i && m_axi_rready_o;
    wire aw = m_axi_awvalid_o && m_axi_awready_i;
    wire accept = c2l_valid && c2l_ready;
    // --dump-lines 只记实际握手，覆盖正常运行和最后的脏行扫描。
    // req 是合并器给 L1 的请求，AR/AW 是外部 AXI 地址减去 BO 基址。
    integer fd = 0;
    string path;
    longint unsigned cycle;
    initial begin
        if ($value$plusargs("line_trace=%s", path)) begin
            fd = $fopen(path, "w");
            if (fd == 0) $fatal(1, "cannot open %s", path);
            $fdisplay(fd, "cycle,bid,event,addr,flush");
        end
    end
    final if (fd != 0) $fclose(fd);
    always_ff @(posedge clk) begin
        if (!aresetn || perf_clear_i) cycle <= 0;
        else if (fd != 0) cycle <= cycle + 1;
    end
    always @(posedge clk) begin
        if (fd != 0 && aresetn) begin
            if (accept) $fdisplay(fd, "%0d,%0d,%s,%0d,0", cycle, bid,
                                  c2l_we ? "ST" : "LD", {c2l_addr, 3'b0});
            if (ar) $fdisplay(fd, "%0d,%0d,AR,%0d,0", cycle, bid, m_axi_araddr_o-gmem_base_i);
            if (r)  $fdisplay(fd, "%0d,%0d,R,0,0", cycle, bid);
            if (aw) $fdisplay(fd, "%0d,%0d,AW,%0d,%0d", cycle, bid, m_axi_awaddr_o-gmem_base_i, l1_flush_busy);
            if (m_axi_bvalid_i && m_axi_bready_o)
                $fdisplay(fd, "%0d,%0d,B,0,%0d", cycle, bid, l1_flush_busy);
        end
    end
    wire [WARP_W-1:0] src = c2l_req_meta[META_W-1 -: WARP_W];
    wire [WARP_W-1:0] dst = c2l_rsp_meta[META_W-1 -: WARP_W];
    logic [WARPS-1:0] pending;
    logic [META_W-1:0] meta [WARPS];
    logic [7:0] index [WARPS];

    assert property (@(posedge clk) disable iff (!aresetn || lsu_flush)
        c2l_rvalid && !c2l_rready |=> c2l_rvalid && $stable({c2l_rsp_meta, c2l_beat, c2l_rdata}));

    // 在请求被接收时就更新参照缓存。同索引访问必须串行，故不依赖填充的实际延迟。
    logic [255:0] valid, dirty;
    logic [17:0] tag [256];
    wire [7:0] idx = c2l_addr[13:6];
    wire hit = valid[idx] && (tag[idx] == c2l_addr[31:14]);
    logic [3:0] events;
    int unsigned reads, writes, expect_reads, expect_writes;
    always_ff @(posedge clk) begin
        if (!aresetn || lsu_flush) begin
            pending <= '0;
            valid <= '0;
            dirty <= '0;
            reads <= 0;
            writes <= 0;
            expect_reads <= 0;
            expect_writes <= 0;
            events <= '0;
        end else begin
            if (ar) reads <= reads + 1;
            if (aw) writes <= writes + 1;
            assert (events == {ev_l1_rd_hit, ev_l1_rd_miss, ev_l1_wr_hit, ev_l1_wr_miss});
            events <= '0;
            if (accept) begin
                assert (int'(c2l_addr[5:3]) + int'(c2l_len) < 8);
                assert (!pending[src]) else $fatal(1, "W%0d has two groups in flight", src);
                pending[src] <= 1'b1;
                meta[src] <= c2l_req_meta;
                index[src] <= idx;
                if (`SK_L1 != 0) begin
                    for (int w = 0; w < WARPS; w++) begin
                        // 装入缓存后可开始下一次查表，旧读仍可在分拍回写。
                        assert (!pending[w] || index[w] != idx ||
                                (dst == WARP_W'(w) && (c2l_rvalid || c2l_done)))
                            else $fatal(1, "W%0d reused set %0d before W%0d", src, idx, w);
                    end
                    events <= {hit && !c2l_we, !hit && !c2l_we, hit && c2l_we, !hit && c2l_we};
                    valid[idx] <= 1'b1;
                    tag[idx] <= c2l_addr[31:14];
                    dirty[idx] <= c2l_we || (hit && dirty[idx]);
                    if (!hit) expect_reads <= expect_reads + 1;
                    // 每次从干净变成脏行，最终都应且只应看到一笔写。
                    if (c2l_we && !(hit && dirty[idx])) expect_writes <= expect_writes + 1;
                end
            end
            if (c2l_rvalid || c2l_done) assert (pending[dst] && meta[dst] == c2l_rsp_meta);
            if (c2l_done) pending[dst] <= 1'b0;
            if (l1_flush_done && !l1_flush_fault && `SK_L1 != 0) begin
                assert (reads == expect_reads && writes == expect_writes)
                    else $fatal(1, "AXI R/W %0d/%0d expected %0d/%0d",
                                reads, writes, expect_reads, expect_writes);
            end
        end
    end

    // 重新从握手计算，不依赖 AXI master 的 busy 或 L1 的队列满信号。
    int unsigned live, slots, ar_sum, ar_peak, active, slot_sum, slot_peak, full;
    always_ff @(posedge clk) begin
        if (!aresetn || perf_clear_i) begin
            live <= 0;
            slots <= 0;
            ar_sum <= 0;
            ar_peak <= 0;
            active <= 0;
            slot_sum <= 0;
            slot_peak <= 0;
            full <= 0;
        end else begin
            assert (live == int'(axi_rd_pending) && live <= LIMIT && (!r || live != 0));
            assert (slots == int'(mshr_used) && slots <= LIMIT);
            live <= live + int'(ar) - int'(r);
            if (lsu_flush || c2l_fault || `SK_L1 == 0) slots <= 0;
            else slots <= slots + int'(l2a_valid && l2a_ready && !l2a_we) - int'(r);
            ar_sum <= ar_sum + live;
            if (live > ar_peak) ar_peak <= live;
            if (live != 0) active <= active + 1;
            slot_sum <= slot_sum + slots;
            if (slots > slot_peak) slot_peak <= slots;
            if (slots == LIMIT) full <= full + 1;
            if (done_o || start_pulse) begin
                assert (live == 0 && slots == 0 && pending == '0 && !l1_busy && !axi_busy);
                assert (rd_sum == ar_sum && rd_peak == ar_peak && rd_active == active);
                assert (miss_sum == slot_sum && miss_peak == slot_peak && miss_full == full);
            end
        end
    end
endmodule

bind SK_core tb_global_checks #(
    .WARPS(NUM_WARPS), .WARP_W(WARP_W), .META_W(META_W), .MISS_W(MISS_W)
) u_global_checks (
    .bid(sreg_i[SK_pkg::SK_SREG_BID]),
    .rd_sum(u_perf.cnt_q['h60]), .rd_peak(u_perf.cnt_q['h61]), .rd_active(u_perf.cnt_q['h62]),
    .miss_sum(u_perf.cnt_q['h63]), .miss_peak(u_perf.cnt_q['h64]), .miss_full(u_perf.cnt_q['h65]),
    .*
);
