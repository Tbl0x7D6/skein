//! shared memory，默认 bank 数等于 lane 数，每个 bank 含一个写口和一个同步读口。
//! LSU 每轮只为每个被访问的 bank 选一条代表 lane，其余同址 lane 按 bank 取广播数据。
//! 读数据和 lane 到 bank 的映射同时打一拍，下一轮可以立即换地址。
//!
//! 主机口使用字地址，供 testbench 在核空闲时装初态和读快照。

`include "SK_config.vh"

module SK_smem #(
    parameter int LANES  = 4,
    parameter int BANKS  = LANES,          // 2 的幂
    parameter int KBYTES = `SK_SMEM_KB,
    parameter int W_W    = $clog2(KBYTES * 1024 / 4)
) (
    input  logic                   clk,
    input  logic                   aresetn,
    // lane 访问（一轮）
    input  logic [LANES-1:0]       req_mask_i,
    input  logic                   valid_i,
    input  logic                   we_i,
    input  logic [LANES-1:0][W_W-1:0] addr_i,    // 字地址
    input  logic [LANES-1:0][31:0] wdata_i,
    output logic [LANES-1:0][31:0] rdata_o,     // 同步读，下一拍有效
    // 主机口（字地址）
    input  logic                   host_we_i,
    input  logic [W_W-1:0]         host_waddr_i,     // 字地址
    input  logic [31:0]            host_wdata_i,
    input  logic [W_W-1:0]         host_raddr_i,     // 字地址
    input  logic                   host_re_i,
    output logic [31:0]            host_rdata_o
);

    localparam int BANK_W   = (BANKS > 1) ? $clog2(BANKS) : 1;
    localparam int WORDS_PER_BANK = (KBYTES * 1024 / 4) / BANKS;
    localparam int ROW_W    = $clog2(WORDS_PER_BANK);

    logic [31:0] mem_q [BANKS][WORDS_PER_BANK];
    logic [31:0] rd_q  [BANKS];

    // 每条 lane 落在哪个 bank / 哪一行
    logic [BANK_W-1:0] lane_bank [LANES], read_bank_q [LANES];
    logic [ROW_W-1:0]  lane_row  [LANES];
    always_comb begin
        for (int lane = 0; lane < LANES; lane++) begin
            lane_bank[lane] = addr_i[lane][BANK_W-1:0];
            lane_row[lane]  = addr_i[lane][W_W-1:BANK_W];
        end
    end

    logic [BANK_W-1:0] host_wbank, host_rbank_q;
    assign host_wbank = host_waddr_i[BANK_W-1:0];

    generate
        for (genvar b = 0; b < BANKS; b++) begin : g_bank
            logic             wr_en;
            logic [ROW_W-1:0] wr_row, rd_row;
            logic [31:0]      wr_data;
            logic             host_hit;
            logic             selected;
            logic [ROW_W-1:0] row;
            logic [31:0]      data;

            assign host_hit = host_we_i && (host_wbank == BANK_W'(b));

            // LSU 保证代表的 bank 两两不同，可用独热选择器并行归并。
            always_comb begin
                selected = 1'b0;
                row      = '0;
                data     = '0;
                for (int lane = 0; lane < LANES; lane++) begin
                    if (req_mask_i[lane] && (lane_bank[lane] == BANK_W'(b))) begin
                        selected = 1'b1;
                        row     |= lane_row[lane];
                        data    |= wdata_i[lane];
                    end
                end
            end

            assign wr_en   = host_hit || (valid_i && we_i && selected);
            assign wr_row  = host_hit ? host_waddr_i[W_W-1:BANK_W] : row;
            assign wr_data = host_hit ? host_wdata_i : data;
            assign rd_row  = host_re_i ? host_raddr_i[W_W-1:BANK_W] : row;

            always_ff @(posedge clk) begin
                // 复位只清读寄存器：主机口在复位期间就要能写初态
                if (wr_en) mem_q[b][wr_row] <= wr_data;
                if (!aresetn) rd_q[b] <= '0;
                else if (host_re_i || (valid_i && !we_i && selected)) rd_q[b] <= mem_q[b][rd_row];
            end
        end
    endgenerate

    // 无新访问时保持映射和所有 bank 的读数据，允许寄存器堆对返回施加背压。
    always_ff @(posedge clk) begin
        if (valid_i && !we_i) read_bank_q <= lane_bank;
        if (host_re_i) host_rbank_q <= host_raddr_i[BANK_W-1:0];
    end

    always_comb begin
        for (int lane = 0; lane < LANES; lane++) begin
            rdata_o[lane] = rd_q[read_bank_q[lane]];
        end
        host_rdata_o = rd_q[host_rbank_q];
    end

endmodule
