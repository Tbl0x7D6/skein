// 用 EX 接收顺序和寄存器堆实际写口独立跟踪请求。只绑定在 Verilator 测试台。
// --dump-lsu 可输出逐拍记录，warp 号为 -1 表示本拍没有该事件。
module tb_lsu_checks #(
    parameter int NUM_WARPS = 4,
    parameter int NUM_LANES = 4,
    parameter int WARP_W = 2,
    parameter int SMEM_W = 13,
    parameter int GPR_W = 5
) (
    input logic clk, aresetn, start_pulse, run, lsu_flush, lsu_push,
    input logic push_global, push_store,
    input logic [GPR_W-1:0] push_rd,
    input logic [NUM_LANES-1:0] x_mask,
    input logic [WARP_W-1:0] idex_wid_q, exwb_wid_q, sm_wid, sm_wb_wid, gm_wb_wid, gm_req_wid,
    input logic [NUM_WARPS-1:0] warp_lsu_busy, warp_pend, lsu_done, rf_we,
    input logic [NUM_WARPS-1:0][NUM_LANES-1:0] rf_wlane,
    input logic [NUM_WARPS-1:0][GPR_W-1:0] rf_waddr,
    input logic [NUM_WARPS-1:0][NUM_LANES-1:0][31:0] rf_wdata,
    input logic [NUM_LANES-1:0][31:0] smem_rdata, gm_wb_data,
    input logic [NUM_LANES-1:0] sm_wb_mask, gm_wb_mask, smem_req_mask,
    input logic [NUM_LANES-1:0][SMEM_W-1:0] smem_addr,
    input logic smem_valid, smem_we, sm_last, sm_read, sm_wb_stall,
    input logic ev_lds_replay, ev_sts_replay,
    input logic gm_req_start, gm_done, gm_blocked,
    input logic commit_wr, commit_bar, commit_exit, bar_release,
    input logic m_axi_rready_o, m_axi_rvalid_i, m_axi_arvalid_o, m_axi_arready_i,
    input logic c2l_valid, c2l_ready, c2l_we,
    input logic [WARP_W-1:0] group_wid,
    input logic [31:3] c2l_addr,
    input logic [31:0] n_misses, n_reads,
    input logic ev_set_block, ev_mshr_block
);
    typedef logic [NUM_LANES-1:0] mask_t;
    typedef logic [WARP_W-1:0] wid_t;
    logic [NUM_WARPS-1:0] busy, queued, is_global, is_store, served;
    mask_t missing [NUM_WARPS];
    logic [GPR_W-1:0] dest [NUM_WARPS];
    longint unsigned cycle, arrived [NUM_WARPS];

    // FIFO 的参照顺序只用 EX 时间戳，不能被同一地址空间的后来者抢走。
    task automatic check_head(input wid_t wid, input logic space);
        assert (queued[wid] && is_global[wid] == space)
            else $fatal(1, "t=%0d W%0d unexpected memory request", cycle, wid);
        for (int w = 0; w < NUM_WARPS; w++) begin
            if (queued[w] && is_global[w] == space)
                assert (arrived[w] >= arrived[wid])
                    else $fatal(1, "t=%0d W%0d passed W%0d", cycle, wid, w);
        end
    endtask

    task automatic check_wb(input wid_t wid, input logic space, input mask_t mask,
                            input logic [NUM_LANES-1:0][31:0] data);
        assert (busy[wid] && !is_store[wid] && is_global[wid] == space
                && (mask & ~missing[wid]) == '0)
            else $fatal(1, "t=%0d W%0d unexpected lane write %b", cycle, wid, mask);
        assert (!(commit_wr && exwb_wid_q == wid) && rf_we[wid]
                && rf_waddr[wid] == dest[wid] && rf_wlane[wid] == mask && rf_wdata[wid] == data)
            else $fatal(1, "t=%0d W%0d lost writeback to r%0d", cycle, wid, dest[wid]);
    endtask

    // 停顿的同步读不能让下一轮改写数据或映射。
    assert property (@(posedge clk) disable iff (!aresetn || lsu_flush)
        sm_read && sm_wb_stall |=> sm_read && $stable({sm_wb_wid, smem_rdata}));

    always_ff @(posedge clk) begin
        if (!aresetn || start_pulse) cycle <= 0;
        else if (run) cycle <= cycle + 1;

        if (aresetn && lsu_flush)
            assert (!smem_valid && !gm_req_start && !(|sm_wb_mask) && !(|gm_wb_mask) && !(|lsu_done));
        if (!aresetn || lsu_flush) begin
            busy <= '0;
            queued <= '0;
        end else begin
            assert (busy == warp_lsu_busy && !(|(lsu_done & ~busy)));
            if (lsu_push) begin
                assert (!busy[idex_wid_q]) else $fatal(1, "W%0d occupied", idex_wid_q);
                busy[idex_wid_q] <= 1'b1;
                queued[idex_wid_q] <= |x_mask;
                served[idex_wid_q] <= 1'b0;
                arrived[idex_wid_q] <= cycle;
                is_global[idex_wid_q] <= push_global;
                is_store[idex_wid_q] <= push_store;
                dest[idex_wid_q] <= push_rd;
                missing[idex_wid_q] <= push_store ? '0 : x_mask;
            end
            if (gm_req_start) begin
                check_head(gm_req_wid, 1'b1);
                queued[gm_req_wid] <= 1'b0;
            end
            // 分开检查每个请求的首轮和续轮，即使两次计数错误在总数上抵消。
            assert (ev_lds_replay == (smem_valid && !smem_we && served[sm_wid]));
            assert (ev_sts_replay == (smem_valid &&  smem_we && served[sm_wid]));
            if (smem_valid) begin
                mask_t used;
                used = '0;
                // SRAM 依赖每个 bank 的选择信号为独热或全零。
                assert (|smem_req_mask);
                for (int lane = 0; lane < NUM_LANES; lane++) begin
                    int bank;
                    bank = int'(smem_addr[lane]) % NUM_LANES;
                    if (smem_req_mask[lane]) begin
                        assert (!used[bank]) else $fatal(1, "t=%0d bank %0d selected twice", cycle, bank);
                        used[bank] = 1'b1;
                    end
                end
                check_head(sm_wid, 1'b0);
                served[sm_wid] <= 1'b1;
                assert (smem_we == is_store[sm_wid]);
                if (sm_last) queued[sm_wid] <= 1'b0;
            end
            if (sm_read && sm_wb_stall) assert (!smem_valid && !(|sm_wb_mask));
            if (|sm_wb_mask) check_wb(sm_wb_wid, 1'b0, sm_wb_mask, smem_rdata);
            if (|gm_wb_mask) check_wb(gm_wb_wid, 1'b1, gm_wb_mask, gm_wb_data);
            for (int w = 0; w < NUM_WARPS; w++) begin
                mask_t received;
                received = ((sm_wb_wid == WARP_W'(w)) ? sm_wb_mask : '0)
                         | ((gm_wb_wid == WARP_W'(w)) ? gm_wb_mask : '0);
                if (|received) missing[w] <= missing[w] & ~received;
                if (lsu_done[w]) begin
                    assert (missing[w] == received)
                        else $fatal(1, "t=%0d W%0d released with missing lanes %b", cycle, w, missing[w]);
                    busy[w] <= 1'b0;
                end
            end
            if (commit_bar || commit_exit) assert (!busy[exwb_wid_q] && !warp_pend[exwb_wid_q]);
            if (bar_release) assert (!(|busy) && !(|warp_pend));
        end
    end

    integer fd = 0;
    string path;
    initial begin
        if ($value$plusargs("lsu_trace=%s", path)) begin
            fd = $fopen(path, "w");
            if (fd == 0) $fatal(1, "cannot open %s", path);
            $fdisplay(fd, "cycle,push,sm_issue,sm_wb,sm_hold,gm_start,gm_wb,gm_hold,gm_done,commit,bar,release,done,r_wait,group_wid,addr,store,ar,r,mshr,pending,set_block,mshr_block");
        end
    end
    final if (fd != 0) $fclose(fd);

    function automatic int event_wid(input logic valid, input wid_t wid);
        return valid ? int'(wid) : -1;
    endfunction
    always @(posedge clk) begin
        if (fd != 0 && run)
            $fdisplay(fd, "%0d,%0d,%0d,%0d,%0d,%0d,%0d,%0d,%0d,%0d,%0d,%0d,%0d,%0d,%0d,%0d,%0d,%0d,%0d,%0d,%0d,%0d,%0d", cycle,
                event_wid(lsu_push, idex_wid_q), event_wid(smem_valid, sm_wid),
                event_wid(|sm_wb_mask, sm_wb_wid), event_wid(sm_read && sm_wb_stall, sm_wb_wid),
                event_wid(gm_req_start, gm_req_wid), event_wid(|gm_wb_mask, gm_wb_wid),
                event_wid(gm_blocked, gm_wb_wid), event_wid(gm_done, gm_wb_wid),
                event_wid(commit_wr, exwb_wid_q), event_wid(commit_bar, exwb_wid_q),
                bar_release, lsu_done, m_axi_rready_o && !m_axi_rvalid_i,
                event_wid(c2l_valid && c2l_ready, group_wid), {c2l_addr, 3'b0}, c2l_we,
                m_axi_arvalid_o && m_axi_arready_i, m_axi_rvalid_i && m_axi_rready_o,
                n_misses, n_reads, ev_set_block, ev_mshr_block);
    end
endmodule

bind SK_core tb_lsu_checks #(
    .NUM_WARPS(NUM_WARPS), .NUM_LANES(NUM_LANES), .WARP_W(WARP_W), .GPR_W(GPR_W), .SMEM_W(SMEM_W)
) u_lsu_checks (
    .run(u_perf.run_i), .push_global(idex_ctrl_q.mem_global),
    .push_store(idex_ctrl_q.op == SK_pkg::SK_OP_STORE), .push_rd(idex_ctrl_q.rd[GPR_W-1:0]),
    .sm_wid(u_lsu.sm_wid), .sm_last(u_lsu.sm_last), .sm_read(u_lsu.read_q),
    .group_wid(c2l_req_meta[META_W-1 -: WARP_W]),
    .n_misses(32'(mshr_used)), .n_reads(32'(axi_rd_pending)),
    .gm_blocked(c2l_rvalid && !c2l_rready), .*
);
