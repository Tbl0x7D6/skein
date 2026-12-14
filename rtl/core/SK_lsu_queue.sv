//! LSU 的短 FIFO 只排 warp 号。每个 warp 只能占一个槽，所以任一队列最多有
//! WARPS 项，不需要反压入口。用移位寄存器让队首直接驱动选址，出队和入队可同拍。

module SK_lsu_queue #(
    parameter int WARPS  = 4,
    parameter int WARP_W = (WARPS > 1) ? $clog2(WARPS) : 1
) (
    input  logic              clk,
    input  logic              aresetn,
    input  logic              flush_i,
    input  logic              push_i,
    input  logic [WARP_W-1:0] wid_i,
    input  logic              pop_i,
    output logic              valid_o,
    output logic [WARP_W-1:0] wid_o
);
    localparam int COUNT_W = $clog2(WARPS + 1);
    logic [COUNT_W-1:0] count_q, kept;
    logic [WARPS-1:0][WARP_W-1:0] ids_q, ids_d;

    assign valid_o = (count_q != '0);
    assign wid_o   = ids_q[0];

    always_comb begin
        kept = count_q - COUNT_W'(pop_i);
        ids_d = pop_i ? (ids_q >> WARP_W) : ids_q;
        if (push_i) ids_d[WARP_W'(kept)] = wid_i;
    end

    always_ff @(posedge clk) begin
        if (!aresetn || flush_i) begin
            count_q <= '0;
        end else begin
            count_q <= kept + COUNT_W'(push_i);
            ids_q   <= ids_d;
        end
    end
endmodule
