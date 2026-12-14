//! 每个 warp 记录正在等 LDG/LDS 的目标寄存器，S3 按实际的源和目标检查。
//! RAW 必须等最后一轮写回之后再读，写回当拍的组合读口仍是旧值。
//! WAW 可以在旧 load 完成当拍通过，新指令最早下一拍才进 LSU。
//! 若同一个寄存器既是源又是目标，仍须按 RAW 重发。

module SK_scoreboard #(
    parameter int WARPS  = 4,
    parameter int NUM_GPR = 32,
    parameter int WARP_W = (WARPS > 1) ? $clog2(WARPS) : 1,
    parameter int GPR_W  = (NUM_GPR > 1) ? $clog2(NUM_GPR) : 1
) (
    input  logic                          clk,
    input  logic                          aresetn,
    input  logic                          start_i,       // 块开始：清空
    // 译码级（S3）的检查
    input  logic                          chk_valid_i,
    input  logic [WARP_W-1:0]             chk_wid_i,
    input  logic [2:0]                    chk_srcs_i,    // bit0 = ra、bit1 = rb、bit2 = rd
    input  logic                          chk_wr_rd_i,
    input  logic [GPR_W-1:0]              chk_ra_i,
    input  logic [GPR_W-1:0]              chk_rb_i,
    input  logic [GPR_W-1:0]              chk_rd_i,
    output logic                          hazard_o,
    // 设置 / 清除
    input  logic                          set_valid_i,   // 译码出一条 load：rd 进 scoreboard
    input  logic [WARP_W-1:0]             set_wid_i,
    input  logic [GPR_W-1:0]              set_rd_i,
    input  logic [WARPS-1:0]              clear_i,       // LSU 报该 warp 的请求做完了
    output logic [WARPS-1:0]              busy_o         // 该 warp 有寄存器在等 load
);

    logic [WARPS-1:0][NUM_GPR-1:0] pend_q;
    logic [NUM_GPR-1:0]            pend_chk;
    logic                          raw, waw;

    always_comb begin
        pend_chk = pend_q[chk_wid_i];
        raw = (chk_srcs_i[0] && pend_chk[chk_ra_i])
           || (chk_srcs_i[1] && pend_chk[chk_rb_i])
           || (chk_srcs_i[2] && pend_chk[chk_rd_i]);
        waw = chk_wr_rd_i && pend_chk[chk_rd_i] && !clear_i[chk_wid_i];

        hazard_o = chk_valid_i && (raw || waw);
        for (int warp = 0; warp < WARPS; warp++) begin
            busy_o[warp] = |pend_q[warp];
        end
    end

    always_ff @(posedge clk) begin
        if (!aresetn || start_i) begin
            pend_q <= '0;
        end else begin
            for (int warp = 0; warp < WARPS; warp++) begin
                if (clear_i[warp]) begin
                    pend_q[warp] <= '0;
                end
                // 旧 load 写回与下一条 load 的译码可以同拍，后置位保留新目标。
                if (set_valid_i && (set_wid_i == WARP_W'(warp)) && (set_rd_i != '0)) begin
                    pend_q[warp][set_rd_i] <= 1'b1;
                end
            end
        end
    end

endmodule
