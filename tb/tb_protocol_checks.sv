// 每个成功的 block 必须且只能有一次 flush，异常排空后不能遗留请求。
// 只在协议测试中 bind，不改变综合顶层的端口和状态。
module tb_protocol_checks (
    input logic clk, aresetn, start_i, done_o,
    input logic [3:0] status_o,
    input logic l1_flush, l1_flush_busy, l1_flush_done,
    input logic coalescer_busy, axi_busy, c2l_ready, c2l_valid,
    input logic f1_valid_q, f2_valid_q, ifid_valid_q, idex_valid_q, exwb_valid_q,
    input logic m_axi_arvalid_o, m_axi_arready_i, m_axi_awvalid_o, m_axi_awready_i,
    input logic m_axi_wvalid_o, m_axi_wready_i,
    input logic [63:0] m_axi_araddr_o, m_axi_awaddr_o, m_axi_wstrb_o,
    input logic [511:0] m_axi_wdata_o
);
    logic requested, completed;
    always_ff @(posedge clk) begin
        if (!aresetn || start_i) begin
            requested <= 1'b0;
            completed <= 1'b0;
        end else begin
            if (l1_flush) begin
                assert (!requested && c2l_ready && !c2l_valid);
                requested <= 1'b1;
            end
            if (l1_flush_done) begin
                assert (requested && !completed);
                completed <= 1'b1;
            end
            if (done_o) begin
                assert (requested == completed);
                assert ((status_o != SK_pkg::SK_STATUS_OK) || completed);
                assert (!(coalescer_busy || axi_busy || l1_flush_busy));
                assert (!(f1_valid_q || f2_valid_q || ifid_valid_q || idex_valid_q || exwb_valid_q));
            end
        end
    end

    // 接收方撤销 ready 时，即使出现 trap，已经送出的 valid 和载荷也不能撤回。
    assert property (@(posedge clk) disable iff (!aresetn)
        m_axi_arvalid_o && !m_axi_arready_i |=> m_axi_arvalid_o && $stable(m_axi_araddr_o));
    assert property (@(posedge clk) disable iff (!aresetn)
        m_axi_awvalid_o && !m_axi_awready_i |=> m_axi_awvalid_o && $stable(m_axi_awaddr_o));
    assert property (@(posedge clk) disable iff (!aresetn)
        m_axi_wvalid_o && !m_axi_wready_i |=> m_axi_wvalid_o &&
        $stable({m_axi_wstrb_o, m_axi_wdata_o}));
endmodule

bind SK_core tb_protocol_checks u_protocol_checks (.*);
