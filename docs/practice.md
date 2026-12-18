# 工程手册

写 RTL、上板时看这份。设计参数和接口约定在 [design.md](design.md)。

## 1. RTL 编码规范

### 1.1 命名

| 对象 | 规则 | 例 |
|---|---|---|
| 模块 | `SK_<功能>`，文件名 = 模块名 | `SK_scoreboard.sv` |
| 接口信号 | `*_valid` / `*_ready` / `*_data` / `*_addr` | `req_valid` |
| 低有效 | `_n` 后缀 | `aresetn` |
| 寄存器 | `_q` 后缀（可选，但同一模块内保持一致） | `state_q` |
| 参数/宏 | `SK_` 前缀，全大写 | `SK_NUM_WARPS` |

### 1.2 时钟与复位

- 单时钟域。要跨域时先停下来想清楚，用异步 FIFO，不要随手打两拍。
- 同步复位，低有效（`aresetn`）。所有时序逻辑统一用 `if (!aresetn)` 分支。
- 复位树不要太大：只复位控制路径，数据通路的寄存器可以不复位（省面积、利于时序），
  但要保证"没有有效数据就不会被读"。

```systemverilog
always_ff @(posedge clk) begin
    if (!aresetn) begin
        state_q <= IDLE;
    end else begin
        state_q <= state_d;
    end
end
```

例如，执行级在复位时只清流水线有效位。空拍时 `push_wid_i` 可能为 X。
即使 `push_i=0`，把零左移一个未知的位数，结果在四态仿真中也会变成 X，
污染整个请求槽占用表。[LSU](../rtl/core/SK_lsu.sv) 只在 `if (push_i)` 内用
warp 编号置位。这样既能保留未复位的数据寄存器，又能让控制信号保持确定。
用 `make lsu-xsim` 复查[未初始化输入、停顿和四个 warp 同拍完成](../tb/tb_lsu_x.sv)。
这项测试需要 Vivado。常规 `make regress` 仍不依赖 Vivado。

### 1.3 握手（valid/ready）

统一采用 valid 不被 ready 阻塞的协议：

- `valid` 一旦拉起，必须保持到握手完成（`valid && ready`）。
- `valid && !ready` 时，下一拍必须保持 `valid` 和载荷稳定。握手后可以换成下一笔。
- 接收方可以在握手之前改变 `ready`。在上升沿双方都为 1，该笔传输即被接受。
  AXI 的 AW 和 W 分开计，二者都接受之后还要等 B 响应。AR 已经拉高但对方尚未接受时，
  即使核收到异常，也要把地址和 VALID 保持到握手。已发出的读全部接完 R 才能报告结束。
  [协议测试](../tb/tb_protocol.cpp)覆盖旧 R 报错时下一笔 AR 正在等 READY 的情况。
- 不允许组合路径穿透：`ready` 不能组合依赖下游的 `ready` 再回头影响本级的 `valid`
  （会形成组合环）。

接口归属原则：谁驱动接口，谁负责在自己的输出端打拍。下游消费方不许给别人的接口
再插一级寄存器，那会让数据和控制信号不同步。需要缓冲时，在拥有接口的那一级的
输出处插 `SK_elastic_buffer`。

### 1.4 组合逻辑

- 用 `always_comb`，所有分支必须赋值（否则综合出 latch）。
- 不用 `always @(*)` 加不完整赋值。
- 禁止组合环。跨模块组合路径要明确起点和终点，按布线后的时序报告决定是否再打拍。
- 三目运算符能表达清楚的，就用连续赋值 `assign`。

### 1.5 状态机

- 用三段式：状态寄存器 / 次态组合逻辑 / 输出逻辑。
- 状态用 `typedef enum logic [N:0] {…}`，不要用散落的 `parameter` 魔数。
- 每个状态都要考虑复位和非法状态的兜底（`default: state_d = IDLE;`）。

### 1.6 存储与 DSP

- **寄存器堆**　[SK_regfile](../rtl/core/SK_regfile.sv) 的每个线程使用一块
  32 字 × 32 位 LUTRAM。块开始只清 `written_q`，保留单地址同步写和四路组合读。
  如果给数据数组加全量复位，综合器可能把它展开成 FF 和选择器。改动后先跑
  `make regfile`，再用 `make impl` 查 `build/impl/5.000ns/4x4/` 下的报告。
  `route_hier.rpt` 的 `u_regfile` 行单列寄存器堆，`ram.rpt` 列出各份数据副本。
  全核的 LUTRAM 还包含 L1 标签和访存槽的地址、写数据。
  `operands.rpt` 看送到操作数寄存器的数据路径，
  `regfile_read.rpt` 只看其中经过分布式 RAM 输出的路径。`regfile_write.rpt` 查写入，
  留意终点是数据、地址、写使能还是有效位寄存器。全核最慢路径另查 `route_timing.rpt`。
- **硬存储块**　U250 上 shared memory 和 L1 数据阵列使用 BRAM，4096 × 32 位
  的 IMEM 推断为一个 URAM288。检查存储资源时同时看 `RAMB36` 和 `URAM`。
  取指时同时查 `fetch_addr.rpt`（核内到 IMEM 地址脚，排除主机装载）、
  `fetch_data.rpt`（IMEM 读出到下一组寄存器）、`fetch_oob.rpt`（PC 越界比较）。
  先找起点、终点和 setup 余量，再查全核最慢路径，避免把某条局部路径的余量当作全核余量。
