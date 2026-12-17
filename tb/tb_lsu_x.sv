//! 四态仿真。空拍的 warp 号和不活跃 lane 的地址可以是 X，不能污染有效状态。
//! 直接驱动合并器的完成信号，让四个不同来源的 done 同拍到达。
module tb_lsu_x;
    logic clk = 0, aresetn = 0, push = 0, stall = 0, gm_done = 0;
    logic [1:0] wid, sm_wid, gm_wid;
    logic store, global_mem;
    logic [3:0] mask, busy, done, req, wb;
    logic [4:0] sm_rd, gm_rd;
    logic [3:0][32:0] addr;
    logic issue, we, start, fault;
    always #5 clk = ~clk;

    SK_lsu dut (
        .clk, .aresetn, .flush_i(1'b0),
        .push_i(push), .push_wid_i(wid), .push_store_i(store), .push_global_i(global_mem),
        .push_addr_i(addr), .push_mask_i(mask), .push_wdata_i(128'd42),
        .push_rd_i(5'd5), .push_pc_i(16'd3), .busy_o(busy), .done_o(done),
        .smem_valid_o(issue), .smem_we_o(we), .smem_req_mask_o(req),
        .sm_wb_stall_i(stall), .sm_wb_mask_o(wb), .sm_wb_wid_o(sm_wid), .sm_wb_addr_o(sm_rd),
        .gm_req_ready_i(1'b1), .gm_req_start_o(start), .gm_req_wid_o(gm_wid),
        .gm_done_i(gm_done), .gm_wb_wid_i(2'd0),
        .gm_wb_addr_o(gm_rd), .gm_fault_i(1'b0), .fault_o(fault),
        .smem_addr_o(), .smem_wdata_o(), .gm_req_we_o(), .gm_req_mask_o(),
        .gm_req_addr_o(), .gm_store_data_o(), .fault_code_o(), .fault_wid_o(), .fault_pc_o(),
        .ev_lds_txn_o(), .ev_sts_txn_o(), .ev_lds_replay_o(), .ev_sts_replay_o()
    );

    task automatic send(input logic [1:0] warp, input logic is_store, is_global,
                        input logic [3:0] lanes);
        push = 1;
        wid = warp;
        store = is_store;
        global_mem = is_global;
        mask = lanes;
    endtask

    task automatic bubble;
        push = 0;
        {wid, store, global_mem, mask, addr} = 'x;
    endtask

    // 在上升沿之间检查下一拍的握手。无 SRAM 请求时，地址和代表掩码可以是 X。
    task automatic check(input logic [3:0] occupied, finished, selected, returned,
                         input logic launch = 0);
        #1;
        if ({busy, done, issue, wb, start, fault} !==
            {occupied, finished, |selected, returned, launch, 1'b0} || (issue && req !== selected))
            $fatal(1, "t=%0t busy=%b done=%b issue=%b req=%b wb=%b start=%b fault=%b",
                   $time, busy, done, issue, req, wb, start, fault);
    endtask

    initial begin
        bubble();
        @(negedge clk);
        aresetn = 1;
        repeat (3) begin
            @(negedge clk);
            check(0, 0, 0, 0);
        end

        // W2，lane 3 与 0 同址，lane 1 在同 bank 的另一个字。lane 2 的地址未知。
        send(2, 0, 0, 4'b1011);
        addr[0] = 0;
        addr[1] = 16;
        addr[3] = 0;
        @(negedge clk);
        bubble();
        check(4, 0, 0, 0);
        @(negedge clk);
        check(4, 0, 8, 0);
        stall = 1;
        repeat (2) begin
            @(negedge clk);
            check(4, 0, 0, 0);
        end
        stall = 0;
        check(4, 0, 2, 9);
        @(negedge clk);
        check(4, 4, 0, 2);
        @(negedge clk);
        check(0, 0, 0, 0);

        // 依次送入 W0 全局读、W1 共享读、W2 共享写和 W3 空掩码。
        addr[0] = 0;
        send(0, 0, 1, 1);
        @(negedge clk);
        send(1, 0, 0, 1);
        check(1, 0, 0, 0);
        @(negedge clk);
        send(2, 1, 0, 1);
        check(3, 0, 0, 0, 1);
        if (gm_wid !== 0) $fatal(1, "wrong request tag");
        @(negedge clk);
        send(3, 0, 0, 0);
        check(7, 0, 1, 0);
        @(negedge clk);
        bubble();
        gm_done = 1;
        check(15, 15, 1, 1);
        if ({sm_wid, gm_rd, sm_rd, we} !== {2'd1, 5'd5, 5'd5, 1'b1})
            $fatal(1, "wrong completion tags");
        @(negedge clk);
        gm_done = 0;
        check(0, 0, 0, 0);
        $display("tb_lsu_x PASS");
        $finish;
    end
endmodule
