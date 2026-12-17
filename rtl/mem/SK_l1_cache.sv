//! 16 KiB 直接映射，64 B 行，写回、写分配。前端查表和返回端独立。
//! 读缺失和写分配都只排描述符。AXI 无 ID，按提交顺序把 R 配给 MSHR 队首。
//! 预约索引直到缓存内容确定。其它索引的命中可越过尚未返回的缺失。
//! 所有返回共用一个行寄存器，store 到此才从 LSU 请求槽按 beat 取数合并。
//! ENABLE=0 时只组装 / 拆分一笔 AXI 事务，不查缓存（M5 基线）。

`include "SK_config.vh"

module SK_l1_cache #(
    parameter int ENABLE = `SK_L1,
    parameter int SETS   = 256,
    parameter int META_W = 22,
    parameter int MSHRS  = `SK_L1_MSHRS,
    parameter int COUNT_W = $clog2(MSHRS + 1)
) (
    input  logic               clk,
    input  logic               aresetn,
    input  logic               clear_i,        // 新 block 清有效位
    input  logic               abort_i,        // 异常只撤销片上状态，AXI 独立排空
    input  logic               flush_i,        // 正常结束扫描脏行
    output logic               flush_busy_o,
    output logic               flush_done_o,
    output logic               flush_fault_o,
    output logic               busy_o,
    // 合并器请求与返回。返回的 beat 号是行内的绝对编号。
    input  logic               up_valid_i,
    output logic               up_ready_o,
    input  logic               up_we_i,
    input  logic [31:3]        up_addr_i,
    input  logic [2:0]         up_len_i,
    input  logic [META_W-1:0]  up_meta_i,
    output logic [META_W-1:0]  up_meta_o,
    output logic [2:0]         up_beat_o,
    input  logic [63:0]        up_wdata_i,
    input  logic [7:0]         up_wstrb_i,
    output logic               up_wbeat_taken_o,
    output logic               up_rvalid_o,
    output logic [63:0]        up_rdata_o,
    input  logic               up_rready_i,
    output logic               up_done_o,
    output logic               up_fault_o,
    // 下游单拍整行传输
    output logic               dn_valid_o,
    input  logic               dn_ready_i,
    output logic               dn_we_o,
    output logic [31:6]        dn_line_o,
    output logic [511:0]       dn_wdata_o,
    output logic [63:0]        dn_wstrb_o,
    input  logic               dn_rvalid_i,
    output logic               dn_rready_o,
    input  logic [511:0]       dn_rdata_i,
    input  logic               dn_rfault_i,
    input  logic               dn_wdone_i,
    input  logic               dn_wfault_i,
    // 性能事件
    output logic               ev_rd_hit_o,
    output logic               ev_rd_miss_o,
    output logic               ev_wr_hit_o,
    output logic               ev_wr_miss_o,
    output logic               ev_wb_o,
    output logic [COUNT_W-1:0] mshr_used_o,
    output logic               ev_mshr_full_o,
    output logic               ev_mshr_block_o,
    output logic               ev_set_block_o
);
    localparam int IDX_W = $clog2(SETS);
    localparam int TAG_W = 26 - IDX_W;
    localparam int PTR_W = MSHRS > 1 ? $clog2(MSHRS) : 1;

    typedef struct packed {
        logic [TAG_W-1:0] tag;
        logic [IDX_W-1:0] idx;
        logic [2:0] beat, last_beat;
        logic we;
        logic [META_W-1:0] meta;
    } request_t;

    typedef enum logic [2:0] {
        F_IDLE, F_LOOKUP, F_HIT, F_MISS, F_WRITE, F_ACK, F_SCAN
    } front_e;
    typedef enum logic [2:0] {
        R_IDLE, R_LOAD, R_STORE, R_COMMIT, R_ACK, R_FAULT
    } response_e;
    front_e front_q;
    response_e response_q;
    request_t req_q, rsp_q;

    // 缺失队列。入队和出队可以同拍，各项只存地址、类型和回写标签。
    request_t misses [MSHRS];
    logic [MSHRS-1:0] reserved_q;
    logic [PTR_W-1:0] head_q, tail_q;
    logic [COUNT_W-1:0] used_q;
    wire empty = (used_q == '0);
    wire full = (used_q == COUNT_W'(MSHRS));
    wire cancel = abort_i || (response_q == R_FAULT);
    wire allocate = dn_valid_o && dn_ready_i && !dn_we_o;
    wire fill = dn_rvalid_i && dn_rready_o;
    wire idle_rsp = (response_q == R_IDLE);

    function automatic logic [PTR_W-1:0] next_ptr(input logic [PTR_W-1:0] ptr);
        return (ptr == PTR_W'(MSHRS-1)) ? '0 : ptr + PTR_W'(1);
    endfunction

    always_ff @(posedge clk) begin
        if (!aresetn || clear_i || cancel) begin
            used_q     <= '0;
            reserved_q <= '0;
            head_q     <= '0;
            tail_q     <= '0;
        end else begin
            if (allocate) begin
                misses[tail_q] <= req_q;
                reserved_q[tail_q] <= 1'b1;
                tail_q <= next_ptr(tail_q);
            end
            if (fill) begin
                reserved_q[head_q] <= 1'b0;
                head_q <= next_ptr(head_q);
            end
            unique case ({allocate, fill})
                2'b10: used_q <= used_q + COUNT_W'(1);
                2'b01: used_q <= used_q - COUNT_W'(1);
                default: ;
            endcase
        end
    end

    // 同索引的请求必须等填充和 store 合并。前端接受请求后下一拍才查表，
    // 所以写 RAM 当拍（读填充首拍或 R_COMMIT）就可接收下一笔。返回槽还忙时，
    // 命中数据保持在 RAM 的同步读口，直到较老请求的最后一拍被接收。
    logic conflict;
    wire [IDX_W-1:0] incoming = up_addr_i[IDX_W+5:6];
    always_comb begin
        conflict = (response_q == R_STORE) && (rsp_q.idx == incoming);
        for (int i = 0; i < MSHRS; i++) begin
            if (reserved_q[i] && misses[i].idx == incoming) conflict = 1'b1;
        end
    end
    assign up_ready_o = (front_q == F_IDLE) && !cancel &&
                        (ENABLE != 0 ? (!up_valid_i || !conflict) : (empty && idle_rsp));
    assign busy_o = (front_q != F_IDLE) || !empty || !idle_rsp;

    // 查表读口只在 LOOKUP 或 SCAN 采样地址。之后可等任意拍，受阻时受害行不变。
    logic [SETS-1:0] valid_q, dirty_q;
    logic [TAG_W-1:0] tags [SETS];
    logic [IDX_W-1:0] scan_q;
    logic [TAG_W-1:0] victim_q;
    wire [IDX_W-1:0] idx = flush_busy_o ? scan_q : req_q.idx;
    wire last_set = (scan_q == IDX_W'(SETS - 1));
    wire lookup = (front_q == F_LOOKUP);
    wire hit = valid_q[idx] && (tags[idx] == req_q.tag);
    wire write_ack = (front_q == F_ACK) && dn_wdone_i;
    wire evict_fail = write_ack && dn_wfault_i && !flush_busy_o;
    logic [511:0] ram_line;
    logic [7:0][63:0] line_q;
    logic [7:0][7:0] strb_q;
    logic install_q;
    wire ram_we = (ENABLE != 0) && !cancel && (install_q || response_q == R_COMMIT);

    SK_dp_ram #(.WIDTH(512), .DEPTH(SETS)) u_line_ram (
        .clk, .we_i(ram_we), .strb_i('1), .waddr_i(rsp_q.idx), .wdata_i(line_q),
        .re_i(lookup || front_q == F_SCAN), .raddr_i(idx), .rdata_o(ram_line)
    );

    always_ff @(posedge clk) begin
        if (!aresetn || clear_i) begin
            valid_q <= '0;
            dirty_q <= '0;
        end else begin
            if (ram_we) begin
                valid_q[rsp_q.idx] <= 1'b1;
                dirty_q[rsp_q.idx] <= rsp_q.we;
                tags[rsp_q.idx] <= rsp_q.tag;
            end
            // 只有成功 B 响应才清脏位，写回前已经等空返回槽。
            if (write_ack && !dn_wfault_i) dirty_q[idx] <= 1'b0;
        end
        if (lookup || front_q == F_SCAN) victim_q <= tags[idx];
    end

    // 前端按请求顺序查表。命中可以越过其它索引的缺失，返回端同拍优先接 R。
    wire dispatch_hit = (front_q == F_HIT) && idle_rsp && !fill;
    always_ff @(posedge clk) begin
        if (!aresetn || clear_i || cancel) begin
            front_q <= F_IDLE;
            flush_busy_o <= 1'b0;
            flush_done_o <= 1'b0;
            flush_fault_o <= 1'b0;
        end else begin
            flush_done_o <= 1'b0;
            flush_fault_o <= 1'b0;
            unique case (front_q)
                F_IDLE: begin
                    if (up_valid_i && up_ready_o) begin
                        req_q.tag <= up_addr_i[31:IDX_W+6];
                        req_q.idx <= incoming;
                        req_q.beat <= up_addr_i[5:3];
                        req_q.last_beat <= up_addr_i[5:3] + up_len_i;
                        req_q.meta <= up_meta_i;
                        req_q.we <= up_we_i;
                        // 旁路写只组装带字节使能的数据，不先发读。
                        front_q <= (ENABLE != 0) ? F_LOOKUP : (up_we_i ? F_HIT : F_MISS);
                    end else if (flush_i) begin
                        scan_q <= '0;
                        flush_busy_o <= (ENABLE != 0);
                        flush_done_o <= (ENABLE == 0);
                        if (ENABLE != 0) front_q <= F_SCAN;
                    end
                end
                F_LOOKUP: begin
                    if (hit) front_q <= F_HIT;
                    else     front_q <= dirty_q[idx] ? F_WRITE : F_MISS;
                end
                F_HIT: if (dispatch_hit) front_q <= F_IDLE;
                F_MISS: if (allocate) front_q <= F_IDLE;
                F_WRITE: if (dn_valid_o && dn_ready_i) front_q <= F_ACK;
                F_ACK: if (dn_wdone_i) begin
                    if (!flush_busy_o) begin
                        front_q <= dn_wfault_i ? F_IDLE : F_MISS;
                    end else if (dn_wfault_i || last_set) begin
                        flush_busy_o <= 1'b0;
                        flush_done_o <= 1'b1;
                        flush_fault_o <= dn_wfault_i;
                        front_q <= F_IDLE;
                    end else begin
                        scan_q <= scan_q + IDX_W'(1);
                        front_q <= F_SCAN;
                    end
                end
                F_SCAN: begin
                    if (dirty_q[idx]) front_q <= F_WRITE;
                    else if (last_set) begin
                        flush_busy_o <= 1'b0;
                        flush_done_o <= 1'b1;
                        front_q <= F_IDLE;
                    end else scan_q <= scan_q + IDX_W'(1);
                end
                default: front_q <= F_IDLE;
            endcase
        end
    end

    // 写回与填充不交叉。即使 AW、W 不同拍握手，也等 B 成功才发替换读。
    wire bypass_write = (ENABLE == 0) && (response_q == R_COMMIT);
    wire writeback = (front_q == F_WRITE) && empty && idle_rsp;
    assign dn_valid_o = !cancel && (writeback || bypass_write || (front_q == F_MISS && !full));
    assign dn_we_o    = (front_q == F_WRITE) || bypass_write;
    assign dn_line_o  = bypass_write ? {rsp_q.tag, rsp_q.idx} :
                        (dn_we_o ? {victim_q, idx} : {req_q.tag, req_q.idx});
    assign dn_wdata_o = (ENABLE != 0) ? ram_line : line_q;
    assign dn_wstrb_o = (ENABLE != 0) ? '1 : strb_q;
    assign dn_rready_o = idle_rsp && !empty;

    // 返回端。整行只保存一次。读填充在首 beat 写 RAM，写分配等所有修改完成再写。
    wire [2:0] beat_q = rsp_q.beat;
    wire last_beat = (beat_q == rsp_q.last_beat);
    wire take_load = up_rvalid_o && up_rready_i;
    wire bypass_done = (response_q == R_ACK) && dn_wdone_i;
    assign up_meta_o = rsp_q.meta;
    assign up_beat_o = beat_q;
    assign up_wbeat_taken_o = (response_q == R_STORE);
    assign up_rvalid_o = (response_q == R_LOAD);
    assign up_rdata_o = line_q[beat_q];
    assign up_fault_o = (response_q == R_FAULT) || (bypass_done && dn_wfault_i);
    assign up_done_o  = up_fault_o || (take_load && last_beat) || bypass_done ||
                        ((ENABLE != 0) && (response_q == R_COMMIT));

    always_ff @(posedge clk) begin
        if (!aresetn || clear_i || cancel) begin
            response_q <= R_IDLE;
            install_q <= 1'b0;
        end else begin
            install_q <= 1'b0;
            unique case (response_q)
                R_IDLE: begin
                    if (evict_fail) begin
                        rsp_q <= req_q;
                        response_q <= R_FAULT;
                    end else if (fill) begin
                        rsp_q <= misses[head_q];
                        line_q <= dn_rdata_i;
                        install_q <= !dn_rfault_i && !misses[head_q].we;
                        if (dn_rfault_i) response_q <= R_FAULT;
                        else response_q <= misses[head_q].we ? R_STORE : R_LOAD;
                    end else if (dispatch_hit) begin
                        rsp_q <= req_q;
                        line_q <= (ENABLE != 0) ? ram_line : '0;
                        strb_q <= '0;
                        response_q <= req_q.we ? R_STORE : R_LOAD;
                    end
                end
                R_LOAD: if (take_load) begin
                    if (last_beat) response_q <= R_IDLE;
                    else rsp_q.beat <= beat_q + 3'd1;
                end
                R_STORE: begin
                    for (int b = 0; b < 8; b++) begin
                        if (up_wstrb_i[b]) line_q[beat_q][8*b +: 8] <= up_wdata_i[8*b +: 8];
                    end
                    strb_q[beat_q] <= up_wstrb_i;
                    if (last_beat) response_q <= R_COMMIT;
                    else rsp_q.beat <= beat_q + 3'd1;
                end
                R_COMMIT: begin
                    if (ENABLE != 0) response_q <= R_IDLE;
                    else if (dn_ready_i) response_q <= R_ACK;
                end
                R_ACK: if (dn_wdone_i) response_q <= R_IDLE;
                default: response_q <= R_IDLE;
            endcase
        end
    end

    assign ev_rd_hit_o  = lookup &&  hit && !req_q.we;
    assign ev_rd_miss_o = lookup && !hit && !req_q.we;
    assign ev_wr_hit_o  = lookup &&  hit &&  req_q.we;
    assign ev_wr_miss_o = lookup && !hit &&  req_q.we;
    assign ev_wb_o = writeback && dn_valid_o && dn_ready_i;
    assign mshr_used_o = (ENABLE != 0) ? used_q : '0;
    assign ev_mshr_full_o  = (ENABLE != 0) && full;
    assign ev_mshr_block_o = ev_mshr_full_o && (front_q == F_MISS);
    assign ev_set_block_o  = (ENABLE != 0) && (front_q == F_IDLE) && up_valid_i && conflict;

`ifdef VERILATOR
    always_ff @(posedge clk) begin
        if (aresetn && !clear_i && !cancel) begin
            assert ($countones(reserved_q) == int'(used_q));
            if (fill) assert (reserved_q[head_q]);
            if (allocate) assert (!reserved_q[tail_q]);
            if (flush_i) assert (!busy_o);
            if (front_q == F_ACK) assert (dirty_q[idx] && empty && idle_rsp);
            if (ram_we && lookup) assert (idx != rsp_q.idx);
        end
    end
`endif
endmodule
