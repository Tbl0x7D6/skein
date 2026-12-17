//! 核内和外部都按单拍 64 B 行传输。所有读属于同一个 AXI ID，R 按 AR 顺序返回。
//! L1 在提交读请求时预留一项 MSHR。这里仅缓存一个待握手地址，并独立跟踪
//! 已握手但尚未收到 R 的数目。写回串行，AW 和 W 可按任意顺序握手。
//! 遇到 trap，L1 放弃片上状态。这里保持已经拉高的 VALID，接完所有 R/B。

`include "SK_config.vh"

module SK_axi_master #(
    parameter int ADDR_W     = 32,
    parameter int AXI_ADDR_W = 64,
    parameter int AXI_DATA_W = `SK_AXI_DATA_W,
    parameter int MSHRS      = `SK_L1_MSHRS,
    parameter int COUNT_W    = $clog2(MSHRS + 1)
) (
    input  logic                      clk,
    input  logic                      aresetn,
    input  logic                      abort_i,
    input  logic [AXI_ADDR_W-1:0]     base_i,
    input  logic                      req_valid_i,
    output logic                      req_ready_o,
    input  logic                      req_we_i,
    input  logic [ADDR_W-1:6]         req_line_i,
    input  logic [AXI_DATA_W-1:0]     wdata_i,
    input  logic [AXI_DATA_W/8-1:0]   wstrb_i,
    output logic                      rd_valid_o,
    input  logic                      rd_ready_i,
    output logic [AXI_DATA_W-1:0]     rd_data_o,
    output logic                      rd_fault_o,
    output logic                      wr_done_o,
    output logic                      wr_fault_o,
    output logic                      busy_o,
    output logic [COUNT_W-1:0]        rd_pending_o,
    output logic                      ev_rd_txn_o,
    output logic                      ev_wr_txn_o,
    // AXI4 主口（512-bit）
    output logic [AXI_ADDR_W-1:0]     m_axi_awaddr_o,
    output logic [7:0]                m_axi_awlen_o,
    output logic [2:0]                m_axi_awsize_o,
    output logic [1:0]                m_axi_awburst_o,
    output logic                      m_axi_awvalid_o,
    input  logic                      m_axi_awready_i,
    output logic [AXI_DATA_W-1:0]     m_axi_wdata_o,
    output logic [AXI_DATA_W/8-1:0]   m_axi_wstrb_o,
    output logic                      m_axi_wlast_o,
    output logic                      m_axi_wvalid_o,
    input  logic                      m_axi_wready_i,
    input  logic [1:0]                m_axi_bresp_i,
    input  logic                      m_axi_bvalid_i,
    output logic                      m_axi_bready_o,
    output logic [AXI_ADDR_W-1:0]     m_axi_araddr_o,
    output logic [7:0]                m_axi_arlen_o,
    output logic [2:0]                m_axi_arsize_o,
    output logic [1:0]                m_axi_arburst_o,
    output logic                      m_axi_arvalid_o,
    input  logic                      m_axi_arready_i,
    input  logic [AXI_DATA_W-1:0]     m_axi_rdata_i,
    input  logic [1:0]                m_axi_rresp_i,
    input  logic                      m_axi_rlast_i,
    input  logic                      m_axi_rvalid_i,
    output logic                      m_axi_rready_o
);

    logic [AXI_ADDR_W-1:0] addr_q;
    logic ar_q, aw_q, w_q, b_q;
    logic [COUNT_W-1:0] live_q;

    wire take = req_valid_i && req_ready_o;
    wire take_ar = ar_q && m_axi_arready_i;
    wire take_r = m_axi_rvalid_i && m_axi_rready_o;
    wire take_aw = aw_q && m_axi_awready_i;
    wire take_w = w_q && m_axi_wready_i;

    assign busy_o = ar_q || aw_q || w_q || b_q || wr_done_o || (live_q != '0);
    // MSHR 已给每一条读留出返回位置。写回前 L1 等较老的填充全部返回。
    assign req_ready_o = !abort_i && !(ar_q || aw_q || w_q || b_q || wr_done_o);
    assign rd_pending_o = live_q;
    assign ev_rd_txn_o = take_ar;
    assign ev_wr_txn_o = (aw_q || w_q) && (!aw_q || take_aw) && (!w_q || take_w);

    assign m_axi_araddr_o  = addr_q;
    assign m_axi_arlen_o   = 8'd0;
    assign m_axi_arsize_o  = 3'd6;
    assign m_axi_arburst_o = 2'b01;
    assign m_axi_arvalid_o = ar_q;
    assign m_axi_rready_o  = (live_q != '0) && (abort_i || rd_ready_i);
    assign rd_valid_o      = (live_q != '0) && m_axi_rvalid_i;
    assign rd_data_o       = m_axi_rdata_i;
    assign rd_fault_o      = (m_axi_rresp_i != 2'b00) || !m_axi_rlast_i;

    assign m_axi_awaddr_o  = addr_q;
    assign m_axi_awlen_o   = 8'd0;
    assign m_axi_awsize_o  = 3'd6;
    assign m_axi_awburst_o = 2'b01;
    assign m_axi_awvalid_o = aw_q;
    assign m_axi_wlast_o   = 1'b1;
    assign m_axi_wvalid_o  = w_q;
    assign m_axi_bready_o  = b_q;

    always_ff @(posedge clk) begin
        if (take) addr_q <= base_i + AXI_ADDR_W'({req_line_i, 6'b0});
        if (take && req_we_i) begin
            m_axi_wdata_o <= wdata_i;
            m_axi_wstrb_o <= wstrb_i;
        end

        if (!aresetn) begin
            ar_q <= 1'b0;
            live_q <= '0;
            aw_q <= 1'b0;
            w_q <= 1'b0;
            b_q <= 1'b0;
            wr_done_o <= 1'b0;
            wr_fault_o <= 1'b0;
        end else begin
            if (take && !req_we_i) ar_q <= 1'b1;
            else if (take_ar) ar_q <= 1'b0;
            unique case ({take_ar, take_r})
                2'b10: live_q <= live_q + COUNT_W'(1);
                2'b01: live_q <= live_q - COUNT_W'(1);
                default: ;
            endcase

            if (take && req_we_i) begin
                aw_q <= 1'b1;
                w_q <= 1'b1;
            end
            if (take_aw) aw_q <= 1'b0;
            if (take_w) w_q <= 1'b0;
            if (ev_wr_txn_o) b_q <= 1'b1;
            if (b_q && m_axi_bvalid_i) b_q <= 1'b0;
            wr_done_o <= b_q && m_axi_bvalid_i;
            wr_fault_o <= b_q && m_axi_bvalid_i && (m_axi_bresp_i != 2'b00);
        end
    end
endmodule
