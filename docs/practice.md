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

### 1.3 握手（valid/ready）

统一采用 valid 不被 ready 阻塞的协议：

- `valid` 一旦拉起，必须保持到握手完成（`valid && ready`）。
- `valid && !ready` 时，下一拍必须保持 `valid` 和载荷稳定。握手后可以换成下一笔。
- 接收方可以在握手之前改变 `ready`。在上升沿双方都为 1，该笔传输即被接受。
  AXI 的 AW 和 W 分开计，二者都接受之后还要等 B 响应。详见[协议测试](../tb/tb_protocol.cpp)。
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
  全核的 LUTRAM 还包含 L1 标签。`operands.rpt` 看送到操作数寄存器的数据路径，
  `regfile_read.rpt` 只看其中经过分布式 RAM 输出的路径。`regfile_write.rpt` 查写入，
  留意终点是数据、地址、写使能还是有效位寄存器。全核最慢路径另查 `route_timing.rpt`。
- **硬存储块**　U250 上 shared memory 和 L1 数据阵列使用 BRAM，4096 × 32 位
  的 IMEM 推断为一个 URAM288。检查存储资源时同时看 `RAMB36` 和 `URAM`。
  取指时同时查 `fetch_addr.rpt`（核内到 IMEM 地址脚，排除主机装载）、
  `fetch_data.rpt`（IMEM 读出到下一组寄存器）、`fetch_oob.rpt`（PC 越界比较）。
  先找起点、终点和 setup 余量，再查全核最慢路径，避免把某条局部路径的余量当作全核余量。
- **多 bank shared**（`SK_smem`）：bank 数 = lane 数，一个 bank 一个写口 + 一个同步
  读口，读地址就是本轮那条 lane 的地址。测试台的主机口（装初态 / 读快照）**借道**
  bank 的端口，只在核空闲时用；给主机读的地址和 lane 的地址要显式二选一，别让主机
  的 `host_raddr` 悄悄把某个 bank 的读口从本轮 lane 地址上抢走（P5 调试时踩过这个）。
- **L1**（`SK_l1_cache`）：数据阵列按"整行 512 bit 一个读口 + 一个写口"写，综合
  会给 BRAM；逐出的脏行先读进寄存器再按 beat 流出，填充也是先收集满一行再写回阵列。
  命中路径 = 发读地址 + tag 比较（组合）→ 下一拍数据 → 再一拍回 beat，别把 tag
  比较串到数据回来之后，那样命中要 3 拍。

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
- scoreboard 的位在"请求最后一条 lane 做完"那一拍清，同一拍译码的指令还会看到旧值、
  再重发一次，这样数据一定已经进了寄存器堆；提前一拍清就会出现偶发的"读到旧值"。
