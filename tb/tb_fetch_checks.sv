// 独立跟踪发射到译码、执行、提交，只在 Verilator 测试台中使用。
// 用装载口的镜像检查指令，用上一次提交的下一 PC 检查控制流和重发。
module tb_fetch_checks #(
    parameter int NUM_WARPS = 4,
    parameter int WARP_W = 2,
    parameter int IMEM_DEPTH = 4096
) (
    input logic clk, aresetn, start_i, stop_now,
    input logic imem_we_i,
    input logic [$clog2(IMEM_DEPTH)-1:0] imem_addr_i,
    input logic [15:0] imem_words_i,
    input logic [31:0] imem_wdata_i,
    input logic issue_valid, replay, bar_release,
    input logic [WARP_W-1:0] issue_wid, ifid_wid_q, idex_wid_q, exwb_wid_q,
    input logic [15:0] fetch_pc, ifid_pc_q, idex_pc_q,
    input logic [31:0] ifid_insn_q, idex_insn_q, exwb_npc_q,
    input logic ifid_valid_q, ifid_oob_q, idex_valid_q, exwb_valid_q,
    input logic op_is_bar, op_is_exit
);
    typedef struct packed {
        logic valid;
        logic [WARP_W-1:0] wid;
        logic [15:0] pc;
    } request_t;

    logic [31:0] image [IMEM_DEPTH];
    logic [31:0] next_pc [NUM_WARPS];
    logic [NUM_WARPS-1:0] waiting, exited;
    request_t fetch, decode, execute;
    logic commit_valid;
    logic [WARP_W-1:0] commit_wid;
    longint unsigned cycle;

    always_ff @(posedge clk) begin
        if (imem_we_i) image[imem_addr_i] <= imem_wdata_i;
        if (!aresetn || start_i) cycle <= 0;
        else cycle <= cycle + 1;

        // 陷入当拍仍检查出错的指令，下一拍起应全部无效。
        if (aresetn && !start_i) begin
            assert (ifid_valid_q == decode.valid)
                else $fatal(1, "t=%0d decode valid expected %b, got %b", cycle, decode.valid, ifid_valid_q);
            if (decode.valid) begin
                assert (ifid_wid_q == decode.wid && ifid_pc_q == decode.pc)
                    else $fatal(1, "t=%0d decode expected W%0d PC=%0d, got W%0d PC=%0d",
                                cycle, decode.wid, decode.pc, ifid_wid_q, ifid_pc_q);
                assert (32'(decode.pc) == next_pc[decode.wid])
                    else $fatal(1, "t=%0d W%0d expected next PC=%0d, got PC=%0d",
                                cycle, decode.wid, next_pc[decode.wid], decode.pc);
                assert (ifid_oob_q == (decode.pc >= imem_words_i || 32'(decode.pc) >= IMEM_DEPTH))
                    else $fatal(1, "t=%0d W%0d PC=%0d image=%0d capacity=%0d got oob=%b",
                                cycle, decode.wid, decode.pc, imem_words_i, IMEM_DEPTH, ifid_oob_q);
                if (!ifid_oob_q) begin
                    assert (ifid_insn_q == image[decode.pc[$clog2(IMEM_DEPTH)-1:0]])
                        else $fatal(1, "t=%0d W%0d PC=%0d instruction expected %08x, got %08x",
                                    cycle, decode.wid, decode.pc,
                                    image[decode.pc[$clog2(IMEM_DEPTH)-1:0]], ifid_insn_q);
                end
            end
            assert (idex_valid_q == execute.valid)
                else $fatal(1, "t=%0d execute valid expected %b, got %b", cycle, execute.valid, idex_valid_q);
            if (execute.valid) begin
                assert (idex_wid_q == execute.wid && idex_pc_q == execute.pc)
                    else $fatal(1, "t=%0d execute expected W%0d PC=%0d, got W%0d PC=%0d",
                                cycle, execute.wid, execute.pc, idex_wid_q, idex_pc_q);
                assert (idex_insn_q == image[execute.pc[$clog2(IMEM_DEPTH)-1:0]])
                    else $fatal(1, "t=%0d W%0d PC=%0d wrong execute instruction %08x",
                                cycle, execute.wid, execute.pc, idex_insn_q);
            end
            assert (exwb_valid_q == commit_valid)
                else $fatal(1, "t=%0d commit valid expected %b, got %b", cycle, commit_valid, exwb_valid_q);
            if (commit_valid) begin
                assert (exwb_wid_q == commit_wid)
                    else $fatal(1, "t=%0d commit expected W%0d, got W%0d", cycle, commit_wid, exwb_wid_q);
            end
            if (issue_valid) begin
                // 允许与同一 warp 的提交重叠，不能抢在分支解析或重发判定之前。
                assert (!(fetch.valid && fetch.wid == issue_wid)
                     && !(decode.valid && decode.wid == issue_wid)
                     && !(execute.valid && execute.wid == issue_wid))
                    else $fatal(1, "t=%0d W%0d PC=%0d issued too early", cycle, issue_wid, fetch_pc);
                assert (!waiting[issue_wid] && !exited[issue_wid])
                    else $fatal(1, "t=%0d W%0d PC=%0d issued past BAR/EXIT", cycle, issue_wid, fetch_pc);
            end
        end

        if (!aresetn || start_i || stop_now) begin
            fetch <= '0;
            decode <= '0;
            execute <= '0;
            commit_valid <= 1'b0;
            waiting <= '0;
            exited <= '0;
            for (int w = 0; w < NUM_WARPS; ++w) next_pc[w] <= '0;
        end else begin
            fetch <= '{issue_valid, issue_wid, fetch_pc};
            decode <= fetch;
            execute <= '{decode.valid && !replay, decode.wid, decode.pc};
            commit_valid <= execute.valid;
            commit_wid <= execute.wid;
            if (commit_valid) next_pc[commit_wid] <= exwb_npc_q;

            // 重发的 BAR/EXIT 尚未生效。接受之后等到屏障释放或下一次启动。
            if (bar_release) waiting <= '0;
            if (decode.valid && !replay) begin
                if (op_is_bar) waiting[decode.wid] <= 1'b1;
                if (op_is_exit) exited[decode.wid] <= 1'b1;
            end
        end
    end
endmodule

bind SK_core tb_fetch_checks #(
    .NUM_WARPS(NUM_WARPS), .WARP_W(WARP_W), .IMEM_DEPTH(IMEM_DEPTH)
) u_fetch_checks (.*);
