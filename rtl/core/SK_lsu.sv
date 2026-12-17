//! 非阻塞访存，每个 warp 只有一个请求槽。执行级每拍最多推进一条请求，
//! 下一拍检查所有活跃 lane。空掩码直接完成，合法请求按地址空间排队。
//!
//! shared 每拍按 bank 选择并发出一轮，同时接收上一轮的同步读结果。
//! global 由合并器按行处理。两路可以同时写不同 warp 的寄存器堆。
//! 直到最后一次写入或读回被接受才释放槽，供 scoreboard、BAR 和 EXIT 判断。

`include "SK_config.vh"

module SK_lsu #(
    parameter int WARPS  = 4,
    parameter int LANES  = 4,
    parameter int WARP_W = (WARPS > 1) ? $clog2(WARPS) : 1,
    parameter int GPR_W  = 5,
    parameter int BANK_W = (LANES > 1) ? $clog2(LANES) : 1,
    parameter int SMEM_BYTES = `SK_SMEM_KB * 1024,
    parameter int GMEM_BYTES = `SK_GMEM_KB * 1024
) (
    input  logic                            clk,
    input  logic                            aresetn,
    // 执行级已算出地址和门控掩码，push 时对应槽必须空闲。
    input  logic                            push_i,
    input  logic [WARP_W-1:0]               push_wid_i,
    input  logic                            push_store_i,
    input  logic                            push_global_i,
    input  logic [GPR_W-1:0]                push_rd_i,               // load 的写回目标
    input  logic [15:0]                     push_pc_i,               // 出错时报告给 core
    input  logic [LANES-1:0][32:0]          push_addr_i,
    input  logic [LANES-1:0][31:0]          push_wdata_i,
    input  logic [LANES-1:0]                push_mask_i,
    output logic [WARPS-1:0]                busy_o,
    output logic [WARPS-1:0]                done_o,
    // 数据直接从 SRAM / 合并器送到核，这里给出写回标签和 shared 的广播掩码
    output logic [LANES-1:0]                sm_wb_mask_o,
    output logic [WARP_W-1:0]               sm_wb_wid_o,
    output logic [GPR_W-1:0]                sm_wb_addr_o,
    input  logic                            sm_wb_stall_i,
    input  logic [WARP_W-1:0]               gm_wb_wid_i,
    output logic [GPR_W-1:0]                gm_wb_addr_o,
    // 出错与排空
    output logic                            fault_o,
    output logic [3:0]                      fault_code_o,
    output logic [WARP_W-1:0]               fault_wid_o,
    output logic [15:0]                     fault_pc_o,
    input  logic                            flush_i,
    // shared 使用字地址，valid 时每个 bank 至多一个代表 lane。
    output logic [LANES-1:0]                smem_req_mask_o,
    output logic                            smem_valid_o,
    output logic                            smem_we_o,
    output logic [LANES-1:0][$clog2(SMEM_BYTES/4)-1:0] smem_addr_o,
    output logic [LANES-1:0][31:0]          smem_wdata_o,
    // global 请求：交给核里的 SK_coalescer
    input  logic                            gm_req_ready_i,
    output logic                            gm_req_start_o,
    output logic [WARP_W-1:0]               gm_req_wid_o,
    output logic                            gm_req_we_o,
    output logic [LANES-1:0][31:0]          gm_req_addr_o,
    output logic [LANES-1:0][31:0]          gm_store_data_o,
    output logic [LANES-1:0]                gm_req_mask_o,
    input  logic                            gm_done_i,
    input  logic                            gm_fault_i,
    // 性能事件
    output logic                            ev_lds_txn_o,
    output logic                            ev_sts_txn_o,
    output logic                            ev_lds_replay_o,
    output logic                            ev_sts_replay_o
);

    import SK_pkg::*;

    localparam int ADDR_W = $clog2((GMEM_BYTES > SMEM_BYTES) ? GMEM_BYTES : SMEM_BYTES);
    localparam int SM_W   = $clog2(SMEM_BYTES);

    // --- 请求槽和入口预检查 ---
    logic [WARPS-1:0]             valid_q, store_q;
    logic [WARPS-1:0][GPR_W-1:0]  rd_q;
    logic [WARPS-1:0][15:0]       pc_q;
    logic [WARPS-1:0][LANES-1:0]  mask_q;

    // 每个 warp 一行，两路各按自己的队首组合读。Vivado 2022.1 需要扁平的行宽
    // 才能推断 LUTRAM。复位只清有效位，空槽的数据不参与访存。
    typedef logic [LANES-1:0][ADDR_W-1:2] words_t;
    (* ram_style = "distributed" *) logic [LANES*(ADDR_W-2)-1:0] addr_q [WARPS];
    (* ram_style = "distributed" *) logic [LANES*32-1:0] wdata_q [WARPS];

    logic                      check_q, check_global_q;
    logic [WARP_W-1:0]         check_wid_q;
    logic [LANES-1:0][32:0]    check_addr_q;
    logic [LANES-1:0]          check_mask_q;
    logic [3:0]                check_code;

    assign busy_o = valid_q;
    always_ff @(posedge clk) begin
        if (!aresetn || flush_i) begin
            valid_q <= '0;
            check_q <= 1'b0;
        end else begin
            valid_q <= valid_q & ~done_o;
            check_q <= push_i;
            if (push_i) begin
                // 流水线无效时 warp 编号可能尚未初始化。
                valid_q[push_wid_i] <= 1'b1;
                check_wid_q         <= push_wid_i;
                check_global_q      <= push_global_i;
                check_mask_q        <= push_mask_i;
                check_addr_q        <= push_addr_i;
                store_q[push_wid_i] <= push_store_i;
                rd_q[push_wid_i]    <= push_rd_i;
                pc_q[push_wid_i]    <= push_pc_i;
            end
        end
    end

    always_ff @(posedge clk) begin
        if (push_i && push_store_i) wdata_q[push_wid_i] <= push_wdata_i;
    end

    // 保留加法的第 33 位检查上溢和负偏移。最低出错 lane 优先，该 lane 先查对齐。
    always_comb begin
        check_code = SK_STATUS_OK;
        for (int i = 0; i < LANES; i++) begin
            if (check_mask_q[i] && (check_code == SK_STATUS_OK)) begin
                if (check_addr_q[i][1:0] != '0)
                    check_code = SK_STATUS_UNALIGNED;
                else if (check_global_q && (check_addr_q[i] > 33'(GMEM_BYTES - 4)))
                    check_code = SK_STATUS_GMEM_OOB;
                else if (!check_global_q && (check_addr_q[i] > 33'(SMEM_BYTES - 4)))
                    check_code = SK_STATUS_SMEM_OOB;
            end
        end
    end

    // 在途 global 返回的错误优先于同拍的入口错误。寄存后由核统一 flush 和排空 AXI。
    assign fault_pc_o = pc_q[fault_wid_o];
    always_ff @(posedge clk) begin
        if (!aresetn || flush_i) begin
            fault_o      <= 1'b0;
            fault_code_o <= SK_STATUS_OK;
            fault_wid_o  <= '0;
        end else if (gm_fault_i || (check_q && (check_code != SK_STATUS_OK))) begin
            fault_o      <= 1'b1;
            fault_code_o <= gm_fault_i ? SK_STATUS_GMEM_OOB : check_code;
            fault_wid_o  <= gm_fault_i ? gm_wb_wid_i : check_wid_q;
        end
    end

    wire enqueue = check_q && (check_mask_q != '0) && (check_code == SK_STATUS_OK);
    words_t checked;
    for (genvar i = 0; i < LANES; i++) begin : g_checked
        assign checked[i] = check_addr_q[i][ADDR_W-1:2];
    end
    always_ff @(posedge clk) begin
        if (enqueue) begin
            mask_q[check_wid_q] <= check_mask_q;
            addr_q[check_wid_q] <= checked;
        end
    end

    // --- global 按 EX 顺序交给合并器。出队后请求槽仍然忙，直到带标签的响应完成 ---
    logic gm_valid;
    words_t gm_addr;
    SK_lsu_queue #(.WARPS(WARPS)) u_gm_queue (
        .clk, .aresetn, .flush_i,
        .push_i (enqueue && check_global_q),
        .wid_i  (check_wid_q),
        .pop_i  (gm_req_start_o),
        .valid_o(gm_valid),
        .wid_o  (gm_req_wid_o)
    );

    assign gm_req_start_o  = gm_valid && gm_req_ready_i && !flush_i;
    assign gm_req_we_o     = store_q[gm_req_wid_o];
    assign gm_req_mask_o   = mask_q[gm_req_wid_o];
    assign gm_addr         = addr_q[gm_req_wid_o];
    // 回来的可能是较早的缺失，也可能是另一 warp 的命中。按响应编号取源数据和 rd。
    assign gm_store_data_o = wdata_q[gm_wb_wid_i];
    assign gm_wb_addr_o    = rd_q[gm_wb_wid_i];
    for (genvar i = 0; i < LANES; i++) begin : g_global_addr
        assign gm_req_addr_o[i] = 32'(gm_addr[i]) << 2;
    end

    // --- shared 预处理，与检查并行。每个不同的字只留最高活跃 lane 作代表 ---
    // 同址写由代表给出数据，同址读在返回时还原所有接收者。只比较上三角。
    typedef logic [LANES-1:0][LANES-1:0] pairs_t;
    pairs_t same_bank, same_word;
    pairs_t [WARPS-1:0] bank_q, word_q;
    logic [LANES-1:0] representatives;
    always_comb begin
        same_bank = '0;
        same_word = '0;
        for (int i = 0; i < LANES; i++) begin
            for (int j = i + 1; j < LANES; j++) begin
                same_bank[i][j] = check_addr_q[i][BANK_W+1:2] == check_addr_q[j][BANK_W+1:2];
                same_word[i][j] = check_mask_q[i] && check_mask_q[j]
                                && (check_addr_q[i][SM_W-1:2] == check_addr_q[j][SM_W-1:2]);
            end
            representatives[i] = check_mask_q[i] && !(|same_word[i]);
        end
    end

    // --- 选轮。每个 bank 选剩下的最高代表，各 lane 并行判断，没有逐 lane 的优先链 ---
    words_t            sm_addr;
    logic              sm_valid, sm_last;
    logic [WARP_W-1:0] sm_wid;
    logic [WARPS-1:0][LANES-1:0] rem_q;
    logic [LANES-1:0]  winners, served, remaining;
    logic              advance, issue, store;
    logic              read_q, read_last_q, extra_q;
    logic [LANES-1:0]  read_mask_q;

    // 只有返回被挡住才停整条 shared 路，global 仍可独立推进。
    assign advance = !read_q || !sm_wb_stall_i;
    assign issue   = sm_valid && advance && !flush_i;
    assign store   = store_q[sm_wid];

    SK_lsu_queue #(.WARPS(WARPS)) u_sm_queue (
        .clk, .aresetn, .flush_i,
        .push_i (enqueue && !check_global_q),
        .wid_i  (check_wid_q),
        .pop_i  (issue && sm_last),
        .valid_o(sm_valid),
        .wid_o  (sm_wid)
    );

    always_comb begin
        for (int i = 0; i < LANES; i++)
            winners[i] = rem_q[sm_wid][i] && !(|(bank_q[sm_wid][i] & rem_q[sm_wid]));
        for (int i = 0; i < LANES; i++)
            served[i] = winners[i] || (|(word_q[sm_wid][i] & winners));
        remaining = rem_q[sm_wid] & ~winners;
        sm_last = (remaining == '0);
    end

    always_ff @(posedge clk) begin
        if (enqueue && !check_global_q) begin
            bank_q[check_wid_q] <= same_bank;
            word_q[check_wid_q] <= same_word;
            rem_q[check_wid_q]  <= representatives;
        end
        // 入队和续轮可同拍发生。单槽约束保证两个写入目标不同。
        if (issue && !sm_last) rem_q[sm_wid] <= remaining;
    end

    // --- 发往 SRAM 和同步读返回。最后一轮离开队首后，标签随流水前进，槽仍忙 ---
    assign smem_req_mask_o = winners;
    assign smem_valid_o    = issue;
    assign smem_we_o       = store;
    assign smem_wdata_o    = wdata_q[sm_wid];
    assign sm_addr         = addr_q[sm_wid];
    for (genvar i = 0; i < LANES; i++) begin : g_sm_addr
        assign smem_addr_o[i] = sm_addr[i][SM_W-1:2];
    end
    assign sm_wb_mask_o    = (read_q && advance && !flush_i) ? read_mask_q : '0;
    assign sm_wb_addr_o    = rd_q[sm_wb_wid_o];

    always_ff @(posedge clk) begin
        if (!aresetn || flush_i) begin
            read_q  <= 1'b0;
            extra_q <= 1'b0;
        end else if (advance) begin
            extra_q     <= sm_valid && !sm_last;
            read_q      <= sm_valid && !store;
            read_mask_q <= served;
            read_last_q <= sm_last;
            sm_wb_wid_o <= sm_wid;
        end
    end

    // 非末轮发出后，下一轮才算额外访问。停顿和被撤销的轮次都不计。
    assign ev_lds_replay_o = issue && !store && extra_q;
    assign ev_sts_replay_o = issue &&  store && extra_q;
    assign ev_sts_txn_o    = issue &&  store &&  sm_last;
    assign ev_lds_txn_o    = read_q && advance && read_last_q && !flush_i;

    // 四个来源可以同拍完成，必属不同 warp。空掩码也要清 scoreboard。
    always_comb begin
        done_o = '0;
        if (!flush_i) begin
            if (check_q && (check_mask_q == '0)) done_o[check_wid_q] = 1'b1;
            if (gm_done_i)    done_o[gm_wb_wid_i] = 1'b1;
            if (ev_sts_txn_o) done_o[sm_wid] = 1'b1;
            if (ev_lds_txn_o) done_o[sm_wb_wid_o] = 1'b1;
        end
    end
endmodule
