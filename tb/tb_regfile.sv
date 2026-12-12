// 独立的 4×4 读写检查。参考模型直接清除每个字，不依赖 DUT 的有效位实现。
module tb_regfile;
    logic clk, clear_i;
    logic [3:0] we_i;
    logic [3:0][3:0] wlane_i;
    logic [3:0][4:0] waddr_i;
    logic [3:0][3:0][31:0] wdata_i;
    logic [1:0] rd_wid_i, rd_wid_dbg_i, rd_lane_dbg_i;
    logic [4:0] raddr_a_i, raddr_b_i, raddr_c_i, raddr_dbg_i;
    logic [3:0][31:0] rdata_a_o, rdata_b_o, rdata_c_o;
    logic [31:0] rdata_dbg_o;

    SK_regfile dut (.*);
    logic [31:0] model [4][4][32];

    task automatic check_reads;
        #1;
        for (int l = 0; l < 4; l++) begin
            assert (rdata_a_o[l] === model[rd_wid_i][l][raddr_a_i])
                else $fatal(1, "A w%0d lane%0d r%0d", rd_wid_i, l, raddr_a_i);
            assert (rdata_b_o[l] === model[rd_wid_i][l][raddr_b_i])
                else $fatal(1, "B w%0d lane%0d r%0d", rd_wid_i, l, raddr_b_i);
            assert (rdata_c_o[l] === model[rd_wid_i][l][raddr_c_i])
                else $fatal(1, "C w%0d lane%0d r%0d", rd_wid_i, l, raddr_c_i);
        end
        assert (rdata_dbg_o === model[rd_wid_dbg_i][rd_lane_dbg_i][raddr_dbg_i])
            else $fatal(1, "DBG w%0d lane%0d r%0d", rd_wid_dbg_i, rd_lane_dbg_i, raddr_dbg_i);
    endtask

    task automatic tick;
        check_reads();  // 写入沿前仍然是旧值
        clk = 1;
        for (int w = 0; w < 4; w++) begin
            for (int l = 0; l < 4; l++) begin
                if (clear_i) begin
                    for (int r = 0; r < 32; r++) model[w][l][r] = 0;
                end else if (we_i[w] && wlane_i[w][l] && waddr_i[w] != 0) begin
                    model[w][l][waddr_i[w]] = wdata_i[w][l];
                end
            end
        end
        check_reads();
        clk = 0;
    endtask

    // 只改地址，不打时钟。四个读口各自覆盖所有线程和寄存器。
    task automatic scan;
        for (int i = 0; i < 512; i++) begin
            rd_wid_i = i[8:7];
            rd_wid_dbg_i = ~i[8:7];
            rd_lane_dbg_i = i[6:5];
            raddr_a_i = i[4:0];
            raddr_b_i = i[4:0] + 1;
            raddr_c_i = i[4:0] + 2;
            raddr_dbg_i = i[4:0] + 3;
            check_reads();
        end
    endtask

    initial begin
        clk = 0;
        clear_i = 1;
        we_i = '0;
        rd_wid_i = 0;
        rd_wid_dbg_i = 3;
        rd_lane_dbg_i = 1;
        raddr_a_i = 0;
        raddr_b_i = 0;
        raddr_c_i = 0;
        raddr_dbg_i = 0;
        for (int w = 0; w < 4; w++)
            for (int l = 0; l < 4; l++) model[w][l][0] = 0;
        tick();  // 首次 clear 前也检查 r0
        clear_i = 0;
        we_i = '1;
        wlane_i = '1;
        for (int r = 0; r < 32; r++) begin
            for (int w = 0; w < 4; w++) begin
                waddr_i[w] = r[4:0];
                for (int l = 0; l < 4; l++) wdata_i[w][l] = 1 + 128*w + 32*l + r;
            end
            raddr_c_i = r[4:0];
            raddr_dbg_i = r[4:0];
            tick();
        end
        scan();
        clear_i = 1;
        tick();  // 与全写撞拍，清零优先
        scan();
        clear_i = 0;
        wlane_i = 16'h8421;
        tick();  // 只恢复每个 warp 的一条 lane
        scan();

        repeat (4096) begin
            clear_i = ($urandom_range(127) == 0);
            we_i = 4'($urandom);
            wlane_i = 16'($urandom);
            waddr_i = 20'($urandom);
            for (int w = 0; w < 4; w++)
                for (int l = 0; l < 4; l++) wdata_i[w][l] = $urandom;
            {rd_wid_i, rd_wid_dbg_i, rd_lane_dbg_i} = 6'($urandom);
            {raddr_a_i, raddr_b_i, raddr_c_i, raddr_dbg_i} = 20'($urandom);
            tick();
        end
        scan();
        $display("regfile PASS (4 scans + 4096 random cycles)");
        $finish;
    end
endmodule