- **共享内存**　每个 bank 有一个写口和一个同步读口。地址来自该 bank 本轮的代表
  lane。主机只在核空闲时借用端口装初态或读快照，读地址和 bank 编号也要同时采样。
  `lsu.rpt` 看进入 LSU 状态寄存器的路径，`smem_in.rpt` 和 `smem_out.rpt` 看
  BRAM 的输入和返回，`warp_wait.rpt` 看重发等待标志。把这四组路径和整核的
  `route_timing.rpt` 对照起来，见 [R5 验收记录](plan.md#r5-验收记录)。
- **L1**　[数据阵列](../rtl/mem/SK_l1_cache.sv)按 512 位整行组织，一个同步读口和一个写口。
  查标签和发 BRAM 读地址并行。受害行可直接交给 AXI 的写数据寄存器。读填充和命中都
  共用一个返回槽，只有合并器侧按 8 B 分拍处理。`l1_in.rpt` 和 `l1_out.rpt` 分别取
  终点和起点在 L1 内的最慢路径。用 `make impl IMPL_MSHRS=2` 重跑 2 项配置，
  在 `build/impl/5.000ns/mshr2/4x4/` 下核对余量和分层资源。

同步读写 RAM 的推断模板

```systemverilog
// 同步读 + 同步写，具体资源由综合工具选择
always_ff @(posedge clk) begin
    if (we) begin
        mem[addr_w] <= data_in;
    end
    rdata <= mem[addr_r];      // 独立的读端口，必须寄存输出
end
```

此模板在时钟沿采样读地址并更新读数据。再加一级寄存器会改变读延迟，需同步调整
请求的有效位和返回数据对应的 warp。实际映射查 `ram.rpt`。同一个
[同步读模板](../rtl/lib/SK_dp_ram.sv)用于 L1 数据阵列时推断为 BRAM，用于 IMEM 时为 URAM。
小容量、多组合读口的寄存器堆则单独推断成 LUTRAM。

乘法写成 `a * b` 后检查 DSP 的映射和上下游寄存器。R2 每个 lane 占 3 个 DSP。
在时序报告中，操作数寄存器可能已被吸收到 DSP 内，路径终点会显示成 DSP 的输入脚。

### 1.7 面积与时序意识

先查最慢路径两端的寄存器，再读 `Data Path Delay` 里的逻辑和布线延迟。逻辑占比高时
检查串行优先级判断、运算和选择能否并行。布线占比高时查看高扇出信号、数据副本和
拥塞区域。加流水级前先确定哪些控制信号和数据需要一起延迟，之后复测周期数和时序。

还要看有多少终点在同一组逻辑上超时。执行 `make impl IMPL_SHAPES=8x4` 后，
在 `build/impl/5.000ns/8x4/` 下启动 `vivado -mode tcl`。以下命令按每个终点取一条
最差建立路径，统计全部违例终点和寄存器堆 RAM 写使能终点。将第一个数与
`route_timing.rpt` 的 `Setup Failing Endpoints` 核对，避免路径数上限截断统计。

```tcl
open_checkpoint route.dcp
set bad [get_timing_paths -delay_type max -nworst 1 -max_paths 50000 -slack_lesser_than 0]
set ends [get_property ENDPOINT_PIN $bad]
puts [llength $ends]
puts [llength [lsearch -all -glob $ends */u_regfile/*/WE]]
```

[R2 的 8×4 结果](plan.md#r2-验收记录)分别为 3,061 和 2,272。这个计数以物理引脚为单位，
同一条写使能网络可能连接许多 RAM 引脚。

### 1.8 mask 单元的实现注意

- `M` 是每 warp 一个 N 位 FF 寄存器；保存的 mask 值放在 GPR 里（全 lane 同一副本），
  不要为 mask 单独做寄存器堆。谓词 `p0..p7` 是每 lane 1 位 FF。
- `.P`/`.PM` 类 mask 指令把谓词按 `p & M` 读（inactive lane 的旧谓词不会把 lane
  复活），之后是普通位运算——结果**不**再与 `M` 相干，要交集就显式把当前 `M` 当 `ra`。
  mask 指令是 warp 级操作，不受 `M` 门控。
- mask 指令是纯位运算（AND/ANDN/OR/NOT + 谓词组合），`rtl/core/SK_mask.sv` 是**纯组合**
  的：`M` 本身每 warp 一份存在核里，提交级才写回去，这样多 warp 共用一个组合逻辑。
- `M` 是写回和访存的统一门控：有效 lane = `M & @p`；mask 指令本身是 warp 级操作，
  不受 `M` 门控。mask 指令的 GPR 操作数要求全 lane 一致（`MSAVE` 广播出来的值天生
  满足），硬件只取 lane 0 的读数据、不做检查——一致性检查放在黄金模型里当断言。
- `M` 的写入者有 `MREST`（GPR -> `M`，汇编器用它重聚）、`MCLR.P`（`M &= ~p`，
  break/continue 的"跳过本轮剩余部分"）和 `.PM`（同拍写 `rd` 和 `M`，用旧 `M` 算）。
- 统一分支（`BRZ/BRNZ`/`JMP`）在执行级解析，读的是 lane 0 的 GPR。分支改写
  取指 PC 时该 warp 仍在忙，下一拍才可能发出后继指令。
- `BAR` 的完整 mask 由硬件在运行时检查：`M` 不等于完整 mask 就报 `BAR_INCOMPLETE`。
  v0.1 的汇编器不做静态检查（见 [plan.md](plan.md) 的 P0）。
- 调试时用只读扫描口选择 GPR、`M` 或谓词。`dbg_wid_i` 和 `dbg_lane_i` 选择线程。
  测试台和板上的主机都通过 `SK_ctrl` 的 AXI-Lite 接口读这个口。

### 1.9 多 warp 流水线的实现注意

先对照[五级流水图](design.md#7-流水线)看 W0。用 `make fetch` 生成
`build/fetch/warp4.csv`，第一条发射记作第 0 拍，PC 单位为指令字。比较
`warp1.csv` 与 `warp4.csv`，W0 的发射都在第 0、4、8 拍。单 warp 时中间三拍
无法发射，四个 warp 时依次由 W1、W2、W3 填入。CSV 只保留有效发射，空拍看相邻
`cycle` 的差。要看一条指令如何穿过流水线，可以重放同一个二进制。

```bash
make tb-trace
build/obj_core_trace/tb_core_trace --image build/bench/latency-20/alu/alu.bin \
    --bdim 16 --dump-issue build/fetch/trace.csv --dump-wave build/alu.fst
cmp build/fetch/warp4.csv build/fetch/trace.csv
```

- 第 0 拍看 `issue_valid / issue_wid / fetch_pc`。同一个上升沿，IMEM 采样
  `fetch_pc`，`f1` 保存请求标签。第 1 拍 `insn_f / pc_oob_f` 要配 `f1_pc_q / f1_wid_q`。
  此时调度器已选中 W1，直接拿当前的 `issue_wid` 会给 W0 的指令贴上 W1 的编号。
  第 2 拍看 `ifid_*_q`，第 3 拍看 `idex_*_q`，第 4 拍同时看 `exwb_*_q` 和下一次发射。
- [取指检查器](../tb/tb_fetch_checks.sv)在测试台中记录装载口写入的指令，按发射顺序
  独立延迟 PC 和 warp 编号，对照 IF/ID、ID/EX、提交编号和有效位。它按该 warp
  上次提交的下一 PC 检查后续译码。重发不会更新期望 PC，trap 后的下一拍必须清空
  流水。检查器依赖 RTL 给出的分支结果，分支语义另由黄金模型对拍。
- PC 的更新必须逐 warp 写：发射（+1）、重发（回退）、分支（跳目标）三件事各改各的
  warp，不能写成 `if (issue) … else if (replay) …`。写成全局 if/else 时，只要同一拍
  有别的 warp 发射，重发的 PC 回退就被吃掉，那条 warp 会静默跳过一条指令。
- 重发（replay）只丢 S3 那条指令、回退 PC，不动别的状态：所有写（寄存器、谓词、`M`、
  访存请求）都在 S4/S5，所以重发天生没有副作用。
- `BAR`/`EXIT` 保持 busy 到提交（S5），之后由调度器的 BAR / DONE 状态阻止发射。
  提前释放会让 warp 取到 `EXIT` 后面的 PC，可能误报 `PC_OOB`。
- 轮询扫描不能在"第一条没准备好的 warp"上停下：卡住的 warp 只应该被跳过，不能挡住它
  后面已经 ready 的 warp。P3 在这里踩过一次——顺手加停顿归因时把扫描写成了遇阻即停，
  4 warp 的 matmul 用例 IPC 从 0.72 掉到 0.65。
- 先看指令在 S3 需要哪一个值。旧 load 最后一组数据写回当拍，读它的指令仍会
  重发，只覆盖它的指令已经可以通过。对比 `make shapes` 生成的 `alias.s` 中两次写
  r8 和两次写 r9 的 `LDS`。第二条 `LDS r8,[r8]` 还要读 r8 作为地址。
  若把所有 `clear_i` 一律当成可以读，会从旧地址取数。
- 在共享内存入口看 `smem_valid`。只有它为 1 时，`smem_req_mask` 才选定这一轮
  的代表，`smem_we` 才区分读写。读结果下一拍用 `u_smem.read_bank_q` 选择 bank，
  不能再用实时地址。连续两拍不同 warp 访问不同 bank 时最容易看出这个问题。
- 看写口冲突要同时检查返回数据是否有效。共享侧用
  `u_lsu.read_q && sm_wb_stall`，全局侧用 `c2l_rvalid && !c2l_rready`。
  仅看 warp 编号相同容易误报空闲口。共享侧停顿时读数据、bank 映射和返回标签都应保持。
  [仿真检查器](../tb/tb_lsu_checks.sv)按进入 EX 的顺序检查队首，逐 lane 检查返回
  掩码、目标寄存器和实际写口，并在屏障放行时要求所有槽和 scoreboard 均为空。
- 取指越界（`PC_OOB`）在 S3 判：这条指令直接丢掉、报错，trap 记的是被取的那个地址
  （黄金模型也是"PC 不前进"这个语义）。

#### 1.9.1 用波形核对计数

先用一个 warp 练习。执行 `make wave CASE=cases/directed/perf_mask.toml`，
打开 `build/perf_mask.fst`，对照[带谓词的程序](../cases/directed/perf_mask.s)和
`build/wave/perf_mask/state.json`。在 `u_core.u_perf.retired_i` 为 1 的上升沿
采样 `lanes_i`。16 次退休依次读到 `4 4 4 4 / 2 2 2 2 / 4 4 2 0 / 0 0 2 4`，
合计 40。三条 `FMA` 各贡献 2、2、0 个 lane。最后两次访存被谓词全部屏蔽，
没有新共享请求。第 19 拍 PC 4 的 `STS` 进槽，第 21、22 拍依次写 lane 1 和 0。
第 22 拍 PC 5 的 `LDS` 正在译码，旧槽本拍可释放，所以第 23 拍顺利入槽。
第 26 拍 PC 6 的 `FMA` 要用读结果，发现依赖后重发。第 27 拍最后一个 lane 写回，
第 28 拍同一条 `FMA` 再次发射。全程只有一次重发，`17 = 16 + 1`。
核内共 `17 次发射 + 51 拍流水 + 1 拍等访存 + 1 拍无 RUN + 258 拍结束写回 = 328 拍`。

再看四个 warp 共用 LSU 的情况。执行下面的命令可复现 `make bench` 中
`mixed` 延迟 20 拍的那一行。`make wave` 的默认 AXI 额外延迟是 2 拍，
这里显式指定 20 拍。输出目录分开，避免覆盖基准的快照。

```bash
make tb-trace
cargo run --quiet --manifest-path tools/Cargo.toml --bin skein-case -- \
    --rtl-tb build/obj_core_trace/tb_core_trace --require-all --stats \
    --work-dir build/wave --wave build/mixed.fst --axi-latency 20 \
    cases/kernels/memory/mixed.toml
```

[程序](../cases/kernels/memory/mixed.s)让 W0、W2 从全局内存读，W1、W3 从共享内存读。
每次读完先更新地址，再用 `ADD r7,r7,r6` 累加刚读的值。PC 按指令字编号。
用上升沿前的信号值，第一次 `u_perf.run_i` 为 1 的上升沿记作第 0 拍。
`warp_busy` 和 `warp_wait` 均按 W3 到 W0 显示。发射看 `issue_valid / issue_wid / fetch_pc`，
重发看 `replay / ifid_wid_q / ifid_pc_q`。

| 拍 | 发射 | 译码重发 | busy | wait | 这一拍怎么看 |
|---:|---|---|---|---|---|
| 36 | W0 PC 9 | — | `1110` | `0000` | 第一条 `LDG` |
| 37 | W1 PC 15 | — | `1101` | `0000` | 独立的 `LDS` 紧随其后 |
| 41 | W1 PC 16 | — | `1101` | `0000` | W0 的 `gm_req_start` 拉高 |
| 43 | W3 PC 16 | — | `0111` | `0000` | W1 的第一条共享读已完成 |
| 44 | W0 PC 11 | — | `1110` | `0000` | W2 已进入合并器，W0 的缺失尚未返回 |
| 46 | W2 PC 11 | W0 PC 11 | `1011` | `0000` | W0 的 r6 未就绪。W2 同时发射，计一次发射 |
| 48 | — | W2 PC 11 | `1110` | `0001` | W0 已等待，三条 warp 在流水里，算 `stall_mixed` |
| 49 | W1 PC 18 | — | `1000` | `0101` | W0、W2 等访存，W1 继续循环 |
| 63 | W3 PC 16 | — | `0010` | `0101` | 仍在等 R，同时 W1 的第二次共享读完成 |
| 65 | W1 PC 17 | — | `1000` | `0101` | W3 的第二次共享读也在等 R 期间完成 |
| 67 | W3 PC 17 | — | `0010` | `0101` | W0 的 R 握手，下一拍可以装入该行 |
| 68 | — | — | `1010` | `0101` | W0 写第一组，W2 可以提交同索引请求 |
| 69 | W1 PC 18 | — | `1000` | `0101` | W0 最后一组数据写回，`gm_done` 拉高 |
| 70 | W0 PC 11 | — | `1010` | `0100` | W0 再次发射加法，W2 仍在等待 |

完整波形里，`warp_lsu_busy` 非零的 9,252 拍中有 4,396 拍同时发射。
`m_axi_rready_o && !m_axi_rvalid_i` 的 7,645 拍中有 3,643 拍同时发射，
在整个等待窗口中完成了 328 次共享读。W0、W2 的首地址相差 16 KiB，落在相同的
L1 索引。合并器虽然早早接收了 W2，仍要等 W0 装入再查表。这个例子里
`mshr_peak=2`，但 `axi_rd_peak=1`，要看外部握手才能判断并发度。

#### 1.9.2 两条 warp 怎样共用写口

运行 `make lsu`，打开 `build/lsu/lsu_overlap-20.csv`。每行对应一个 `S_RUN` 周期。
事件列记录 warp 编号，`-1` 表示本拍没有该事件。`done` 是按 warp 置位的十进制掩码，
`r_wait` 和 `release` 是布尔值。这里的 `done` 指请求完成，与主机读到的整核完成不同。

[程序](../cases/directed/lsu_overlap.s)让 W0 读一条未命中的全局缓存行，W1 执行三次
四路冲突的共享读。两个 warp 各自做独立加法，最后在同一个 `BAR` 会合。
可用同一个镜像把 CSV 和波形上的写口对起来。

```bash
make lsu tb-trace
dir=build/lsu/lsu_overlap
build/obj_core_trace/tb_core_trace --image "$dir/lsu_overlap.bin" --bdim 8 \
    --gmem-init 0 "$dir/lsu_overlap.gmem.0.bin" --smem-init 0 "$dir/lsu_overlap.smem.1.bin" \
    --axi-rd-latency 20 --axi-wr-latency 20 --dump-lsu build/lsu/check.csv \
    --dump-wave build/lsu/overlap.fst
cmp build/lsu/check.csv build/lsu/lsu_overlap-20.csv
```

| 读延迟 | 拍 | 应看到的信号 | 为什么要查 |
|---:|---:|---|---|
| 20 | 26、27–46 | AR 握手，随后 `r_wait=1`，其中 31、39 拍都有 `sm_wb=1, done=2` | W1 已完成两次读 |
| 20 | 29 | `commit=1, sm_hold=1, sm_issue=-1, sm_wb=-1` | W1 的加法先写，暂停下一轮，不能覆盖正在等的读数据 |
| 20 | 30 | `sm_wb=1, sm_issue=1` | 补写 lane 1 的结果，同时给 lane 0 发地址 |
| 20 | 47、48、49 | R 与第三次共享读同拍完成，随后 W0 写回两组 | 握手当拍 `r_wait=0`，此时 W0 还未释放请求槽 |
| 20 | 52、54、55 | W1 到屏障、W0 到屏障、放行 | 等最后一个 warp 到达再放行 |
| 80 | 31、39、47 | 三次共享读完成时均有 `r_wait=1` | W1 到屏障时 W0 仍在等 R |
| 0 | 28、29 | W0 的 `commit` 和 `gm_hold` 同拍，下一拍 `gm_wb=0` | 全局返回也会遇到写口冲突 |
| 2 | 31 | `gm_wb=0, sm_wb=1, done=3` | 两组 GPR 同拍写，两个请求同时完成 |

其他延迟看 `lsu_overlap-<延迟>.csv`。改变延迟是为了改变返回相对提交的相位。
[自动测试](../tb/test_lsu.py)检查事件关系和逐 lane 的数值，绝对拍号可随流水改变。

#### 1.9.3 怎样量出真实在途数

运行 `make mshr`，对照 `build/mshr/{1,2,4}/lines.csv`。三个模型用同一份
[独立行向量加](../cases/kernels/vecadd/lines.s)镜像，AXI 读写额外延迟均为 80 拍。
看第一轮 A 的四条读。表中拍号以第一个 `S_RUN` 上升沿为 0。

| 4 项时的事件 | W0 | W1 | W2 | W3 |
|---|---:|---:|---:|---:|
| 合并器接收 `gm_start` | 57 | 60 | 63 | 66 |
| L1 接收 `group_wid` | 59 | 62 | 65 | 68 |
| 行首字节地址 `addr` | 4096 | 4160 | 4224 | 4288 |
| 分配 MSHR 的上升沿（AR 前一拍） | 61 | 64 | 67 | 70 |
| AR 握手 `ar=1` | 62 | 65 | 68 | 71 |
| R 握手 `r=1` | 143 | 146 | 149 | 152 |
| 写回 `gm_wb` | 144、145 | 147、148 | 150、151 | 153、154 |

`mshr` 和 `pending` 取握手前的值。第 62 拍读到 `mshr=1, pending=0`，
AR 握手后，第 63 拍才读到 `pending=1`。第 72 拍读到 `pending=4`，
第 143 拍仍是 4，第 144 拍变成 3。每个 warp 的 4 个 lane 各占一个字，
只需要两个 8 B beat。末拍同时有 `gm_done`，此刻才释放 LSU 槽。

换成 1 项，四个 AR 分别在 62、145、228、311 拍握手。换成 2 项则在
62、65、145、148 拍握手。查看 `mshr_block` 能找到因为满而发不出的缺失。
`set_block` 则表示索引被占用，增加缺失项无法解除这种等待。

同目录的 `lines-r80-w0.csv` 和 `lines-r0-w80.csv` 分别只增加读、写延迟。
CSV 仅记录 `S_RUN`，收尾写回要看 JSON 的 `flush_cycles` 和 `cycles`。
[检查脚本](../tb/test_mshr.py)会从 CSV 重算在途数和等待，核对所有 1,024 个输出，
再将对照写入 `build/mshr/report.md`。

### 1.10 禁止事项速查

| 禁止 | 替代 |
|---|---|
| latch（不完整 if/case） | `always_comb` 全赋值 |
| 异步复位 | 同步复位 |
| 未核实时序的跨模块组合路径 | 明确寄存器边界，检查布线后余量 |
| `#delay` 等仿真专用语法 | testbench 里用，RTL 里禁用 |
| 同一信号多驱动 | 单一驱动源 |
| 用 `integer` 做可综合循环变量 | `genvar` / `for` + 常量边界 |
| 手写魔数位宽（`data[31:8]`） | 用 `$bits` / 参数化宽度 |

## 2. U250 上板

### 2.1 打包

手写 RTL kernel 的打包走 Vivado 的 `package_xo` 流程（RTL Kernel Wizard 背后
那套），**不是**把 `.sv` 丢给 `v++ -c`——那条路会把文件当 HLS 源码，报
`Cannot find any design unit to elaborate`。脚本都在 `syn/u250/`：

```bash
# 复用 P6 的 CU、DDR 和频率配置
./syn/u250/build_xo.sh
(cd build/u250 && sha256sum -c SK_afu.xo.sha256)
KERNEL_FREQ=150 ./syn/u250/build_xclbin_alt.sh build/u250_150 syn/u250/link_slr2.cfg

# 只验证精简版能否经过 system_link，无需等待布局布线
./syn/u250/build_xo_lean.sh
XO=build/u250_lean/SK_afu.xo FOREGROUND=1 KERNEL_FREQ=150 \
    ./syn/u250/build_xclbin_alt.sh build/lean_check syn/u250/link_slr2.cfg --to_step system_link
```

打包脚本在独立目录生成容器，用 `unzip` 和 `cmp` 比较包内全部 RTL 和头文件，
成功后更新 `SK_afu.xo` 与 `SK_afu.xo.sha256`。每次压缩包的时间戳可能不同。
`build_xclbin_alt.sh` 默认使用 `build/u250/SK_afu.xo`，支持通过 `XO` 指定其他输入。
`build_xclbin.sh` 默认先重新打包再用 `link.cfg` 链接，显式给出 `XO` 时直接复用。
两者都在输出目录保留 `inputs/<SHA-256>/SK_afu.xo` 快照，实际传给 `v++` 的路径、
来源和哈希写到 `link.log` 开头。不同并发链接使用不同输出目录。
默认后台执行，`FOREGROUND=1` 能直接拿到链接的退出码。`--to_step system_link`
只验证前段链接，不生成可上板的镜像。

以下问题会影响 Vitis 链接。

1. `kernel.xml` 里每个 `m_axi` 端口至少要有一个 `addressQualifier="1"` 的指针参数
   映射上去，否则链接第一步报 *port is not mapped from any kernel argument*；
   我们的 `gmem_base` 就是那个指针（主机仍用 `write_register` 写它）。
2. `kernel.xml` 的 `vlnv` 必须和 IP 的 vendor:library:name:version 一致
   （脚本用 `-vendor skein.com -library kernel -name SK_afu -version 1.0`）。
3. 登录 profile 里设了 `XILINX_XRT`，链接前要 `env -u XILINX_XRT v++ -l ...`。
4. 脚本的默认请求频率为 200 MHz。P6 完成布线并通过板测的配置使用
   `KERNEL_FREQ=150`，新版本仍需看完整时序报告。
5. IP 要显式关联时钟（`ipx::associate_bus_interfaces -busif … -clock ap_clk`），
   [打包脚本](../syn/u250/package_xo.tcl)从待打包的 `SK_config.vh` 读取
   `SK_L1` 和 `SK_L1_MSHRS`。`m_axi_gmem` 的 `MAX_BURST_LENGTH` 与
   `NUM_WRITE_OUTSTANDING` 都是 1，`NUM_READ_OUTSTANDING` 在 full 默认是 4，
   lean 是 1。`build_xo.sh` 会打开生成的 `.xo` 核对 `component.xml` 中的参数。

### 2.2 目标机准备

```bash
# 1) 装 XRT
sudo apt install ./xrt_202220.2.14.354_22.04-amd64-xrt.deb
source /opt/xilinx/xrt/setup.sh

# 2) 装 shell / 固件（首次或换版本时）
cd deploy && sudo apt install ./xilinx-*.deb
sudo xbmgmt program --base -d <BDF> \
     --image /lib/firmware/xilinx/f8dac62e49d9b0aae9fc6f260d9d0dfb
sudo reboot

# 3) 确认（新版 XRT 里 xbutil 改叫 xrt-smi）
sudo xrt-smi examine    # Device Ready 应为 Yes，Shell 是 ..._shell_4_1
```

先按当前用户的设备权限运行。R7 板卡机的 XRT 2.21.75 使用 `/usr/bin/xrt-smi` 和
系统动态库，当前用户可访问 U250 的 render 节点。这里不需要加载另一套
`/opt/xilinx/xrt/setup.sh`，混用会让 `xrt-smi` 到错误目录找 `libxrt_core.so.2`。
编译主机程序前先装 `uuid-dev`（XRT 头文件依赖 `uuid/uuid.h`）。

### 2.3 主机程序

主机程序在 `sw/runtime/skein_run.cpp`（XRT 原生 API）。要点是**不通过 `krnl(...)`
传参**，全部走 `s_axi_control` 的寄存器（`write_register`/`read_register`，在
XRT 2.21 里标了 deprecated 但仍然是那条 AXI-Lite 通路）：IMEM 镜像、参数、
`GMEM_BASE`（BO 的设备地址，写 0x30/0x34）、`CTRL.start`，然后轮询 `CTRL.done`。
核里的指针是 32 位偏移，AXI 地址由 master 加上 `GMEM_BASE`——BO 的地址可能
超过 4 GB，所以不能把 BO 地址直接当 kernel 里的指针用。

```cpp
xrt::device device(0);
auto uuid = device.load_xclbin("skein.xclbin");
xrt::kernel krnl(device, uuid, "SK_afu", xrt::kernel::cu_access_mode::exclusive);

// 一块 BO 装下 A/B/C，gmem_base 在 kernel.xml 中的参数 id 为 8
xrt::bo bo(device, 1 << 20, krnl.group_id(8));
uint64_t base = bo.address();
// 写 IMEM 镜像（ADDR → WDATA → WE=1 每个字一次）、写参数，再写 GMEM_BASE
krnl.write_register(0x030, (uint32_t)base);
krnl.write_register(0x034, (uint32_t)(base >> 32));
krnl.write_register(0x000, 1);                  // CTRL.start
while (!(krnl.read_register(0x000) & 2)) {}     // 轮询 done
```

主机读 `SHAPE` 后检查 `--bdim` 是否为整 warp 且不超过容量。内置负载没有按
`BID` 分工，只接受 `--grid 1`。IMEM 镜像需为 1–4,096 个小端指令字。
主机预先计算 CPU 参考，每次启动前填充输出区，下载后逐项比对。下面从仓库根目录编译并
检查 8 线程的 64×64 矩阵乘，编译机和板卡机分开时还需复制汇编所得的镜像。

```bash
make asm SRC=cases/bench/sgemm64/sgemm64.s
./sw/runtime/build.sh
sudo sw/runtime/skein_run --xclbin build/u250_150/skein.xclbin \
    --image build/sgemm64.bin --workload sgemm64 --bdim 8
```

用 `--stats` 可在 `done` 后读出[性能计数器](design.md#13-性能计数器)。
缺少 R3 扩展计数的镜像会报错。R3–R5 镜像没有 `0x60–0x67` 这 8 个地址，
从旧镜像读出的零不能用来判断并发。测在途数需用 R6 的 RTL 和主机程序。若要换成
`make bench` 生成的 `build/bench/latency-20/rowmajor/rowmajor.bin`，
仍用 `--workload sgemm64`，将 `--bdim` 设为 16。目录里的 20 只用于 RTL 测试台，
板上等待取决于平台。四个分块版本把线程数编入了程序。`bench` 下用 16 线程，
`bench-4x8`、`bench-8x4` 下按目录名取 16 或 32 线程，不能沿用上例的 8 线程。

### 2.4 板卡限制与 SLR/DDR 映射

- `--connectivity.slr` 指定 CU 的区域，`--connectivity.sp` 选择数据通道。
  P6 镜像的 `device_topology` 把 `DDR[0..3]` 分别标为 SLR0–3。
  `link_slr2.cfg` 指定 CU 在 SLR2、数据走 `DDR[1]`。只看配置不能断定路径局限在
  同一区域，实际跨区连线需查带平台的布线报告，见[R7.2 的路径实例](plan.md#r72-同频链接与跨区路径)。
- P6.3 把 CU 钉在 SLR0 时，那里已有 XDMA、互连和时钟逻辑，512 位 AXI 布线出现
  6 级拥塞。换形状、bank 或平台版本后，用实际布线结果重新检查热点。
- 板上有 16 GB × 4 个 bank（bank3 报成 MEM_DRAM）+ 4 × 128 KB PLRAM，v0.1 只用其中
  一个 bank。主机把 BO 地址写进 `GMEM_BASE`（0x30/0x34）告诉核，所以换 bank 不用改
  RTL。BO 由 XRT 按 kernel 的 `sp` 映射分配。此平台 bank1 的起点为
  `0x5000000000`，bank2 为 `0x6000000000`，每次以 `bo.address()` 为准。
- 该平台的 `platforminfo` 给出用户可用预算 1,488,120 LUT、10,634 DSP。其中 SLR2 有
  419,160 LUT、838,320 FF、660 个 BRAM 和 2,994 个 DSP。预算还受预留区域和禁止放置
  的站点影响。实际静态逻辑用量查完整链接的 `impl_1_full_util_routed.rpt` 的 `Fixed` 列。
  估算在一个 SLR 里还能放几个核时，先扣掉该区互连和内存子系统占用，再看局部拥塞。

### 2.5 上板调试顺序

1. `xbutil examine`：平台和 shell 版本对不对。
2. `xbutil validate`：卡本身是否健康（跑官方带宽/校验测试）。
3. 加载 xclbin 是否成功（`load_xclbin` 抛异常大多是 shell 版本不匹配）。
4. 控制寄存器能否读写（读回 `CTRL` 的 `ap_idle` 位）。
5. IMEM 装载和入口 PC 是否正确（先跑一个只做 `EXIT` 的空 kernel）。
6. 小规模数据与仿真 dump 逐字节比对。
7. 放大规模，记录实际频率与带宽。

### 2.6 让卡跑在 xdma shell 上（DFX-2RP 的 shell 分区编程）

这个平台是 **DFX-2RP**：flash 里是 **base 平台**（`xilinx_u250_gen3x16_base_4`，
逻辑 UUID `F8DAC62E…`、接口 UUID `807a580e…`），它只提供 PCIe + ICAP；核要的
**xdma shell**（`xilinx_u250_gen3x16_xdma_shell_4_1`，接口 UUID `a8880c23…`）是
运行时编进 RP 分区的。两者不匹配时 xocl 直接拒收（Xilinx 自带的
`xdma-shell/test/verify.xclbin` 也一样，所以不是我们 xclbin 的问题）：

```
xocl_fdt_check_uuids: Can not find uuid a8880c2311a2a42b5fb76899d385acee
xocl_read_axlf_helper: interface uuids do not match   →  err -22
```

**能用的办法**（XRT 2.21 不会自动下载 shell；`xbmgmt program --base shell --image=
<shell xsabin>` 走的是写 flash，要 MCS 镜像，包装里没有）——直接走驱动的 ICAP
字符设备 + `rp_program`（语义见 `driver/xocl/subdev/icap.c` 的 `icap_write_rp` 和
`driver/xocl/mgmtpf/mgmt-sysfs.c` 的 `rp_program_store`）：

```bash
# 1) 把 shell 的 xsabin 暂存给驱动（它会解析 axlf、存下 bit + SC 固件）
sudo sh -c 'cat /lib/firmware/xilinx/a8880c2311a2a42b5fb76899d385acee/partition.xsabin \
            > /dev/xfpga/icap.m256.0'
# 2) 请求编程 RP：1 = 从暂存的镜像装 shell，2 = 走「重编 shell」的完整流程
echo 1 | sudo tee /sys/class/xrt_mgmt/xclmgmt256/device/rp_program
# 3) 确认（约 20–40 秒后）
sudo xrt-smi examine -r platform | grep -E "XSA Name|Logic UUID"
# 期望：xilinx_u250_gen3x16_xdma_shell_4_1 / 12C8FAFB-0632-499D-B1C0-C6676271B8A6
```

注意：

- **shell 是易失的**：`rmmod/modprobe xclmgmt`、host 重启、`xbmgmt program --boot …`
  都会让卡回到 flash 里的 base 平台，要重新做上面三步（每次约 1 分钟）。
- `rp_program` 在**没暂存镜像**时写 1 会失败（`Invalid reprogram request`）并且把标志
  卡在 REQ（之后写 1 报 EBUSY）——重载一次 xclmgmt 清状态、先暂存再写 1 即可。
- 装 shell 时驱动会等 MIG 校准（10 秒）并可能报 `program prp failed -62`（ETIMEDOUT）；
  这个时候 shell 其实**已经装进去了**（platform 显示 xdma shell），DDR 也能用
  （`xrt-smi examine -r memory` 能列出 bank0–3 的温度就是证明）。别急着重来。
- 上板前先看 `xrt-smi examine -r platform` 的 `XSA Name`：是 base 就先把 shell 装上。

### 2.7 主机程序（XRT 原生 API）的两个坑

写 `skein_run` 时踩到、并且和 `kernel.xml` 的写法直接相关的两条：

1. **BO 要按连 m_axi 的那个参数分配**。我们的 `kernel.xml` 里指针参数
   `gmem_base` 的 id 是 **8**（0..7 都是标量寄存器参数），所以必须
   `kernel.group_id(8)`；写成 `group_id(0)` 时 XRT 会拿标量参数的内存组，去分配
   host/userptr BO，报 `failed to allocate userptr bo: Operation not permitted`。
2. **`read_register`/`write_register` 要 CU 独占访问**：`xrt::kernel` 默认是 shared，
   XRT 2.21 下会抛 `Cannot read or write kernel with shared access`；构造时传
   `xrt::kernel::cu_access_mode::exclusive`。

### 2.8 单核选型与复测

[实验结果和取舍](plan.md#r7-单核选型与上板)按 lane × warp 记形状。下面以一个形状为例，
换形状时把 `shape` 改成 `4x4`、`4x8` 或 `8x4`。完整平台链接耗时较长，两个 bank 共用
同一个已校验的 `.xo`。保留 `--save-temps`，用于检查实际的互连和布线路径。

**编译机**　先准备 Vitis / Vivado 2022.1 及 `xilinx_u250_gen3x16_xdma_4_1_202210_1`。
若平台装在别处，设置 `PLATFORM` 为对应的 `.xpfm` 绝对路径。以下用 Bash 从仓库根目录执行。

```bash
unset XILINX_XRT
set -euo pipefail
shape=8x4
base="$PWD/build/u250-r7"
./syn/u250/build_xo.sh "$base/$shape" --shape "$shape"
export XO="$base/$shape/SK_afu.xo" FOREGROUND=1 KERNEL_FREQ=150
for bank in 1 2; do
    out="$base/$shape-d$bank"
    cfg=syn/u250/link_slr2.cfg
    if [[ $bank == 2 ]]; then cfg=syn/u250/link_slr2_ddr2.cfg; fi
    ./syn/u250/build_xclbin_alt.sh "$out" "$cfg" --save-temps \
        --vivado.synth.jobs 3 --vivado.impl.jobs 1
    python3 syn/u250/check_link.py "$out"
done
```

[链接检查](../syn/u250/check_link.py)从真实镜像的 `CONNECTIVITY` 沿参数 8 找
`IP_LAYOUT` 中的 CU 和 `MEM_TOPOLOGY` 中的 bank，再用 `SYSTEM_METADATA` 核对平台
拓扑、CU 的时钟编号和频率。检查器会比较工程导入的 RTL 与 `.xo` 内的文件，检查
`ulp.bd` 中的数据段和时钟，并确认镜像的 `BITSTREAM` 与 `_x/link/int/partial.bit`
逐字节一致。它读取 v++ 在 `_x/reports/link/imp/` 导出的全设计时序和资源报告，
再用 [Vivado 脚本](../syn/u250/report_link.tcl)
打开同一实现目录下的布线检查点。若有多个检查点，使用 `--checkpoint` 指定最终
实现对应的 `*_routed.dcp`。在 `audit/` 下查看以下文件。

| 文件 | 用它回答的问题 |
|---|---|
| `placement.txt`、`cu.rpt`、`memory.rpt`、`region.rpt` | CU 放在哪，分别用了多少资源？用户分区统计包含核和内存子系统。 |
| `hdpr5.rpt` | 可重配置区域是否只使用允许的资源类型？Vitis 2022.1 的 `_vpl_pre_place.tcl` 会调低这条规则的严重级别。复核会话恢复默认级别，要求零违例。 |
| `timing.rpt`、`bus_skew.rpt`、`paths.tsv`、`route.rpt` | 全设计是否满足建立、保持、脉宽和总线偏斜约束？最慢路径两端是什么时钟，在哪个 SLR？可布线的网是否全部布完？ |
| `slr.rpt`、`congestion.rpt` | 各边界的 SLL 用量、布局结束和布线开始时的拥塞窗口分别是多少？ |
| `crossings.tsv`、`crossing.rpt`、`memory_or_cu.rpt`、`s01.rpt` | 哪条信号跨区？它的物理驱动、负载和时序路径在哪里？各组有跨区负载时才会生成对应的时序报告。 |
| `manifest.json` | 哪个 `.xo`、BD、DCP、部分位流和 `.xclbin` 对应本次结果？文件中保留 SHA-256、UUID、实际频率、bank、资源和时序。 |

**单独打开检查点时的板卡定义**　v++ 在工程里设置了 `board_part_repo_paths`。
另起 Vivado 进程只打开 DCP 时不会继承它，可能出现 `Board 49-67`，找不到
`xilinx.com:au250:part0:1.4`。检查器会在打开 DCP 前将本次链接的
`_x/link/vivado/vpl/.local/hw_platform/board` 加入当前进程的 `board.repoPaths`。
只搬运工程的一部分时也保留这个隐藏目录。可把其中的 `board_files/board.xml` 和
平台 `hw/hw.xsa` 内的 `board/board_files/board.xml` 按 SHA-256 比对。

`crossings.tsv` 只计有放置原语作为驱动和负载的信号。先按 `PARENT` 合并层次分段，
再按源和目的的 `SLR_INDEX` 取每张网、每个目的区的一对引脚。全局时钟、固定 shell
边界、未放置的黑盒引脚和穿越多道边界的连接都会使该口径与 `slr.rpt` 的物理 SLL 数有差异。
一张网可以同时有本地和跨区负载。时序分析用所有跨区负载的输入引脚做 `-through` 筛选，
避免查到这张网上留在本地的分支。用内存子系统的 BD 确认 SmartConnect 的 S00 接主机，
S01 接 CU。`s01.rpt` 只查跨区驱动或负载接到 S01 内部级的路径，不含纯主机路径和
共用输出级内部的路径。拥塞级别描述的是某个阶段的窗口，最终有无未布通的网看 `route.rpt`。

**时序检查覆盖到哪里**　`check_link.py` 核对 v++ 导出的完整设计时序和重新打开 DCP
后的三项最差余量，检查 `no_clock` 和 `unconstrained_internal_endpoints` 在报告目录、
正文中都为零。外部端口要另查 `timing.rpt` 的 `no_input_delay` 和 `no_output_delay`。
对相同平台的 `hw_bb_locked.dcp` 运行以下 Vivado 命令，逐个比较名字。

```tcl
open_checkpoint hw_bb_locked.dcp
check_timing -verbose -file locked_checks.rpt
```

R7 的锁定设计有 10 个输入和 8 个输出未指定外部延迟，包括平台管理、PCIe 复位、
QSFP 控制、UART 等端口。DDR[1] 与它一致，DDR[2] 多一个输出 `io_ddr4_02_reset_n`，
由 DDR 控制器 PHY 的复位输出缓冲驱动。记录中保留这些提示。内部时序收敛和真机校验
各有其适用范围，不能据此保证这些外部引脚在任意板级条件下都满足时序。

**测试程序**　用同一提交在有 Verilator 和 Cargo 的机器上执行 `make -j3 board-check`。
它会跑 `make bench-shapes` 和 `make bench-layout`，再用 RTL 计数和人为错误测试检查器。若需跨机器复测，
将以下文件按相同的相对路径复制到板卡机。无需把整个 Vivado 工程复制过去。

- `sw/runtime/` 中的源码和构建脚本、[board_bench.py](../sw/tests/board_bench.py)。
- `build/bench-shapes/report.csv` 和 `build/bench/latency-20/<程序>/<程序>.bin`。
  4×8 和 8×4 使用 `build/bench-<形状>/{16,32}/latency-20/` 下的对应文件。
- 每个链接目录下的 `skein.xclbin` 和 `audit/manifest.json`。

**板卡机**　以下脚本针对单张 U250、XRT 2.21 的 `xrt-smi` JSON 格式。先确认设备
空闲、`XSA Name` 为 `xilinx_u250_gen3x16_xdma_shell_4_1`。若仍是 base，见 §2.6。
每次选一个新的板测输出目录，保留原始样本。

```bash
xrt-smi examine -r platform
./sw/runtime/build.sh
shape=8x4
for bank in 1 2; do
    python3 sw/tests/board_bench.py "build/u250-r7/$shape-d$bank" build \
        "build/board-r7/$shape-d$bank" --warmup 5 --repeat 51 || exit 1
done
```

脚本先核对时序与 SHA-256，做寄存器读写 smoke，然后运行三种向量加和五版整数矩阵乘。
有预热时，矩阵乘启用 `--random-first`。第一次预热使用与 [RTL 对拍](../cases/bench/sgemm64/variants.py)
一致的随机 A、B，种子为 1729 和 13007。逐项验证后在同一个 BO 内切回标准输入，
再做剩余预热和正式计时。这样可以检查标准输入的短周期重复可能掩盖的寻址错误，
也能暴露换输入后沿用上次数据的问题。指定 `--warmup 0` 会跳过随机检查。
每次读回实际 SHAPE、设备地址、程序工作量和计数，检查与 RTL 一致的退休数、有效 lane、
乘加数、共享内存轮次等。允许真机的等待和重发数变化。最后核对 XRT 的镜像 UUID、
`DATA_CLK`、DDR 地址范围和整个实验的 DMA 字节增量，预热也计入字节量。其他进程在同一张
卡上同时传输会污染这个对照。`run.json` 记录输入、主机程序和输出摘要，`summary.csv`
给出各列中位数与周期、端到端时间的 P10、P90，逐次记录在 `<线程数>-<程序>.csv`。

**多轮对照**　分别测试三个形状和两个 bank，每轮更换执行顺序以减少先后次序的影响。
给每轮建一个独立目录，例如 `build/board-r7/r1/4x4-d1`。收齐后在有 `make board-check`
产物的机器上运行[汇总脚本](../sw/tests/compare_board.py)。输出路径需为新文件。

```bash
python3 sw/tests/compare_board.py build build/board-r7/board.csv build/board-r7/r*/*-d[12]
```

脚本核对同一形状跨 bank 使用同一份 `.xo`，六组频率、主机程序、轮数、预热和采样次数
相同。它会拒绝重复轮次，重查各轮的原始文件哈希、平台信息、计数与传输量，再合并所有
正式样本取中位数。P10、P90 从升序数组取下标 `floor((n-1) × p)`，p 分别为 0.1 和 0.9。
`speedup` 和 `e2e_speedup` 分别按核内和端到端时间比较，基准是同一 bank、同一程序的
4×4。用 `speedup` 乘以基准与候选的 CU LUT 数之比得 `relative_work_per_lut`。
这里的 LUT 取自完整链接中 CU 的层次报告，平台和内存子系统另计。

**读数方法**　核内时间取 `SK_perf.cycles` 除以实际 `DATA_CLK` 的 MHz 数，单位是 µs。
成功启动的周期包含 RUN 和结束写回。端到端时间用主机单调时钟量一次热启动，
从第一个 `bo.sync(TO_DEVICE)` 前到最后一个 `bo.sync(FROM_DEVICE)` 后。
`launch_ns` 包含参数写入、启动、设备执行、轮询和状态读取，核内时间已在其中。
每个样本都满足 `e2e_ns = h2d_ns + launch_ns + d2h_ns`。各列分别取中位数后，
三项不必恰好相加。重发总数与 `replay_dep`、`replay_slot`、`replay_fence` 的和也只在
单个样本内保证相等。设备初始化和 IMEM 写入另记在日志，输入生成、CPU 校验和调试口
读计数都在计时区间外。

| 程序 | BO 内 A / B / C 字节偏移 | 每次上传 A、B、C | 每次下载 C |
|---|---|---:|---:|
| 普通、独立行向量加 | `0x1000 / 0x8000 / 0x10000` | 12 KiB | 4 KiB |
| 挪开 C 的向量加 | `0x1000 / 0x8000 / 0x12000` | 12 KiB | 4 KiB |
| 五版矩阵乘 | `0x1000 / 0x6000 / 0x10000` | 48 KiB | 16 KiB |

三段上传各调用一次 `sync`，下载只传 C。C 每轮都填 `0xcafecafe` 并上传，故漏写时
无法沿用上一轮的正确值。BO 仍为 1 MiB。上表是有效载荷，不含 PCIe 包头。

### 2.9 用一项板测估计仿真等待

同一 bank、同一时钟下，用 4×4 的普通向量加估计两个参数，再看它们能否预测其余程序。
先生成原始用例、输入和零延迟对照。可直接用仓库里的 [R7 同频板测](r7/board.csv)
重放，无需 XRT 或 U250。若已按 §2.8 完成一轮自己的实验，把输入 CSV 换成
`build/board-r7/board.csv`。输出目录需为新目录。

```bash
make -j3 board-check
python3 sw/tests/replay_board.py build docs/r7/board.csv build/replay-r7
```

[重放脚本](../sw/tests/replay_board.py)只从每个 bank 的一项标定程序估计延迟。

- **读**　这个程序在 16 线程下读 192 行，最多只有一笔读在途。`axi_rd_sum` 除以
  `axi_rd_txn` 得到从 AR 握手到 R 握手平均等几拍。[仿真从机](../tb/tb_axi_mem.sv)
  最早在下一拍返回数据，所以用 `round(read_cycles − 1)` 估计读的额外等待 R。
- **写**　64 条脏行都留到结束时串行写回。零等待时的 `flush_cycles` 已包含扫描、
  地址和数据握手及状态切换。将板上冲刷拍数减去它，再除以 64、取整，估计写的额外
  等待 B。这个数还包含写通路的背压，不能当作 DDR 器件本身的写延迟。

随后对每种形状重跑黄金模型与 RTL，核对程序和输入。`report.csv` 记录
`100 × (仿真周期 / 板上周期 − 1)`。脚本汇总误差时剔除两条标定记录。
先比较读写行数，再看周期。若等待的抖动改变了两个 warp 访问同一缓存索引的次序，
固定延迟模型可能连事务数都预测不准。

也可手工复现实验。例如用 R=43、B=30，观察 `perf.cycles` 和 `flush_cycles`。
`--axi-latency 20` 仍使两个方向各等 20 拍。每个延迟必须落在 8 位端口的 0–255 范围内。

```bash
cargo run --quiet --manifest-path tools/Cargo.toml --bin skein-case -- \
    --rtl-tb build/obj_core/tb_core --work-dir build/replay-one --require-all --stats \
    --axi-latency 43,30 cases/bench/vecadd_stream/vecadd_stream.toml
```

### 2.10 让每个 warp 独占缓存行

[四份程序](../cases/bench/sgemm64/variants.py)用完全相同的行主序矩阵、相同的乘加顺序。
分别决定多个 warp 是否共用输入行、输出行。读入由 `copy_lines` 生成，写出和计算时
读取 B 的列号由 `tiles` 决定。[检查器](../cases/bench/layout.py)会确认机器码的差异
只出现在 RI 格式的地址移位量和访存偏移字段。

先看 8×4 的 32 线程版本。以下命令重放 150 MHz、DDR[2] 所对应的 37、26 拍固定等待。
用普通的 `tb_core` 就可以记录每拍发生的访存，无需编译带 FST 的版本。

```bash
make -j3 bench-layout
base=build/bench-layout/8x4/32
for name in layout_base layout_both; do
    image="$base/latency-20/$name/$name"
    build/obj_8x4/tb_core --bdim 32 --nwarp 4 --image "$image.bin" \
        --set PTR_A=0x1000 --set PTR_B=0x6000 --set PTR_C=0x10000 \
        --gmem-init 0x1000 "$image.gmem.0.bin" --gmem-init 0x6000 "$image.gmem.1.bin" \
        --gmem-init 0x10000 "$image.gmem.2.bin" --mem-window gmem 0x10000 4096 \
        --axi-rd-latency 37 --axi-wr-latency 26 --dump-state "$base/$name.json" \
        --dump-lsu "$base/$name-lsu.csv" || exit 1
done
```

看 `$base/*-lsu.csv` 中 `group_wid` 非负的行。此时合并后的请求被 L1 接收，`addr`
以十进制记录字节地址。`ar`、`r` 是外部读地址和读数据握手，`pending` 是读在途数。
以下拍号来自仿真，和[板上汇总计数](plan.md#矩阵乘的缓存行分工)分开看。

| 观察点 | `layout_base` | `layout_both` |
|---|---|---|
| W0–W3 各自首次读 A 的地址 | 0x1000、0x1020、0x1040、0x1060 | 0x1000、0x1040、0x1080、0x10c0 |
| L1 接受这四笔的拍号 | 63、105、110、152 | 63、66、69、72 |
| 前四次 AR 握手 | 66、113、160、207 | 66、69、72、75 |
| 第一次 R 握手 | 104 | 104 |
| 屏障释放 `release` | 24,164 | 11,468 |
| 屏障前 / 后 `set_block` 为 1 的拍数 | 19,968 / 10,980 | 0 / 0 |
| 含结束写回的核内周期 | 104,166 | 85,093 |

前两列地址都在递增，关键在于 64 B 边界。对照组中 W1 要的半行正在随 W0 的请求填充。
第 104 拍第一笔 R 到达，下一拍才能接 W1。该请求命中刚填好的行，第二笔 AR 对应 W2。
独占行组的第一次 R 也在第 104 拍返回，但这时已经发出四笔 AR。再看屏障之后，
两组均只写 C，仍各有 256 次 AR。这是 L1 写分配引起的读流量。

**上板和离线重放**　按 §2.8 准备文件时，额外复制 `build/bench-layout/report.csv`
和 `build/bench-layout/<形状>/<线程数>/latency-20/<程序>/<程序>.bin`。复测时给
`board_bench.py` 和 `compare_board.py` 都加 `--layout`，使用一套独立的结果目录。
它们会保留 4×4 的标定程序和每组原来的 `rowmajor`，便于比较展开循环本身的影响。
也可直接重放已提交的整套数据。

```bash
make -j3 board-check
python3 sw/tests/replay_board.py build docs/r7/layout.csv build/replay-layout --layout
```

### 2.11 跟踪一次共享读后的重发

沿用 §2.10 的两端独占行。先运行 `make -j3 board-check`，再重放[调度实验](r7/schedule.csv)。
两份程序都完成相同的 64×64 整数矩阵乘。选 8×4、32 线程、DDR[2] 的标定延迟，
额外记录发射的 PC。替换成其他硬件形状时要同步修改参数、程序和测试台。

```bash
python3 sw/tests/replay_board.py build docs/r7/schedule.csv build/replay-schedule --schedule
base=build/replay-schedule/d2-8x4-32
for name in layout_both layout_sched; do
    image="$base/$name/$name"
    build/obj_8x4/tb_core --bdim 32 --nwarp 4 --image "$image.bin" \
        --set PTR_A=0x1000 --set PTR_B=0x6000 --set PTR_C=0x10000 \
        --gmem-init 0x1000 "$image.gmem.0.bin" --gmem-init 0x6000 "$image.gmem.1.bin" \
        --gmem-init 0x10000 "$image.gmem.2.bin" --mem-window gmem 0x10000 4096 \
        --axi-rd-latency 37 --axi-wr-latency 26 --dump-issue "$base/$name-issue.csv" || exit 1
    awk -F, '$2 == 0 && $3 >= 64 {print; if (++n == 13) exit}' "$base/$name-issue.csv"
done
```

每行依次是拍号、warp、指令字地址。对照 `build/bench-layout/8x4/32/programs/` 下的
汇编，从 `k_loop` 标签开始。以下是 W0 在第一轮的仿真记录。

| 程序 | 读 A 的第一行 | 读 A 的第二行 | 第一次使用第一行的 FMA | 第一次使用第二行的 FMA |
|---|---|---|---|---|
| `layout_both` | PC 68，第 11,625 拍 | PC 73，第 11,649 拍 | PC 69，第 11,629、11,633 拍 | PC 74，第 11,653、11,657 拍 |
| `layout_sched` | PC 64，第 11,609 拍 | PC 69，第 11,629 拍 | PC 70，第 11,633 拍 | PC 75，第 11,653 拍 |

旧顺序里，PC 69 第一次发射后在译码发现 `r21` 未就绪，四拍后要再发一次。新顺序里，
第 11,629 拍正好可以读下一行的 A 到 `r30`。此时第一行还保存在 `r21`，随后四条乘加
都能继续读它。第一条有效乘加同在第 11,633 拍发射，第二行的第一条有效乘加已经提早
四拍。旧程序有 256 个小块，每块 64 个 k，每个 k 读 4 个 A 值。满载 8×4 每次广播覆盖
八个 lane，正好有 `256 × 64 × 4 / 8 = 8,192` 次这样的读后立即使用。实板依赖重发
从 9,216 降至 1,024，也少了 8,192 次。

复测时使用与 §2.10 相同的文件，给 `board_bench.py`、`compare_board.py` 加
`--schedule`。本组只运行普通向量加、`layout_both`、`layout_sched`。单独建目录，
避免把两批的 `layout_both` 当成同一批样本。

### 2.12 固定形状比较核频

保持 8×4 的四个 warp、同一份 `.xo` 和程序不变。先按 §2.8 生成两个 150 MHz 镜像。
在编译机上沿用原先的 `SK_afu.xo`，换输出目录请求 200 MHz。每次都要检查最终时序和
`DATA_CLK`。两次链接会各自重新布局布线，核和互连的 LUT 数也可能变化。

```bash
set -euo pipefail
unset XILINX_XRT
base="$PWD/build/u250-r7"
export XO="$base/8x4/SK_afu.xo" FOREGROUND=1 KERNEL_FREQ=200
for bank in 1 2; do
    out="$base/8x4-d$bank-200"
    cfg=syn/u250/link_slr2.cfg
    if [[ $bank == 2 ]]; then cfg=syn/u250/link_slr2_ddr2.cfg; fi
    ./syn/u250/build_xclbin_alt.sh "$out" "$cfg" --save-temps \
        --vivado.synth.jobs 3 --vivado.impl.jobs 1
    python3 syn/u250/check_link.py "$out"
done
```

按 §2.8 和 §2.10 准备板卡机的文件，另复制高频镜像、审计清单和
[汇总脚本](../sw/tests/compare_board.py)。确认板卡空闲。示例在 Bash 下重测调度实验，
无频率后缀的两个目录对应 §2.8 的 150 MHz 镜像。实测固定在逻辑 CPU 6，复测时按机器
选择空闲 CPU。每轮都重新加载两档频率的镜像，不借用同频选型的旧样本。

```bash
set -euo pipefail
out=build/board-clocks
mkdir "$out"
for run in 1 2 3; do
    case $run in
        1) order=(d1 d1-200 d2 d2-200) ;;
        2) order=(d2-200 d2 d1-200 d1) ;;
        3) order=(d2 d1 d1-200 d2-200) ;;
    esac
    for tag in "${order[@]}"; do
        taskset -c 6 python3 sw/tests/board_bench.py "build/u250-r7/8x4-$tag" build \
            "$out/r$run/8x4-$tag" --schedule
    done
done
python3 sw/tests/compare_board.py build "$out/clocks.csv" "$out"/r*/* --clock-pair --schedule
```

复测主实验时换新目录，两条 Python 命令都去掉 `--schedule`。只有汇总需要
`--clock-pair`。允许单独测一个 bank，要求实验中每个 bank 都有相同的两档实际频率，
每档的轮数和采样条件一致。汇总按 bank、程序、线程数分别配对，基准为这组的低频版本。
核内加速比等于低频运行时间除以高频运行时间，先用各自的周期数除以各自的 MHz。
端到端加速比直接使用主机时间。只看周期比会漏掉每拍时长的变化。

### 2.13 双核分工与多通道复测

**先在开发机验算。** 运行 `make grid-check build-check`。无需板卡，也无需 XRT。
[分块测试](../tb/test_grid.cpp)在四种块长下逐一枚举 1 到 163,840 字的向量，核对所有整块
切点中较忙 CU 的字数是否最小。还会对齐到 16 字，逐一检查 5,120 种合法块长下的容量上限。
[用例生成器](../cases/bench/grid/run.py)把每份非空分工
单独交给黄金模型和一个 8×4 RTL 实例，另外逐字核对数学结果。CU1 用
`0x50fffff000` 作模拟基址，访问 A 的第一个字就会从地址低 32 位向高位进位。
向量加覆盖末轮剩余 0 到 63 个字，以及 16、48、80 字三种整块也要走谓词的情形。
双核竞争同一个互连的影响留给实板测量。

- `build/grid/{bid,vec,batch,rows}.bin` 是上板程序。`report.json` 记录程序摘要、满块和各种
  尾块的固定计数。调度重发、等待和周期随延迟变化，不能当作固定计数。
- [逐行检查](../tb/test_grid_lines.py)还会给 RTL 测试台传 `--dump-lines`，保存 L1 接收的
  请求、AXI 握手和块号。尝试在 `build/grid/lines/4096-56000-20.csv` 搜 360448 和
  720896，跟踪[一笔替换读](design.md#821-一样的流量为什么耗时不同)。
- 板卡机只需要四份程序和清单，不用复制用于调试的 RTL 输入和快照。

**打包和布线。** 沿用 §2.8 的环境，每份镜像只传入一次 `.xo`。`nk` 控制实例数量，
`slr` 控制放置区域，`sp` 控制 AXI 主口接到哪条 DDR。下表中数字按 CU1、CU2 的顺序写。

| 报告名 | SLR | DDR | 与哪一项比 | 要观察的差别 |
|---|---|---|---|---|
| d1、d2 | 2 | 1 或 2 | 相互比较 | 同一个单核换通道 |
| [d11](../syn/u250/link_dual_11.cfg) | 2、2 | 1、1 | d1 | 两核先在 SLR2 汇合，再跨区 |
| [d22](../syn/u250/link_dual_22.cfg) | 2、2 | 2、2 | d2 | 两核共享本区的 DDR |
| [d21](../syn/u250/link_dual_21.cfg) | 2、2 | 2、1 | d22 | 只把 CU2 分到另一条 DDR |
| [local](../syn/u250/link_dual_local.cfg) | 2、1 | 2、1 | d21 | 只把 CU2 移到它使用的 DDR 所在区域 |
| [d1s1](../syn/u250/link_slr1_ddr1.cfg) | 1 | 1 | d1 | 单核保留 DDR[1]，移到本区 |
| [d11s1](../syn/u250/link_dual_11s1.cfg) | 1、1 | 1、1 | d11、d1s1 | 两核都移到本区，去掉跨区前的汇合互连 |

以下 Bash 命令在新目录中重新构建。已有 §2.8 和 §2.12 产物时可复用同一份
`.xo` 和这四次单核链接，按下列名字放置，重新运行 `check_link.py`。初次只比较
一个频率时，保留 d1、d2、d22 和 d21 即可，板测时也要相应调整镜像顺序。

```bash
set -euo pipefail
unset XILINX_XRT
base="$PWD/build/u250-r8"
./syn/u250/build_xo.sh "$base/8x4" --shape 8x4
export XO="$base/8x4/SK_afu.xo" FOREGROUND=1
mkdir "$base/links"
for mhz in 150 200; do
    for tag in 8x4-d1 8x4-d2 dual-11 dual-22 dual-21 dual-local 8x4-d1s1 dual-11s1; do
        case $tag in
            8x4-d1) cfg=link_slr2 ;;
            8x4-d2) cfg=link_slr2_ddr2 ;;
            8x4-d1s1) cfg=link_slr1_ddr1 ;;
            dual-*) cfg=link_dual_${tag#dual-} ;;
        esac
        out="$base/links/$tag-$mhz"
        KERNEL_FREQ=$mhz ./syn/u250/build_xclbin_alt.sh "$out" "syn/u250/$cfg.cfg" \
            --save-temps --vivado.synth.jobs 3 --vivado.impl.jobs 1
        python3 syn/u250/check_link.py "$out"
    done
done
python3 syn/u250/report_grid.py "$base/physical" "$base"/links/*/
```

在 `audit/placement1.txt`、`placement2.txt` 核对每个 CU 的时钟和放置。单核看 `placement.txt`。
从 `IP_LAYOUT` 中的核名查控制地址，不能把较低地址一律当作 CU1。举例来说，
local 的 CU2 在 `0x1010000`，CU1 在 `0x1410000`。数据通路再从 `ulp.bd` 的
`S04_AXI`、`S05_AXI` 追进内存子系统的 BD，确认中间有没有汇合。
`physical/links.csv` 汇总 CU、用户分区、内存子系统和整卡资源，以及 SLL 和跨区信号。
`d1_interconnect_lut`、`d2_interconnect_lut` 和 `bridge_lut` 合起来是数据互连的 LUT。
启用 DDR[2] 时，用户分区还包含 `ddr2_controller_lut` 这一份控制器和 PHY。
这四项都已经计入 `memory_lut`，后者还包括控制等开销。它们也都包含在 `region_lut` 内。
`physical/paths.csv` 按时序组列出最差的建立和保持路径。在 `kernel1_setup`、
`kernel2_setup` 看核相关路径，`setup` 可能落在静态平台。

遇到 `s01_loads=0` 时，先查两颗核在何处汇合。d11 经 SLR2 的汇合互连跨区，
再接 DDR[1] 目标互连的 S01，跨区负载计在 `bridge_loads`。d11s1 直接接目标的
S01 和 S02。两者的 S00 都留给主机。每项 `*_loads` 统计跨区的接收引脚，
`crossing_pairs` 按信号网和目的 SLR 去重，`sll12` 则来自布局布线报告的物理连线用量。
同一条网可能扇出到多个接收引脚。不能把三列相加。

**看总量后再看局部。** `router_windows` 统计 `audit/congestion.rpt` 中
`Router Initial Congestion` 表里 3 级及以上的行数。`router_peak_level` 是这些行的
最高等级，表为空时留空。`cu_windows`、`cu1_windows`、`cu2_windows`、
`regfile_windows`、`l1_windows` 和 `memory_windows` 按 `Cell Names` 筛选，数有多少行
列出了对应单元。不同方向、不同类型的窗口可能重叠，一行也可能同时列出寄存器堆和
L1。不要把各列相加或换算成芯片面积。它们用来定位布线开始时的压力，最终能否
通过还要看 `route.rpt`、`timing.rpt` 和 `bus_skew.rpt`。

**板卡机。** 使用同版本的 `sw/runtime` 和 `sw/tests`。复制 `build/grid` 下的四个
`.bin` 和 `report.json`，以及 `build/u250-r8/links/<镜像名>/` 下的 `skein.xclbin` 与
`audit/manifest.json`，保留目录层次。按 §2.2、§2.6 确认 XDMA shell 和 DDR 状态正常，
检查板卡空闲，在板卡机本地执行 `./sw/runtime/build.sh`。本实验固定在逻辑 CPU 6。
先用一个例子跟踪[分工](design.md#561-多个-cu-之间怎样分工)。

```bash
links=build/u250-r8/links
./sw/runtime/skein_grid --xclbin "$links/dual-21-200/skein.xclbin" --banks 21 \
    --program vec --image build/grid/vec.bin --size 8193 --block-words 4096 \
    --mode parallel --guard --repeat 2 --csv build/grid-tail.csv
```

每次启动会写两行 CSV。先看 `cu,group,bo_address`，再看 `first,grid,offset,words`。
两次启动次序相反，计算相同的输出。

**容易混淆的两个编号。** XRT 2.21.75 在这张卡上返回的 `group_id(8)` 含有额外信息。
板卡机的 `/usr/include/xrt/detail/xrt_mem.h` 中，`xcl_bo_flags` 的低 16 位是 bank，
第 16 到 23 位是 slot。将返回值原样交给 `xrt::bo`，单独提取 bank 来检查通道和
累计带宽。第一次双核检查直接用完整 group 和通道号比较，误拒绝了物理地址正确的 CU2。
以 150 MHz 的实测记录为例，CU1 在这两种配置中都是 `group=2`、`BO=0x6000000000`。

| 配置 | CU2 原始 group | CU2 的 bank | CU2 的 BO 基址 |
|---|---:|---:|---|
| d22 | 65538（`0x10002`） | 2 | `0x6000100000` |
| d21 | 65537（`0x10001`） | 1 | `0x5000000000` |

分配器可能给出别的地址。应核对 `xclbin` 中的参数 8 连线、BO 所在的物理地址范围、
64 B 对齐、同一次运行中两个 BO 整段互不重叠，以及写入 CU 后读回的基址。
不能从 slot 推算 CU 编号。单独执行主机程序时需要显式给 `--banks`，
[整组板测](../sw/tests/grid_bench.py)会从审计清单读取它。以下命令把整窗检查和计时分开。
在每档频率下，每种配置轮流占据八种测量位置，每个有序相邻组合出现一次。
奇偶轮对调频率次序和用例次序。每个计时组保留 8 × 50 个样本。

```bash
set -euo pipefail
export LC_ALL=C
links=build/u250-r8/links
out=build/board-r8
mkdir "$out"
images=(8x4-d1 8x4-d2 dual-11 dual-22 dual-21 dual-local 8x4-d1s1 dual-11s1)
for tag in "${images[@]}"; do
    for mhz in 150 200; do
        image=$tag-$mhz
        taskset -c 6 python3 sw/tests/grid_bench.py "$links/$image" build/grid "$out/guard/$image" --guard
    done
done
for r in {0..7}; do
    freqs=(150 200)
    extra=()
    if (( r % 2 )); then freqs=(200 150); extra=(--reverse); fi
    for j in 0 1 7 2 6 3 5 4; do
        for mhz in "${freqs[@]}"; do
            image=${images[(r+j)%8]}-$mhz
            taskset -c 6 python3 sw/tests/grid_bench.py "$links/$image" build/grid "$out/r$r/$image" \
                --warmup 5 --repeat 50 "${extra[@]}"
        done
    done
done
python3 sw/tests/compare_grid.py build/grid "$out/report" "$out"/guard/*/ "$out"/r*/*/
```

[汇总脚本](../sw/tests/compare_grid.py)重读每一轮的原始数据，校验摘要、时钟、控制地址、
BO 窗口、每个样本的分工与计数，以及包含预热的主机 DMA 字节数。
`guards.csv` 留下每项边界测试首个样本的分工。`runs.csv` 记录各轮设置、任务数和摘要。
`cores.csv` 分 CU 记录性能计数。`board.csv` 中一个任务只有一行，公共时间只计一次。

- `run_ns` 从主机发出第一个 start 前计到最后一个 done 返回。`e2e_ns` 还包括 H2D、
  参数配置、检查状态和 D2H。两者均不含装载镜像、写 IMEM、CPU 参考计算、校验和读取
  性能计数器。各列独立取中位数，逐样本才满足分项之和等于总时间。
- `one`、`two` 是指定一颗核做完整任务。`serial` 和 `parallel` 共用相同的分工，
  前者等第一颗完成才启动另一颗。用它们区分分块改变本身与并发执行的影响。
- `baseline` 标出同频、同程序、同工作量的单核对照。双通道并行都相对 d2，
  d11 用 d1，d11s1 用 d1s1。单测 CU2 时按它连接的通道和所在区域选单核。
  只复测部分镜像、缺少 d1s1 时，local 的 CU2 用 d1。比较不同分母下的扩展效率时，
  一并查看绝对吞吐和 `run_Mops_s_per_region_kLUT`，后者包括用户分区内的互连。
- `cut=0` 表示主机按字数自动划分。比较 65,536 字、每块 2048 字的向量加时，
  先看自动分的 16∶16，再看 `cut=15` 和 `cut=17`。它们分别把一整块移给 CU2 和 CU1。
  单独复测时用 `--size 65536 --block-words 2048 --cu1-blocks 17`，分别选择
  `--mode serial` 和 `--mode parallel`。给出非零切点时两边都要有工作，仍须各自放得下。
  各组串并行比使用相同切点，扩展效率统一对照完成全部工作的单核。
- 两个核的活动区间都在 `run_ns` 内。按标称时钟折算，两段长度之和减去这个外框，
  最少为零，得到 `overlap_min_ns`。除以较短一段的时长得到 `overlap_fraction`。
  这两个量是重叠下界，不能从软件轮询时间精确还原两颗核的启动拍。
- `d1_GB_s` 和 `d2_GB_s` 按各通道所接 CU 的 AXI 读写事务总数乘 64 B，除以同一个
  `run_ns`。它统计 CU 接口的有效载荷，含 C 的写分配，未测量 DDR 引脚利用率。
  `rd_cycles` 是平均读在途周期，`rd_mean` 只在至少有一笔读在途的拍上求平均并发数，
  `rd_all_cycles` 则把整个任务的空拍也算入分母。
- `cores.csv` 的 `axi_rd_active` 和 `axi_busy` 分别记录有读在途的周期和接口忙周期。
  从请求发出到收到响应，中间可能连续多拍都忙，数据总线还没传回一行。
  对每拍最多接收一行的 R 通道，用 `axi_rd_txn / cycles` 看平均每拍收到几行。
  正常结束的任务中，读请求和响应总数相等。两种等待的计数可以重叠，
  见[计数器含义](design.md#133-哪些数能相加)。

**把互连的代价带回 RTL。** 开发机上用 `make grid-check` 的产物和板测的
`cores.csv` 运行[延迟重放](../sw/tests/replay_grid.py)。复测自己的镜像时，
把输入 CSV 换成 `build/board-r8/report/cores.csv`。每次指定新的输出路径。

```bash
python3 sw/tests/replay_grid.py build docs/r8/cores.csv build/grid-replay.csv
cmp build/grid-replay.csv docs/r8/replay.csv
```

每颗 CU 只用独自执行 65,536 字、块长 2048 的一行计数标定。32 个满块各有 384 次读、
128 次写。用 RTL 额外等待 20 和 80 拍的两次结果，先确认平均读在途时长正好相差
60 拍。以 20 拍为参考，把板测与 RTL 的平均读在途时长之差加回去，取整得到
`rd_wait`。四笔读可以重叠，不能沿用 R7 一次只有一笔读时的换算。
这一布局的写全在块末串行完成，每块冲刷周期减去零等待时的 898 拍，再除以 128
并取整得到 `wr_wait`。两个数都是仿真从机的等效额外等待，包含互连效果。

逐项比较 `rtl_block` 与独跑、分块串行、分块并行时每颗核的每块周期。三个
`*_error_pct` 都以板测为分母，正值表示仿真更慢。检查预测误差时排除
`calibration=1`。再固定程序和数据，分别只给读或写多加一拍，观察整块增加的
`extra_rd` 与 `extra_wr`。

再做一次跨度较大的实验。把仿真从机的读、写、两者的额外等待分别设为零，记录
**整块用时** `zero_rd_block`、`zero_wr_block` 和 `zero_both_block`。用 `rtl_block`
减去相应的列才是省下的拍数。等得更短时，请求之间的重叠也会变化，不宜从多等
一拍的代价直接外推。即使两项都为零，仍要执行原来的指令、握手和写回。
这些数字只描述单 CU 在仿真从机上的表现，无法模拟两颗核的仲裁、主机传输，
也不能直接当作某种真实硬件改动的收益。
