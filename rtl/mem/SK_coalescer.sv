//! 将一条 warp 请求分成若干 64 B 行。每个 warp 同时至多有一组在下游。
//! 末组一经接收就可以取下一条请求，允许不同 warp 的缺失重叠。
//! 下游原样带回标签（warp、组掩码、各 lane 行内字号），读和写都按返回的
//! beat 号选 lane。store 数据在 LSU 槽中保留到完成，无需每项保存整行。

`include "SK_config.vh"

module SK_coalescer #(
    parameter int  LANES   = 4,
    parameter int  ENABLE  = `SK_COALESCE,
    parameter int  ADDR_W  = 32,
    parameter int  WARP_W  = 2,
    parameter int  META_W  = WARP_W + 5*LANES
) (
    input  logic                      clk,
    input  logic                      aresetn,
    input  logic                      flush_i,
    // 请求：LSU 已完成对齐/越界预检查，这里只管合并和搬运
    output logic                      req_ready_o,
    input  logic                      req_start_i,
    input  logic [WARP_W-1:0]         req_wid_i,
    input  logic                      req_we_i,
    input  logic [LANES-1:0]          req_mask_i,
    input  logic [LANES-1:0][31:0]    req_addr_i,
    input  logic [LANES-1:0][31:0]    store_data_i,
    // 下游突发接口（L1 或 AXI master）
    output logic                      dn_req_valid_o,
    input  logic                      dn_req_ready_i,
    output logic                      dn_req_we_o,
    output logic [ADDR_W-1:3]         dn_req_addr_o,     // beat 对齐
    output logic [2:0]                dn_req_len_o,
    output logic [META_W-1:0]         dn_req_meta_o,
    input  logic [META_W-1:0]         dn_rsp_meta_i,
    input  logic [2:0]                dn_rsp_beat_i,
    output logic [63:0]               dn_wdata_o,
    output logic [7:0]                dn_wstrb_o,
    input  logic                      dn_rbeat_valid_i,
    input  logic [63:0]               dn_rbeat_data_i,
    output logic                      dn_rbeat_ready_o,
    input  logic                      dn_done_i,
    input  logic                      dn_fault_i,
    // 返回的 warp 编号也用于取 store 数据和定位异常
    output logic [WARP_W-1:0]         wb_wid_o,
    output logic [LANES-1:0]          wb_we_o,
    output logic [LANES-1:0][31:0]    wb_data_o,
    input  logic                      wb_stall_i,
    // 到 LSU
    output logic                      busy_o,      // 分组前端占用
    output logic                      done_o,      // 一拍脉冲
    output logic                      fault_o      // 一拍脉冲
);

    typedef enum logic [1:0] {ST_IDLE, ST_ROUND, ST_SEND, ST_WAIT} state_e;

    state_e  state_q;
    logic    we_q;
    logic [LANES-1:0]       mask_q;
    logic [WARP_W-1:0]      wid_q;
    logic [LANES-1:0][31:0] addr_q;
    logic [LANES-1:0][3:0]  word_offset;
    logic [LANES-1:0]       served_q;
    // 当前组（ROUND 结尾寄存）
    logic [LANES-1:0]       group_q;
    logic [ADDR_W-7:0]      line_base_q;      // 行基址（addr[31:6]，低 6 位是行内偏移）
    logic [2:0]             first_beat_q, last_beat_q;
    // --- ROUND：算这一组 ---
    logic [LANES-1:0] cand;
    logic [LANES-1:0] group;
    logic             sel_found;
    logic [ADDR_W-7:0] sel_line;
    logic [2:0]       first_beat, last_beat;

    // 剩余需要被处理的 lane
    assign cand = mask_q & ~served_q;

    // 找最低的一个 candidate lane
    always_comb begin
        sel_found = 1'b0;
        sel_line  = '0;
        for (int lane = 0; lane < LANES; lane++) begin
            if (!sel_found && cand[lane]) begin
                sel_found = 1'b1;
                sel_line  = addr_q[lane][ADDR_W-1:6];
            end
        end
    end

    // 把更高的 lane 但是同 64B cacheline 合并到 group
    always_comb begin
        logic group_taken;
        group       = '0;
        group_taken = 1'b0;
        for (int lane = 0; lane < LANES; lane++) begin
            if (cand[lane]) begin
                if (ENABLE == 0) begin
                    if (!group_taken) begin
                        group[lane] = 1'b1;
                        group_taken = 1'b1;
                    end
                end else if (addr_q[lane][ADDR_W-1:6] == sel_line) begin
                    group[lane] = 1'b1;
                end
            end
        end
    end

    // 计算 first/last_beat，拍数 = 闭区间内 beat 数，空 beat 丢弃（读）或者 wstrb = 0（写）
    always_comb begin
        logic group_seen;
        first_beat = 3'd0;
        last_beat  = 3'd0;
        group_seen = 1'b0;
        for (int lane = 0; lane < LANES; lane++) begin
            if (group[lane]) begin
                if (!group_seen) begin
                    first_beat = addr_q[lane][5:3];
                    last_beat  = addr_q[lane][5:3];
                    group_seen = 1'b1;
                end else begin
                    if (addr_q[lane][5:3] < first_beat) first_beat = addr_q[lane][5:3];
                    if (addr_q[lane][5:3] > last_beat)  last_beat  = addr_q[lane][5:3];
                end
            end
        end
    end

    for (genvar lane = 0; lane < LANES; lane++) begin : g_offset
        assign word_offset[lane] = addr_q[lane][5:2];
    end
    assign req_ready_o   = (state_q == ST_IDLE);
    assign busy_o        = !req_ready_o;
    assign dn_req_valid_o = (state_q == ST_SEND) && !flush_i;
    assign dn_req_we_o    = we_q;
    assign dn_req_addr_o  = {line_base_q, first_beat_q};
    assign dn_req_len_o   = last_beat_q - first_beat_q;
    assign dn_req_meta_o  = {wid_q, group_q, word_offset};

    // --- 返回端与分组端独立。L1 可以先返回另一索引的命中 ---
    logic [LANES-1:0]      rsp_mask, beat_lanes;
    logic [LANES-1:0][3:0] rsp_word;
    assign {wb_wid_o, rsp_mask, rsp_word} = dn_rsp_meta_i;
    always_comb begin
        dn_wdata_o = '0;
        dn_wstrb_o = '0;
        for (int lane = 0; lane < LANES; lane++) begin
            beat_lanes[lane] = rsp_mask[lane] && (rsp_word[lane][3:1] == dn_rsp_beat_i);
            wb_data_o[lane] = rsp_word[lane][0] ? dn_rbeat_data_i[63:32] : dn_rbeat_data_i[31:0];
            // 同字写入保留最高活跃 lane。区间内的空 beat 不改任何字。
            if (beat_lanes[lane]) begin
                if (rsp_word[lane][0]) begin
                    dn_wdata_o[63:32] = store_data_i[lane];
                    dn_wstrb_o[7:4] = 4'hf;
                end else begin
                    dn_wdata_o[31:0] = store_data_i[lane];
                    dn_wstrb_o[3:0] = 4'hf;
                end
            end
        end
    end

    assign dn_rbeat_ready_o = !(wb_stall_i && (|beat_lanes));
    assign wb_we_o = (dn_rbeat_valid_i && dn_rbeat_ready_o && !flush_i) ? beat_lanes : '0;

    // 只有多行访问的非末组需要等自己的响应后再分组。
    wire more = (state_q == ST_WAIT) && (wb_wid_o == wid_q);
    assign done_o  = dn_done_i && !dn_fault_i && !more && !flush_i;
    assign fault_o = dn_done_i &&  dn_fault_i && !flush_i;

    always_ff @(posedge clk) begin
        if (!aresetn || flush_i) begin
            state_q <= ST_IDLE;
        end else begin
            unique case (state_q)
                ST_IDLE: if (req_start_i) begin
                    wid_q    <= req_wid_i;
                    we_q     <= req_we_i;
                    mask_q   <= req_mask_i;
                    addr_q   <= req_addr_i;
                    served_q <= '0;
                    state_q  <= ST_ROUND;
                end
                ST_ROUND: begin
                    group_q      <= group;
                    line_base_q  <= sel_line;
                    first_beat_q <= first_beat;
                    last_beat_q  <= last_beat;
                    state_q      <= ST_SEND;
                end
                ST_SEND: if (dn_req_ready_i) begin
                    served_q <= served_q | group_q;
                    state_q  <= ((served_q | group_q) == mask_q) ? ST_IDLE : ST_WAIT;
                end
                ST_WAIT: if (dn_done_i && more && !dn_fault_i) state_q <= ST_ROUND;
                default: state_q <= ST_IDLE;
            endcase
        end
    end
endmodule
