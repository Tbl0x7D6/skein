//! 每个 warp × 每个 lane 一套通用寄存器：WARPS × LANES × NUM_GPR × WIDTH，
//! 组合读、每 warp 一个写口（per-lane 写使能）。
//!
//! `r0` 恒为 0（写 r0 被丢弃）。第三个读口给 `FMA` 的 `rd`（既读又写）和 `STG`/`STS`
//! 的源寄存器（它的编号也在 rd 字段），第四个是独立的调试扫描口。见 docs/design.md §12.5。
//!
//! `SK_core` 按 warp 选择流水线提交或 LSU 回写。两者撞上同一个 warp 时让 LSU 等一拍。
//! block 开始的清零优先于所有写入。

module SK_regfile #(
    parameter int WARPS   = 4,
    parameter int LANES   = 4,
    parameter int NUM_GPR = 32,
    parameter int WIDTH   = 32,
    parameter int WARP_W  = (WARPS > 1) ? $clog2(WARPS) : 1,
    parameter int LANE_W  = (LANES > 1) ? $clog2(LANES) : 1,
    parameter int GPR_W   = (NUM_GPR > 1) ? $clog2(NUM_GPR) : 1
) (
    input  logic                                   clk,
    input  logic                                   clear_i,     // 块开始：架构状态清零
    // 写口：每个 warp 一个，per-lane 写使能
    input  logic [WARPS-1:0]                       we_i,
    input  logic [WARPS-1:0][LANES-1:0]            wlane_i,
    input  logic [WARPS-1:0][GPR_W-1:0]            waddr_i,
    input  logic [WARPS-1:0][LANES-1:0][WIDTH-1:0] wdata_i,
    // 读口 A / B / C：一次只读一个 warp（就是译码级那条指令的 warp）
    input  logic [WARP_W-1:0]                      rd_wid_i,
    input  logic [GPR_W-1:0]                       raddr_a_i,
    output logic [LANES-1:0][WIDTH-1:0]            rdata_a_o,
    input  logic [GPR_W-1:0]                       raddr_b_i,
    output logic [LANES-1:0][WIDTH-1:0]            rdata_b_o,
    input  logic [GPR_W-1:0]                       raddr_c_i,
    output logic [LANES-1:0][WIDTH-1:0]            rdata_c_o,
    // 调试扫描口
    input  logic [WARP_W-1:0]                      rd_wid_dbg_i,
    input  logic [LANE_W-1:0]                      rd_lane_dbg_i,
    input  logic [GPR_W-1:0]                       raddr_dbg_i,
    output logic [WIDTH-1:0]                       rdata_dbg_o
);

    logic [WARPS-1:0][LANES-1:0][WIDTH-1:0] a, b, c, dbg;

    // 每个线程一个独立写入的 bank。综合器可复制同一份数据，提供四个组合读口。
    for (genvar warp = 0; warp < WARPS; warp++) begin : g_warp
        for (genvar lane = 0; lane < LANES; lane++) begin : g_lane
            (* ram_style = "distributed" *) logic [WIDTH-1:0] words [0:NUM_GPR-1];
            logic [NUM_GPR-1:1] written_q;
            wire [NUM_GPR-1:0] valid = {written_q, 1'b0};  // r0 的有效位接地
            wire write_en = we_i[warp] && wlane_i[warp][lane] && (waddr_i[warp] != '0);

            // 同拍清空所有有效位。旧数据保留在 RAM 中，直到本 lane 写入该字才可见。
            always_ff @(posedge clk) begin
                if (clear_i) begin
                    written_q <= '0;
                end else if (write_en) begin
                    words[waddr_i[warp]] <= wdata_i[warp][lane];
                    written_q[waddr_i[warp]] <= 1'b1;
                end
            end

            assign a[warp][lane]   = valid[raddr_a_i]   ? words[raddr_a_i]   : '0;
            assign b[warp][lane]   = valid[raddr_b_i]   ? words[raddr_b_i]   : '0;
            assign c[warp][lane]   = valid[raddr_c_i]   ? words[raddr_c_i]   : '0;
            assign dbg[warp][lane] = valid[raddr_dbg_i] ? words[raddr_dbg_i] : '0;
        end
    end
    assign rdata_a_o   = a[rd_wid_i];
    assign rdata_b_o   = b[rd_wid_i];
    assign rdata_c_o   = c[rd_wid_i];
    assign rdata_dbg_o = dbg[rd_wid_dbg_i][rd_lane_dbg_i];

endmodule