- `LDG`、`LDS` 和流水线提交共用每个 warp 的写口。不同 warp 可以同拍写，
  同一 warp 冲突时优先提交，LSU 保留数据再试。`lsu_wb_stall` 在 LSU 空闲时也可能
  为 1。检查 `LDS` 是否真的被挡住，还要看 `u_lsu.svc_q == ST_SMEM_WAIT`，
  下一拍核对 `lsu_wb_mask`、目标寄存器及数据，见[波形示例](plan.md#r2-寄存器堆)。
- 多周期访存（shared 的分轮、global 的合并/L1）里，"原地等"的状态必须把所有 fed
  给存储器的地址保持住：只要那些地址是"从当前状态组合算出来"的，等一拍就会变成别的
  地址，读口已经把正确的数据冲掉了（P5 在 shared 的 bank 读口上踩过）。要么在等待
  状态里继续驱动同一组地址，要么把读数据先锁进寄存器。
- 取指越界（`PC_OOB`）在 S3 判：这条指令直接丢掉、报错，trap 记的是被取的那个地址
  （黄金模型也是"PC 不前进"这个语义）。

#### 1.9.1 用波形核对计数

先用一个 warp 练习。执行 `make wave CASE=cases/directed/perf_mask.toml`，
打开 `build/perf_mask.fst`，对照[带谓词的程序](../cases/directed/perf_mask.s)和
`build/wave/perf_mask/state.json`。在 `u_core.u_perf.retired_i` 为 1 的上升沿
采样 `lanes_i`。16 次退休依次读到 `4 4 4 4 / 2 2 2 2 / 4 4 2 0 / 0 0 2 4`，
合计 40。三条 `FMA` 各贡献 2、2、0 个 lane。最后两次访存被谓词全部屏蔽，
没有新共享请求。两次译码重发只增加发射数，最终 `18 = 16 + 2`。PC 5 的
`LDS` 在第 20 拍发射、第 22 拍发现槽位被占用、第 26 拍重发。PC 6 的 `FMA`
在第 32 拍发现数据依赖、第 38 拍重发。全程
`18 次发射 + 53 拍流水 + 8 拍等访存 + 1 拍无 RUN + 258 拍结束写回 = 338 拍`。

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
| 44 | W0 PC 11 | — | `1110` | `0000` | 发射读取 `r6` 的加法 |
| 46 | W2 PC 11 | W0 PC 11 | `1011` | `0000` | W0 发现 `r6` 未就绪，回退 PC。W2 同时发射，计一次发射 |
| 48 | — | W2 PC 11 | `1100` | `0011` | W0、W1 已等待，W2、W3 在流水里，算 `stall_mixed` |
| 50 | — | — | `0000` | `1111` | 全部在等，算 `stall_mem` |
| 68 | — | — | `0000` | `1111` | R 已有效，核侧还要拆包，调度器仍在等 |
| 82 | W0 PC 11 | — | `0000` | `1110` | W0 再次发射同一条加法 |
| 84 | — | — | `0001` | `1110` | `u_perf.lds_txn_i` 为 1，W1 的共享读完成 |
| 86 | W1 PC 17 | — | `0000` | `1100` | W1 重新发射加法，W0 同拍提交 |

完整波形里，`warp_lsu_busy` 非零的 18,000 拍中有 4,793 拍同时发射。
`m_axi_rready_o && !m_axi_rvalid_i` 的 8,000 拍中有 2,789 拍同时发射，
却没有一拍完成共享读。R5 若把两条路径分开调度，可以先检查这个交集是否开始出现，
再看总周期。计数器只给出各自的总数，求交集需逐拍看波形。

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

## 2. U250 上板（P6）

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
   并给 `m_axi_gmem` 声明 `MAX_BURST_LENGTH=1` 和单 outstanding，interconnect
   才知道怎么连。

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

在板卡机上跑 XRT 通常要特权（用户不在 render 组时），命令前面加 `sudo`。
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
运行前先填充输出区，运行后从主机侧独立计算所有结果。下面从仓库根目录编译并
检查 8 线程的 64×64 矩阵乘，编译机和板卡机分开时还需复制汇编所得的镜像。

```bash
make asm SRC=cases/bench/sgemm64/sgemm64.s
./sw/runtime/build.sh
sudo sw/runtime/skein_run --xclbin build/u250_150/skein.xclbin \
    --image build/sgemm64.bin --workload sgemm64 --bdim 8
```

R3 镜像配合 `--stats` 可在 `done` 后读出[性能计数器](design.md#13-性能计数器)。
旧镜像按原命令运行，缺少 R3 扩展计数时 `--stats` 会报错。若要换成
`make bench` 生成的 `build/bench/latency-20/rowmajor/rowmajor.bin`，
仍用 `--workload sgemm64`，将 `--bdim` 设为 16。目录里的 20 只用于 RTL 测试台，
板上等待取决于平台。生成的四个分块版本都固定 16 线程，不能沿用上例的 8 线程。

### 2.4 板卡限制与 SLR/DDR 映射

- `--connectivity.slr` 指定 CU 的区域，`--connectivity.sp` 选择数据通道。
  P6 镜像的 `device_topology` 把 `DDR[0..3]` 分别标为 SLR0–3。
  `link_slr2.cfg` 指定 CU 在 SLR2、数据走 `DDR[1]`。只看配置不能断定路径局限在
  同一区域，实际跨区连线需查带平台的布线报告，见[计划 R7](plan.md#r7-单核选型与上板)。
- SLR0 最挤：XDMA/interconnect/`clkwiz_aclk_kernel_*` 都在里面，整个设计在 SLR0 已经
  占到约 28% 的 CLB；SLR2 约 6%，SLR3 基本是空的。P6.3 把 CU 钉在 SLR0 时，512-bit
  AXI 打进去会堵到拥堵等级 6、全局布线几小时不收敛；换 SLR 是首选手段。
- 板上有 16 GB × 4 个 bank（bank3 报成 MEM_DRAM）+ 4 × 128 KB PLRAM，v0.1 只用其中
  一个 bank。主机把 BO 地址写进 `GMEM_BASE`（0x30/0x34）告诉核，所以换 bank 不用改
  RTL：BO 由 XRT 按 kernel 的 `sp` 映射分配，基址可能是 0x4/0x5/0x6_0000_0000。
- 平台 shell 占掉约 15% 资源，U250 留给用户的是 1,488,120 LUT / 10,634 DSP（空闲
  SLR2/SLR3 的 LUT/BRAM 都在这个预算里，钉 SLR 只是选地方放）。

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
