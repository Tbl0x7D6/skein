# 设计说明书

这份文档描述 Skein 要造的东西，以及为什么这么造。参数、接口和指令编码以本文为准；
设计变更时同步更新这里。阶段安排见 [plan.md](plan.md)，上板步骤见 [practice.md](practice.md)。

## 1. 目标与约束

| 项 | v0.1 目标 | 说明 |
|---|---|---|
| 功能 | 跑通 vecadd / reduction / sgemm 三类 kernel | 覆盖访存型与计算型 |
| 规模 | 1 核，默认 4 lane × 4 warp | R7 对照 4×4、4×8 和 8×4，R8 在链接时复制 8×4，见[多 CU 分工](#561-多个-cu-之间怎样分工) |
| 频率 | 综合后 ≥ 200 MHz（U250，-2L） | 三种形状均通过 5 ns 独立布线，8×4 接两个不同 DDR 通道的完整平台也分别达到 200 MHz，见 §12.13 |
| 面积 | CU ≤ 35K LUT | 含 L1、合并器和包装层，另列平台内存子系统和静态区 |
| 上板 | U250 上以 Vitis RTL kernel 形式运行 | P6 记录见 §12.12，R7 见 §12.13 |

## 2. 顶层参数

RTL 宏集中在 [SK_config.vh](../rtl/SK_config.vh)：

```systemverilog
`define SK_XLEN        32      // 数据宽度
`define SK_NUM_LANES    4      // warpSize；每个 warp 的 lane 数（P2 定、P3 复议，见 §12.6）
`define SK_NUM_WARPS    4      // 每核 warp 数
`define SK_NUM_GPR      32     // 每 lane 通用寄存器数（r0 恒为 0）
`define SK_NUM_PRED     8      // 每 lane 谓词数
`define SK_SMEM_KB      32     // shared memory 容量
`define SK_IMEM_KB      16     // 指令存储容量
`define SK_MEM_ADDR_W   32     // global 地址宽度
`define SK_GMEM_KB      1024   // 核可访问的 global 窗口，仿真和主机各 1 MiB
`define SK_COALESCE     1      // 按 64 B 行合并同 warp 的访存；0 = 每 lane 一笔（M5 基线）
`define SK_L1           1      // global 走 L1，0 时只做单笔组包和拆包
`define SK_L1_MSHRS     4      // 可同时跟踪的缺失数，make mshr 对比 1、2、4
`define SK_MEM_LINE_BYTES 64   // cache line / coalescer 的合并粒度
`define SK_AXI_DATA_W   512    // AXI4 数据宽度（bit）：一行 64 B，对齐 shell
```

每个宏外面套了 `ifndef` 守卫，所以综合/仿真可以用 `-verilog_define SK_NUM_LANES=8`
（Verilator 是 `-DSK_NUM_LANES=8`）覆盖默认值，RTL 只有一份。
`SK_COALESCE` / `SK_L1` 用于 M5 硬件对照。`SK_L1_MSHRS` 是编译参数，关闭 L1 时只留一个槽。

执行 mask `M` 是硬件寄存器（N 位），通过 `MSAVE/MREST` 与通用寄存器交换；`M` 的
写入者还有 `MCLR.P` 和 `.PM` 形式（见 §5.4）。保存的 mask 值放在 GPR 里，由 kernel
自己分配和复用（约定用 r24–r31，见 §6.5）；不够时得自己溢出到 shared memory，
策略留到写软件阶段再说。

`tools/src/isa.rs` 里的常量与这份参数保持一致。

## 3. 结构

`SK_afu` 是 Vitis 的顶层，仿真和上板共用里面的 `SK_top`。`SK_ctrl` 负责主机协议和
block 启动，`SK_core` 负责执行。图中实线箭头表示请求方向，返回路径单独标出。

```text
主机 ── AXI-Lite ──► SK_ctrl ── 装载 / 参数 / start ──► SK_core
                     ▲                                  │
                     └── done / STATUS / 扫描数据 ───────┘

SK_core
  SK_scheduler ─► SK_imem ─► SK_decode + SK_scoreboard ─► SK_regfile 读口
       ▲                        │                              │
       └──── 等待 / 重发 ────────┘                              ▼
                           提交 ◄── ALU / mask / 分支 / 地址计算
                            │                         │
                            ▼                         ▼
                       SK_regfile 写口 ◄── 回写 ─── SK_lsu ─► SK_smem
                                                      │
                                                      ▼
DDR4 ◄── AXI4 ── SK_axi_master ◄── SK_l1_cache ◄── SK_coalescer
```

每条 warp 有自己的 PC、执行掩码、谓词和寄存器。核共享一条发射流水和一个 LSU。
LSU 的共享和全局两路可以并行工作。每个 warp 有自己的 GPR 写口，允许同一拍把
算术结果、共享读和全局读写到三个不同的 warp。与算术提交争用写口的读结果要等待。
[流水线](#7-流水线)解释何时能发下一条指令，[存储层次](#8-存储层次)解释一次请求如何完成。

## 4. 执行模型

- **lane（thread）**：有自己的 32 个通用寄存器和 8 个谓词；没有独立 PC。
- **warp**：`SK_NUM_LANES` 个 lane 共享 PC 和执行 mask `M`；保存的 mask 值放在
  GPR 里（全 lane 同一副本，由汇编器分配）。每周期发射一条指令，所有 `M` 中的
  lane 一起执行。
- **没有统一/标量执行通路**：ALU、访存、控制流都在每条 lane 上执行。指针、循环计数、
  stride、kernel 参数这类 warp 级一致的值，在每条 lane 的寄存器里各存一份、各算一遍，
  结果自然一致。
- **控制流始终是 warp 级统一的**：所有分支都是统一分支——按 GPR 里的 mask 值的
  零/非零条件跳转，或者无条件跳转。不存在 per-lane 分支，也没有分歧栈。
- **per-lane 条件只更新 mask 和谓词**：比较结果写进每 lane 的谓词 `p`；谓词有两个
  用途：(a) 指令谓词化 `@p`；(b) 通过 mask 指令与 mask 逐 lane 组合。
- **重汇聚由代码显式完成**：`IF/ELSE` 在 merge 点恢复保存的 mask；循环在退出点恢复
  进入循环时的 mask；`break/continue` 用 mask 更新表达。这些都由汇编器生成。
- **mask 与谓词分工**：`M` 表示"哪些 lane 当前可执行"，由 mask 指令维护，硬件用它
  门控写回和访存；谓词表示"这条 lane 这个条件是否成立"，用于 `@p` 和 mask 计算。
- **block / CTA**　一次主机启动包含 `GRID_DIM` 个 block，核按 `BID` **串行**执行。
  前一个 block 全部 `EXIT` 并完成脏行写回后，硬件重置 PC、寄存器、谓词和 mask，
  再从入口跑下一个 block。任一 block 出错即结束本次启动。
  `BLOCK_DIM`（主机写的 `blockDim.x`）决定 block 有多少线程：`1 ≤ BLOCK_DIM ≤
  NWARP × WARPSZ` 且必须是 `WARPSZ` 的整数倍（不允许部分 warp），非法值在 start 时报
  `BAD_LAUNCH`。block 数由主机的 `GRID_DIM` 决定，`S_BID` 是当前 block 索引（只读），
  对齐 `blockIdx`；shared/global 在 block 之间不清零。RTL 从 P6 起按 `GRID_DIM` 把
  block 串行跑（P3 只做单 block）。
- **warp 的生成与结束**：硬件有 `NWARP` 条 warp、每条 `WARPSZ` 个 lane；一次启动只激活
  前 `BLOCK_DIM / WARPSZ` 条（每条都是满 warp），其余直接 done。每条 warp 从入口
  `0x0000` 开始执行；`EXIT` 是 warp 级指令，执行到就结束整条 warp；所有活跃 warp
  结束后进入写回阶段。`WARPSZ` 是硬件常量，`LANEID` 是 lane 在 warp 内的序号，
  `TID = WID × WARPSZ + LANEID`——这三个由核按 lane 算，不是主机写的参数。
- **汇编器的职责**：只做翻译——一行一条指令，认标签，编码成 32 位字。掩码序列
  （`MSAVE`/`MREST`/`MAND.P`/`MCLR.P`）是普通指令，由 kernel 手写；写法模板见 §6，
  完整例子见 [cases/kernels/vecadd/vecadd.s](../cases/kernels/vecadd/vecadd.s)。

## 5. 指令集

### 5.1 设计原则

- 32 位定长指令，6 位主操作码，顺序执行时 PC 每步增加 1 个指令字。
- 不兼容任何现成 ISA，也不考虑高级编译器：kernel 用手写汇编写，分歧用 mask 序列
  表达；汇编器只负责编码。
- 指令可以带谓词门控 `@p` / `@!p`（取反）：谓词为假的 lane 不写回、不访存。取反位只
  存在于 R/SR 格式；RI 格式（立即数 ALU 和 `LDS/STS/LDG/STG`）只有不取反的 `@p`。
- 控制流统一：没有 per-lane 分支，分支只测试 GPR 里的 mask 值（零/非零）或无条件跳转。
- 不提供 warp 级**数据**归约指令：归约用 `SHFL.*` 按 log N 步自己搭（也可以走
  shared memory + `BAR`）。warp 级只有谓词投票 `VOTE.*`，没有别的跨 lane 运算。

### 5.2 寄存器与掩码

| 类别 | 数量 | 说明 |
|---|---|---|
| `r0–r31` | 每 lane 32×32b | 通用寄存器，`r0` 恒为 0 |
| `p0–p7` | 每 lane 8×1b | 谓词，由比较指令写；用于 `@p`/`@!p` 门控和 mask 计算 |
| `M` | 每 warp 1 个 N 位 | 执行 mask（唯一的硬件 mask 状态），门控写回和访存 |
| 保存的 mask | 放在 GPR 里 | 由汇编器分配；全 lane 保存同一份副本（warp 一致） |
| 特殊寄存器 | 只读 | `TID/LANEID` 每 lane 不同；`WID/BID/WARPSZ/BLOCK_DIM/NWARP/GRID/PTR0–2/ARG0–2/STATUS` 每条 lane 读出的值相同 |

特殊寄存器用 `SREAD rd, sreg` 读入通用寄存器。`WARPSZ` 是 warpSize（每个 warp 的 lane
数，硬件上是 `SK_NUM_LANES`），`BLOCK_DIM` 是主机给的 block 线程数（= `blockDim.x`），
`TID = WID × WARPSZ + LANEID` 是 block 内的线程号（活跃范围 0 … `BLOCK_DIM - 1`，
对齐 `threadIdx`），`BID` 是当前 block 索引（对齐 `blockIdx`），`GRID`/`NWARP` 是总数。

### 5.3 编码格式

P0 冻结。位序从低位写起。PC 和分支偏移以**指令字**计，访存偏移以**字节**计。

| 格式 | 位分配 | 用途 |
|---|---|---|
| R | `op[5:0] rd[10:6] ra[15:11] rb[20:16] pred[24:21] func[28:25] pinv[29]` | 类 `00`：ALU/`CMP`/`SEL`/`SHFL`/`VOTE`；类 `11_1`：mask |
| RI | `op[5:0] rd[10:6] ra[15:11] pred[19:16] imm[31:20]` | 类 `01`：立即数 ALU/`LUI`/`LUM`；类 `10`：`LDS/STS/LDG/STG`（没有 `pinv`） |
| BR | `op[5:0] rs[10:6] off[31:11]`（21 位有符号） | 类 `11_0`：`BRZ` / `BRNZ` |
| J | `op[5:0] off[31:6]`（26 位有符号） | 类 `11_0`：`JMP` |
| SR | `op[5:0] rd[10:6] sreg[15:11] pred[24:21] pinv[29]` | 类 `11_1`：`SREAD` |
| SYS | `op[5:0] func[28:25]` | 类 `11_1`：`NOP` / `BAR` / `EXIT` |

- `func` 是 4 位：各指令组最多 16 个编码（ALU 用 13 个、mask 用 11 个、条件用 6 个）。
- `pred` 字段：0 = 无谓词，1..8 = `@p0..@p7`，9..15 保留。`pinv` 位为 1 表示
  `@!p`，所以取反不占用谓词号，也不需要把条件反过来写。
- `@!p` 只对带 `pinv` 的格式有效：R（ALU/`CMP`/mask）和 SR（`SREAD`）。RI 格式的
  bit29 属于 `imm`，只有 `@p`；`@!p` 要改用相反的比较条件（`GE`↔`LT`、`NE`↔`EQ`、
  `GEU`↔`LTU`）。汇编器遇到硬件不支持的门控直接报错，不静默降级。
- R/SR/SYS 的 bit31:30 必须写 0。违反此规则或在 R/RI/SR 中使用保留谓词号会报
  `BAD_INSN`，即使没有活跃 lane 也先检查编码。BR/J 的对应位属于偏移。
- 跳转目标为 `PC + 1 + off`。`BR` 和 `JMP` 的偏移分别由 21 位、26 位符号扩展。
  实际跳转时，先用完整目标检查已装载长度，再写入 16 位 PC。分支条件取 lane 0，
  程序应保证各 lane 的条件一致。
- mask 指令的 `.P` 形式把谓词号放在 `rb` 字段（0..7）。
- `SEL` 的 `pred` 字段是**操作数**（按哪个谓词选值），不是 `@p` 门控；`SEL`
  本身仍受 `M` 门控。

主操作码按"类 + 类内子码"分配：`op[5:4]` 是类，`op[3:0]` 是子码。新指令只在已有的
段里分配，不新开类；不占用的子码保持预留（保留编码被硬件当非法指令拒绝）。

| `op[5:4]` | 类 | `op[3:0]` 分配 |
|---|---|---|
| `00` | R 向量执行 | `0000` RALU（`func` 选）；`0100`–`0111` `CMP`（`bop = op[1:0]`：00 直接赋值 / 01 AND / 10 OR / 11 XOR）；`1000` `SEL`；`1001` `SHFL`；`1010` `VOTE`；其余预留 |
| `01` | RI 立即数 ALU | `0000`–`0110` = `ADDI/ANDI/ORI/SHLI/SLTI/LUI/LUM`；其余预留 |
| `10` | RI 访存 | `0000`–`0011` = `LDS/STS/LDG/STG`；其余留给字节/半字和原子（`0x24`–`0x2F`） |
| `11_0` | 控制流 | `000`–`010` = `BRZ/BRNZ/JMP`（`0x30`–`0x32`）；其余留给更多统一分支条件 |
| `11_1` | warp 级 / 系统 | `000`–`010` = `MASK/SREAD/SYS`（`0x38`–`0x3A`）；其余预留 |

`CMP` 的谓词组合修饰（`AND`/`OR`/`XOR`）直接用主操作码的子码区分，不放进 `func`：
`func` 只有 4 位，装不下 6 个条件 × 4 种修饰。

类决定格式：类 `01`/`10` 是 RI（`pred` 在 `[19:16]`、没有 `pinv`），其余是 R/BR/J/SR/SYS。

`func` 字段（保留值不使用）：

| 组 | 操作码 | func |
|---|---|---|
| ALU | 类 `00` / 子码 `0000` | `ADD=0 SUB=1 AND=2 OR=3 XOR=4 SHL=5 SHR=6 SAR=7 SLT=8 SLTU=9 MUL=A MOV=B FMA=C` |
| 比较 | 类 `00` / 子码 `0100`–`0111` | `EQ=0 NE=1 LT=2 GE=3 LTU=4 GEU=5`（`func` 是条件，`bop` 看子码） |
| mask | 类 `11_1` / 子码 `000` | `MSAVE=0 MREST=1 MMOV=2 MAND=3 MANDN=4 MOR=5 MNOT=6 MAND.P=7 MANDN.P=8 MOR.P=9 MCLR.P=A MAND.PM=B MANDN.PM=C MOR.PM=D` |
| 系统 | 类 `11_1` / 子码 `010` | `NOP=0 BAR=1 EXIT=2` |
| SHFL | 类 `00` / 子码 `1001` | `IDX=0 UP=1 DOWN=2 BFLY=3` |
| VOTE | 类 `00` / 子码 `1010` | `ANY=0 ALL=1` |

### 5.4 指令表

ALU（全部 per-lane、可带 `@p`/`@!p`）：

| 指令 | 语义 |
|---|---|
| `ADD/SUB/AND/OR/XOR/SHL/SHR/SAR/SLT/SLTU/MUL` | 每 lane 算术/逻辑/移位/比较，结果写自己的目标寄存器 |
| `FMA rd, ra, rb` | 每 lane 乘加：`rd = rd + ra × rb`（低 32 位回绕；`rd` 既读又写，所以寄存器堆要 3 个读端口） |
| `MOV rd, ra` | 每 lane 搬移 |
| `ADDI/ANDI/ORI/SHLI/SLTI rd, ra, imm` | 12 位立即数 ALU（`imm` 有符号或零扩展按指令定） |
| `LUI rd, imm12` / `LUM rd, ra, imm12` / `ORI` | 常数分段装载：`imm<<20` / `ra \| imm<<12` / `ra \| imm` |
| `LI rd, imm` | 伪指令：1–3 条 `ADDI/LUI/LUM/ORI` 拼出任意 32 位常数 |
| `CMP.cond[.AND\|.OR\|.XOR] p, ra, rb` | 每 lane 比较写谓词（EQ/NE/LT/GE/LTU/GEU）；带修饰时是读改写：`p &= / \|= / ^= cond(ra, rb)`，不带修饰直接赋值 |
| `SEL rd, ra, rb, p` | 每 lane 按 `p` 选值（`p` 是操作数），用于短小的条件更新 |

`LI` 用顺序无关的三段拼装：`LUI` 放 bits31:20，`LUM` 放 bits23:12，`ORI` 放
bits11:0；三段都带 `pred`，所以在收窄的 mask 里也能安全装载常数。

访存（per-lane、可带 `@p`；RI 格式，没有 `@!p`；v0.1 只支持 32 位字）：

| 指令 | 空间 | 语义 |
|---|---|---|
| `LDS rd, [ra + imm]` / `STS [ra + imm], rs` | shared | 片上 shared memory |
| `LDG rd, [ra + imm]` / `STG [ra + imm], rs` | global | 片外全局内存（AXI4） |

mask 指令（warp 级，不受 `M` 门控）：

| 指令 | 语义 |
|---|---|
| `MSAVE rd` | `rd = M`（每个 lane 写入同一份副本） |
| `MREST rs` | `M = rs`（`rs` 必须是全 lane 一致的 mask 值） |
| `MMOV rd, ra` | `rd = ra` |
| `MAND rd, ra, rb` | `rd = ra & rb` |
| `MANDN rd, ra, rb` | `rd = ra & ~rb` |
| `MOR rd, ra, rb` | `rd = ra \| rb` |
| `MNOT rd, ra` | `rd = ~ra` |
| `MAND.P rd, ra, p` | `rd = ra & (p & M)` |
| `MANDN.P rd, ra, p` | `rd = ra & ~(p & M)` |
| `MOR.P rd, ra, p` | `rd = ra \| (p & M)` |
| `MAND.PM rd, ra, p` | 同 `MAND.P`，并且 `M = rd` |
| `MANDN.PM rd, ra, p` | 同 `MANDN.P`，并且 `M = rd` |
| `MOR.PM rd, ra, p` | 同 `MOR.P`，并且 `M = rd` |
| `MCLR.P p` | `M = M & ~p`（break/continue 序列用，见 §6.4） |

mask 指令是 warp 级操作：不受 `M` 门控，结果写所有 lane。`.P`/`.PM` 的谓词按
`p & M` 读，之后是普通位运算——`M` 只过滤谓词，**不再对结果 `& M`**：inactive lane
的旧谓词不会把 lane 复活（`p & M` 已经把它们清掉），但结果里 `ra` 原有的位不会被
`M` 截掉；要交集就显式把当前 mask 当 `ra`（break 模板就是这么写的）。
`M` 的写入者是 `MREST`、`MCLR.P` 和 `.PM` 形式：`.PM` 用旧 `M` 算完新值后，
同一拍把 `rd` 和 `M` 都写成 `结果 & full`。

控制：

| 指令 | 语义 |
|---|---|
| `BRZ rs, target` | 统一分支：`rs`（全 lane 一致的 mask 值）全零时跳转 |
| `BRNZ rs, target` | 统一分支：`rs` 非零时跳转；v0.1 只做零/非零两种条件 |
| `JMP target` | 无条件跳转 |
| `BAR` | 块内屏障；要求 `M` 等于 warp 生成时的完整 mask，否则报错 |
| `EXIT` | warp 级结束指令，执行到就结束整条 warp |
| `NOP` | 空操作 |

特殊：

| 指令 | 语义 |
|---|---|
| `SREAD rd, sreg` | 读特殊寄存器到每 lane 的通用寄存器；可带 `@p`/`@!p` 门控 |

warp 协作（R 格式；`SHFL` 是 per-lane 写回，`VOTE` 是 warp 级写回）：

| 指令 | 语义 |
|---|---|
| `SHFL.IDX rd, ra, rb` | `rd = ra[src]`，`src = rb % WARPSZ` |
| `SHFL.UP rd, ra, rb` | `src = lane - rb` |
| `SHFL.DOWN rd, ra, rb` | `src = lane + rb` |
| `SHFL.BFLY rd, ra, rb` | `src = lane ^ rb`（蝴蝶归约） |
| `VOTE.ANY rd, p` | `M` 里有 lane 满足 `p` 就 `rd = 1`，否则 `0` |
| `VOTE.ALL rd, p` | `M` 里所有 lane 都满足 `p` 就 `rd = 1`（`M` 为空也算 1），否则 `0` |

`SHFL` 的边界规则照抄 NV：源 lane 越界（`UP` 下溢、`DOWN` 溢出、`BFLY` 超出 warp）或者
源 lane 不在 `M` 里，就返回**自己的值**，不报错——inactive lane 的寄存器内容没有意义。
`SHFL` 读的是同一拍所有 lane 的旧值（写回不会影响别的 lane 的源值），写回本身受 `M`
和 `@p`/`@!p` 门控。`VOTE` 是 warp 级指令：**结果写所有 lane 的 GPR**、不受 `M` 写回
门控，所以 `BRNZ/BRZ` 读 lane 0 也一定能拿到结果；`VOTE` 自己不接受 `@p` 门控。
`rb` 是寄存器（没有立即数变体）；`VOTE` 的谓词号放 `rb` 字段，和 mask 的 `.P` 形式一致。

刻意没有的指令：per-lane 分支、分支重聚点字段、重聚栈、warp 级数据归约指令
（`VOTE` 只投谓词票，不做数据归约）；
`M` 只能通过 `MREST` 修改。

### 5.5 地址空间与对齐

| 空间 | 指令 | 地址 | 实现 |
|---|---|---|---|
| shared memory | `LDS/STS` | 16 位字节地址（默认 32 KB，上限 64 KB） | 片上 BRAM，多 bank |
| global memory | `LDG/STG` | 32 位字节地址 | AXI4 → U250 DDR4 |
| 指令存储 | 取指 | 16 位字地址 PC，入口 `0x0000` | 独立同步 IMEM，主机预装载 |
| kernel 参数 | `SREAD` | — | AXI-Lite 控制寄存器映射到特殊寄存器 |

shared 和 global 由指令区分。每个 lane 的有效地址由 32 位无符号基址加 12 位
有符号偏移得到。RTL 保留第 33 位，模型用有符号宽整数。先检查 4 字节对齐，
再检查整个字是否落在空间内。`0 - 4` 和 `0xffff_fffc + 4` 均越界。

一条访存指令在开始服务前先对**所有** active lane 做检查（对齐 + 地址范围，取 lane 号
最小的出错 lane），检查不过就一个字节都不动——和黄金模型"先检查、出错指令零副作用"
一致。global 的越界由核里的范围检查报错（AXI 从机返回 `DECERR` 只是 P6 的兜底），
否则一行 64 B 的填充会跨过容量上界，把"没越界的一条 lane 访问"误判成错误。

**异常记录**　主机等到 `done` 后读取 `STATUS` 和扫描口。指令错误的 `trap_valid=1`，
`trap_wid` 指明 warp，`trap_pc` 是以下 32 位字地址。

| 出错位置 | `trap_pc` |
|---|---|
| 取指或实际跳转越界 | 访问失败的目标，负目标按 32 位补码表示。第 0 字执行 `JMP -2` 时为 `0xffff_ffff` |
| 非法指令、屏障不完整、访存指令出错 | 出错指令的字地址加 1，包含由 LSU 延后上报的错误 |
| 启动参数非法、block 结束写回失败 | `trap_valid=0`，忽略 warp 和 PC |

错误路径不保证 GPR、谓词、掩码和内存的最终内容。已被总线接受的写事务仍可能生效，
程序不能依赖异常回滚。R1 保证旧响应不会在下一次启动中产生写回。

`STATUS` 取值（P0 冻结，非 0 表示 kernel 已经报错结束）：

| 值 | 名字 | 含义 |
|---|---|---|
| 0 | `OK` | 正常结束 |
| 1 | `BAD_INSN` | 保留编码、非法 `func`、非法特殊寄存器 |
| 2 | `UNALIGNED` | 访存地址不是 4 字节对齐 |
| 3 | `SMEM_OOB` | shared 地址越界 |
| 4 | `GMEM_OOB` | global 地址越界或 AXI 访问失败，含替换和结束写回 |
| 5 | `BAR_INCOMPLETE` | `BAR` 时 `M` 不是完整 mask |
| 6 | `PC_OOB` | 取指或跳转目标超出已装载镜像 |
| 7 | `BAD_LAUNCH` | `GRID_DIM=0`，或 `BLOCK_DIM` 为 0、超容量、非整 warp |

### 5.6 Kernel 调用约定

主机通过 `s_axi_control`（AXI-Lite）写这些寄存器。前几个偏移是 Vitis RTL kernel 的
标准控制口（`ap_ctrl_hs`），参数从 `0x10` 起（[SK_ctrl.sv](../rtl/top/SK_ctrl.sv)）：

| 偏移 | 名称 | 含义 |
|---|---|---|
| `0x00` | `CTRL` | 写 bit0=1 启动；读 bit1=done、bit2=idle、bit3=ready。写启动会清 done，忙碌时忽略 |
| `0x04` | `GIE` | 中断使能（v0.1 没有中断，寄存器留着做兼容） |
| `0x08` | `IER` | 同上 |
| `0x0C` | `ISR` | 只读恒 0 |
| `0x10` | `GRID_DIM` | block 数（≥ 1，16 位；写 0 报 `BAD_LAUNCH`）；硬件按 block 串行跑，`S_BID` 跟着变 |
| `0x14` | `BLOCK_DIM` | `blockDim.x`：`1 ≤ x ≤ SK_NUM_LANES × SK_NUM_WARPS` 且是 `SK_NUM_LANES` 的整数倍；start 时校验，非法则 `STATUS = BAD_LAUNCH` |
| `0x18/0x1C/0x20` | `PTR_A/B/C` | 缓冲区内的字节偏移（真正的 AXI 地址 = `GMEM_BASE` + 偏移，见下） |
| `0x24/0x28/0x2C` | `ARG0/1/2` | 标量参数（如 `n`） |
| `0x30/0x34` | `GMEM_BASE_LO/HI` | 缓冲区的 64 位设备地址。核里的指针是 32 位偏移，AXI 地址由 master 加上这个基址——上板时 BO 的地址可能超过 4 GB，核不装 64 位指针 |
| `0x38/0x3C/0x40` | `IMEM_ADDR/WDATA/WE` | 指令镜像装载口：写地址 → 写数据 → 写 WE=1 落一字 |
| `0x44` | `STATUS` | 只读错误码（§5.5 的表） |
| `0x48` | `SHAPE` | 只读 `{NWARP[15:8], NUM_LANES[7:0]}`（先读它再决定 launch 形状，和仿真一条路） |
| `0x4C/0x50/0x54` | `DBG_ADDR/SEL/DATA` | 调试扫描口：`SEL = {wid, lane}` 选 warp/lane，`ADDR` 就是 §13 那套扫描地址（GPR、M、谓词、PC、性能计数器） |

**装载**　IMEM 容量为 16 KiB，即 4,096 字。汇编展开后按实际字数检查，主机在
首次写入前拒绝超容量镜像。`IMEM_ADDR` 是字下标。空闲时提交第 0 字开启新镜像，
有效长度变为 1。随后按序追加，也可以改写已经装载的非零下标。仅写地址或数据不会
改变长度。越界、跳过未写区或运行时提交 `IMEM_WE=1` 返回 AXI-Lite `SLVERR`，
原内容和长度不变。复用同一镜像时可直接再次启动。

**控制口**　所有写按 `WSTRB` 选择字节。发出启动或 IMEM 提交命令需要使能最低字节，
`WSTRB=0` 没有副作用。在 AR 握手时锁存读响应，直至 R 握手，期间核的状态变化不会改变读值。

**扫描口**　设 `L=max(1,ceil(log2(NUM_LANES)))`、`W=max(1,ceil(log2(NWARP)))`。
主机从 `SHAPE` 计算这两个宽度，写 `DBG_SEL=(wid << L) | lane`。扫描地址 `0x28`
的低 W 位为执行级 warp 编号，bit W 为有效位。`0x29/0x2A/0x2B` 依次读
`trap_valid/trap_wid/trap_pc`，`0x2C` 的 bit 0/1 分别为核处于写回阶段、L1 正在写回。

**启动**　主机写 IMEM 镜像 → 写参数（`GRID_DIM`/`BLOCK_DIM`/`PTR_*`/`ARG*`/`GMEM_BASE`）
→ 写 `CTRL.start` → 轮询 `CTRL.done` → 读 `STATUS`。主机在完成前保持参数和 BO 不变。入口固定 `0x0000`。
一次 launch 里 `GRID_DIM` 个 block 串行执行，性能计数器在 launch 的第一拍清零、
之后一直累加（多 block 不会把计数器清掉）。

#### 5.6.1 多个 CU 之间怎样分工

R8 用 Vitis 的 `nk` 把同一个 `SK_afu` 放两份。每个 CU 各有一套控制寄存器、
指令存储、warp 调度器、执行通路、寄存器堆、共享内存、L1 和 AXI 主口。
一个 8×4 CU 最多驻留 32 个线程，每拍最多发射一条 8 lane 指令。两个 CU 可以在
同一拍各自发射一条，PC、指令和访存等待都可以不同。`BAR` 只同步当前 block。
两个 CU 的 L1 没有一致性协议。即使各自只改同一行的不同字，回写整条 64 B 行时
也可能用旧副本覆盖对方的结果。

[主机](../sw/runtime/skein_grid.cpp)静态切分连续的 block。每个 CU 的
[控制器](../rtl/top/SK_ctrl.sv)在本地按 `0 .. GRID_DIM-1` 依次执行。
主机通过 `ARG1` 告诉核本次分到的第一块在全局的编号。单块任务不启动 CU2，
这样可以保留 `GRID_DIM=0` 触发 `BAD_LAUNCH` 的原有语义。

| 程序 | 每个 block 完成的输出 | `ARG0` | `ARG2` | 数据布置 |
|---|---|---|---|---|
| [bid](../cases/bench/grid/bid.s) | 32 个编号字 | 总块数 | CU 编号 1 或 2 | 每个线程写出 CU、本地 GRID、本地和全局块号、TID |
| [vec](../cases/bench/grid/vec.s) | 至多 `ARG2` 个和 | 总字数 | 每块字数，16 的正整数倍 | 每个 warp 每轮独占一条缓存行，尾轮用两个谓词保护读写 |
| [batch](../cases/bench/sgemm64/variants.py) | 一张 64×64 int32 矩阵 | 矩阵数 | CU 编号 | 每组 A、B、C 各占 16 KiB |
| [rows](../cases/bench/sgemm64/variants.py) | 一张矩阵的连续 32 行 | 1 | CU 编号 | A 和 C 分上下半张，每个活跃 CU 各存一份完整的 B |

以 8193 字向量、每块 4096 字为例。CU1 执行全局第 0 块，CU2 执行第 1、2 块。
CU2 的 `ARG1=1`，读到 `S_BID=1` 时，全局起点是 `(1+1)×4096=8192`，只剩一个字。
同一个字在 CU2 的 BO 内却是局部第 `1×4096=4096` 个字。最后一次写 C 的设备地址为
`GMEM_BASE₂ + PTR_C + 4096×4`。把全局块号再加进本地地址会把数据错移整整一块。

[分区函数](../sw/runtime/skein_grid.h)先校验总长度，再计算局部区间。每个 CU 的
核内偏移和主机 BO 都限于 1 MiB。A、B、C 的字节起点依次为 `0x1000`、`0x56000`、
`0xb0000`，末端允许正好等于 `0x100000`，每个数组至多 81,920 字。第一份向量要在整块边界结束。块长
为 65,536 字时，两个 BO 合计只能处理 65,536 + 81,920 字。分块起点均按
64 B 对齐，尾行中不属于输出的字保持原值。主机用具名 CU 的 `group_id(8)`
分配 BO，按字节地址检查整段 BO 两两不相交，写入并读回基址的低、高两个字。
即便连接同一个 DDR 通道，两个 CU 的相同偏移也落在不同物理地址。

一次并行启动先写完各自的参数，连续发送两个 `start`，随后交替轮询直到两边都
完成。某个核先完成时，另一个仍可继续。读回之前要逐个检查 `STATUS`。跨 CU 有数据
依赖的下一阶段还需要软件同步，以及让消费者能访问到生产者的结果。

#### 5.6.2 怎样拆解双核扩展效率

把同一份总工作量放在单核和双核镜像上，逐次只改一个条件。以下时间都包含核内的
脏行写回。单核镜像按频率、程序和 DDR 通道配对，完整的[八组连线](practice.md#213-双核分工与多通道复测)
还可以按 SLR 配对。

1. **换镜像，先不开第二颗核。** 单核的 `run_ns` 记为 `T1`。双核镜像用 `one`、
   `two`，分别让 CU1、CU2 独自跑完同一任务。比较各自的 `cycles` 和平均读在途时间。
   即使另一颗核空闲，链接时增加的互连也可能改变每笔访问的等待。
2. **分块，先后执行。** 用 `serial`，把两颗核的周期各自除以核频。取较长的一段
   记为 `S`。这是假设两边能同时起跑、互不影响时的完工用时。用串行的整段主机时间
   会把两颗核的时间加起来。
3. **保持分工，同时执行。** 用 `parallel`，同样取两段核内用时中较长的一段，记为
   `P`。比较同一颗核在第 2、3 步的周期差，检查并发带来的变化。另取主机测得的
   公共 `run_ns` 记为 `T2`。先后发出两次启动、轮询以及主机被切走都可能扩大这个窗口。

双核扩展效率可以拆成三项相乘。按 `cores.csv` 计算时，先取每颗核周期的中位数，
再取两颗核中的较大值。单位统一为 ns，核内用时为 `cycles × 1000 / MHz`。

```text
T1 / (2 × T2)  =  T1 / (2 × S)  ×  S / P  ×  P / T2
                  分工与路径        并发影响   启动与轮询
```

第一项也含单核启动开销，第三项包含主机计时的波动。分项只是诊断线索，不能把
一次略高于 1 的比值当作优化成果。若 `S / P` 接近 1，但第一项很低，优先检查
慢核的访存路径、两边的工作量和切块后的访存次数。还要单独对比包含数据搬运的
`e2e_ns`。它从主机上传输入和哨兵值开始，计到下载结果结束，适用于镜像与指令
已经装好的热启动。

### 5.7 汇编示例：vecadd

`S_TID` 是 block 内的线程号（`wid * WARPSZ + laneid`），`S_LANEID` 是 lane 在 warp 内的
编号。`S_BLOCK_DIM` 就是 `blockDim.x`，kernel 认领工作直接拿 `BLOCK_DIM` 当 stride，
不用自己乘 `NWARP × WARPSZ`。handwritten 部分：

```asm
        ; PTR_A/B/C、ARG0、BLOCK_DIM/NWARP/WARPSZ/WID 每条 lane 读出的值相同；TID 每 lane 不同
        SREAD   r1, S_PTR_A
        SREAD   r2, S_PTR_B
        SREAD   r3, S_PTR_C
        SREAD   r4, S_ARG0          ; n
        SREAD   r6, S_BLOCK_DIM     ; stride = blockDim.x
        SREAD   r11, S_TID          ; i = wid * WARPSZ + laneid
        MOV     r9, r6              ; 每条 lane 冗余计算
```

循环在源码里就是这段手写的 mask 序列（`cases/kernels/vecadd/vecadd.s` 的内容，`r24` 是循环外的
mask、`r25` 是继续 mask）：

```asm
        MSAVE   r24                 ; 进入循环时的 mask，退出后用它重聚
        MSAVE   r25                 ; 跨迭代的继续 mask
loop:
        MREST   r25                 ; M = 仍在循环里的 lane
        CMP.LT  p7, r11, r4         ; 每 lane 自己判断
        MAND.P  r25, r25, p7        ; 条件不成立的 lane 退出循环
        MREST   r25
        BRZ     r25, done           ; 统一分支：没有 lane 需要继续就退出
        SHLI    r12, r11, 2         ; 字节偏移 = i * 4
        ADD     r13, r12, r1
        LDG     r14, [r13]          ; a[i]
        ADD     r13, r12, r2
        LDG     r15, [r13]          ; b[i]
        ADD     r16, r14, r15
        ADD     r13, r12, r3
        STG     [r13], r16          ; c[i] = a[i] + b[i]
        ADD     r11, r11, r9        ; i += stride
        MREST   r25                 ; 下一轮
        JMP     loop

done:
        MREST   r24                 ; 重聚：恢复进入循环时的 mask
        EXIT
```

## 6. 控制流：手写 mask 序列

### 6.1 模型

- 硬件只有执行 mask `M` 和 per-lane 谓词 `p0..p7`；保存的 mask 值放在 GPR 里，
  kernel 自己挑寄存器（约定 `r24–r31`）。
- 所有控制流都是统一的：`BRZ/BRNZ` 测试 GPR 里的 warp 一致 mask 值，
  `JMP` 无条件跳转；v0.1 的分支条件只有零/非零两种。
- per-lane 条件先写谓词，再由 mask 指令组合进 mask；mask 变窄意味着"这些 lane
  暂时不参与"，mask 恢复意味着重聚。
- `.P`/`.PM` 类 mask 指令把谓词按 `p & M` 读，之后再做普通位运算：inactive lane 的
  旧谓词不会把 lane 复活；结果也不强制 ⊆ `M`，要交集就显式把当前 mask 当 `ra`。
- 汇编器不认识结构化语法：`IF/LOOP/break/continue` 只是写 kernel 时的思路，落到源码
  里就是 mask 指令加统一分支。下面几节给的是手写模板，抄就行。

### 6.2 IF/ELSE 模板

```asm
        ; IF cond ... ELSE ... ENDIF（r24 = 入口 mask，r25 = then，r26 = else）
        CMP.cond  p, ra, rb        ; 在当前 M 下算谓词
        MSAVE     r24              ; 入口 mask
        MAND.P    r25, r24, p      ; then 路径的 lane（此刻 M 仍等于 r24）
        MANDN.P   r26, r24, p      ; else 路径的 lane
        MREST     r25              ; M = then 路径
        <then body>
        MSAVE     r25              ; then 路径退出时的 mask（可能被 break/continue 收窄）
        MREST     r26
        <else body>
        MSAVE     r26
        MOR       r24, r25, r26    ; 合并两条路径的 lane
        MREST     r24              ; 重汇聚
```

几个要点：

- 两条分支 mask 都在切 `M` 之前算，读的是同一个入口 `M`（顺序现在不敏感，`.P` 不再
  对结果 `& M`，但放一起更清楚）。
- merge 用 `MOR` 合并两条路径的**退出 mask**，不是直接 `MREST r24`。这样路径里的
  `break/continue` 收窄的 lane 不会在 merge 点被复活。
- 没有 `ELSE` 时 else 路径什么都没做，它的退出 mask 就是 `r26` 本身，省一条 `MSAVE`。
- 嵌套 `IF/ELSE` 就是递归套用同一模板：每层用一组新的 mask 寄存器（见
  `cases/kernels/mask/if_nested.s`），深度上限受 §6.5 的 8 个 mask GPR 限制。

### 6.3 循环模板

```asm
        ; LOOP ... ENDLOOP（条件在头部检查；r24 = 循环外的 mask，r25 = 继续 mask）
        MSAVE     r24                 ; 进入循环时的 mask，退出后用它重聚
        MSAVE     r25                 ; 循环继续 mask
L_head:
        MREST     r25                 ; M = 仍在循环里的 lane
        CMP.cond  p, ra, rb
        MAND.PM   r25, r25, p         ; 收窄继续 mask，同时把 M 切过去
        BRZ       r25, L_done         ; 统一分支：没有 lane 继续就退出
        <body>
L_latch:
        MREST     r25                 ; 恢复 continue 的 lane
        JMP       L_head
L_done:
        MREST     r24                 ; 重聚：恢复进入循环时的 mask
```

`MAND.PM` 只是省掉紧跟的 `MREST r25`：不想动 `M` 的话，写 `MAND.P r25, r25, p` 再
补一条 `MREST r25` 效果一样。

循环是 while 语义：`continue` 跳过本轮剩余部分（包括写在 body 末尾的自增），
下一轮从头部条件重新开始。头部收窄 `r25` 是永久性的——这些 lane 已经算出
"不必再迭代"，只有 `L_done` 的 `MREST r24` 才把它们放回来。

### 6.4 break/continue 序列

`break`（`q` 是 break 条件谓词）：

```asm
        CMP.cond  q, ra, rb
        MANDN.P   r25, r25, q         ; 这些 lane 永久退出循环（只在当前 M 内生效）
        MCLR.P    q                   ; 本迭代剩余部分不再执行
```

`MANDN.P` 的谓词按 `q & M` 读，而 `M` 往往比 `r25` 窄（比如 break 写在 `IF` 的 then
路径里）：`M` 外的 lane（else 路径）不会被误删，`r25` 里它们的那一位会留着。

`continue`（`q` 是 continue 条件谓词）：

```asm
        CMP.cond  q, ra, rb
        MCLR.P    q                   ; 本迭代剩余部分不再执行，但仍留在 r25 里
```

continue 的 lane 在 `L_latch` 的 `MREST r25` 回归，下一轮照常从头部开始；
break 的 lane 已经不在 `r25` 里，直到 `L_done` 的 `MREST r24` 才回归。
`break/continue` 写在 `IF/ELSE` 里面时，收窄会穿过 §6.2 的 `MSAVE`+`MOR` merge，
所以 merge 之后只有"还该继续执行"的 lane 留在 `M` 里。

无条件写法：`BREAK` 用 `MMOV r25, r0` + `MREST r0`，`CONTINUE` 用 `MREST r0`。

### 6.5 重聚与限制

- 重聚是显式的：每个结构化区域在 merge 点用 `MREST` 恢复 mask。没有重聚栈，
  也没有栈深限制；硬件不知道也不关心嵌套层级。
- 保存 mask 的 GPR 约定用 `r24–r31`（8 个），kernel 自己分配和复用；数据寄存器用
  `r1–r23`，别撞上。模板里的临时谓词用 `p6`/`p7`，把低编号谓词留给数据。
- 嵌套深度受这 8 个掩码寄存器限制，不够就把 mask 值溢出到 shared memory（还没做，
  见 §11）。
- `BAR` 要求 `M` 等于 warp 生成时的完整 mask，由**硬件在运行时**检查，不满足就报
  `BAR_INCOMPLETE`。汇编器不做这个静态检查。
- `EXIT` 是 warp 级指令，执行到就结束整条 warp；不要求 `M` 是完整 mask。
- mask 指令是 warp 级操作，不受 `M` 门控；普通 ALU/访存同时受 `M` 和 `@p` 门控。
- mask 指令的 GPR 操作数（`MREST` 的 `rs`，`MMOV/MNOT/MAND/MANDN/MOR` 的 `ra`/`rb`，
  `.P`/`.PM` 的 `ra`）必须是 warp 一致的 mask 值——这是 ISA 的要求，但**硬件不查**；
  黄金模型会查，不一致就报出 PC、指令和出错的 lane 值。这是模型侧的调试检查，
  用来抓"每条 lane 各自一套 mask"的写法错误，不是硬件行为。
- 不要随便跳进/跳出 mask 区域：标签在映像里就是地址，跳错了没有编译错误，只有跑飞。

## 7. 流水线

[核](../rtl/core/SK_core.sv)每拍最多发射一条 warp 指令。以下五级沿用 R4 的时钟边界。

| 级 | 职责 | 流水寄存器 |
|---|---|---|
| S1 Schedule | `SK_scheduler` 轮询挑选 warp，同步 IMEM 采样其 PC，同时寄存有效位、PC 和 warp 编号 | `f1_*_q` 与 IMEM 并行 |
| S2 Fetch | 把 IMEM 返回的指令、越界标志和上一拍的标签一起送入 IF/ID | `ifid_*_q` |
| S3 Decode | 译码、组合读寄存器堆、读该 warp 的 `M`/谓词快照；scoreboard 查冒险，有冲突就重发 | `idex_*` |
| S4 Execute | ALU / 访存地址 / 分支判定 / mask / `SHFL` / `VOTE`；访存请求在这里进 `SK_lsu` | `exwb_*` |
| S5 Commit | 写寄存器堆、谓词、`M`；改 warp 状态（`BAR` / `EXIT`） | — |

**同一 warp 何时能再次发射**　以 W0 连续执行两条 `ADDI r1,r1,1` 为例。
第 0 拍发射第一条，第 3 拍执行结束时清除 `warp_busy[0]`。第 4 拍 W0 有资格
再次发射，第一条同时提交。第二条要到第 6 拍才读 r1，能读到已提交的新值，
无需 ALU 前递。下面假设另外三个 warp 也一直有工作，表中每列表示一个时钟周期。

| 时钟 | 0 | 1 | 2 | 3 | 4 | 5 | 6 | 7 | 8 |
|---|---|---|---|---|---|---|---|---|---|
| 发射口 | W0 | W1 | W2 | W3 | W0 | W1 | W2 | W3 | W0 |
| W0 第一条 | 发射 | 取指 | 译码 | 执行 | **提交** | | | | |
| W0 第二条 | | | | | **发射** | 取指 | 译码 | 执行 | 提交 |

五级流水允许同一 warp 的提交与发射重叠，普通指令的最小发射间隔是四拍。
有 N 个持续就绪的 warp 时，稳态上限为 `min(1, N/4)` 条 warp 指令每拍。
单 warp 最多用掉 25% 的发射机会，四个就能填满。第五个 warp 仍可在别的
warp 等访存时顶上，但无法突破单发射上限。

**取指的寄存器放在哪**　[IMEM](../rtl/mem/SK_imem.sv) 是同步读。此前先寄存地址，
再送 IMEM 读，最后把结果寄存到 IF/ID，多占一拍。R4 让选出的 PC 直接送到
IMEM 地址脚，`f1` 只给返回值配上原始 PC 和 warp 编号。成立的条件是调度、
PC 选择和地址布线能在一个周期内完成。保留 IF/ID 让译码、读寄存器堆和操作数
选择独占下一拍。两种寄存位置的实测时序见 [R4 验收记录](plan.md#r4-验收记录)。

**所有会卡住的情况都在 S3 查、查到就重发**（`replay`：这条指令丢成空泡、warp 的 PC
退回去，别的 warp 照常发射）：

- 源操作数仍在等 `LDG/LDS` 的结果（RAW），或写目标与尚未完成的 load 相同（WAW）。
- 指令要访存，这条 warp 已占用的请求槽到本拍末仍不能释放。
- 指令是 `BAR/EXIT`，译码时这条 warp 的访存槽或 scoreboard 仍非空。

重发之后这条 warp 先等自己的访存排空再试（`warp_wait`），免得反复占用发射口空转。
统一分支在 S4 解析，用 S3 的 GPR 快照计算下一 PC。分支改 PC 时该 warp 仍在
忙，尚未发出后继指令，无需清除错误路径。`BAR` 和 `EXIT` 到 S5 才改变调度状态，
必须保持忙到提交。此后前者还要等屏障释放，后者退出本 block。提前放行会取到
`EXIT` 后面的地址，可能误报 `PC_OOB`。

**请求槽与数据依赖**　每个 warp 只有一个访存槽，shared 和 global 共用。
`LDG/LDS` 通过 S3 后，[scoreboard](../rtl/sched/SK_scoreboard.sv) 标记需要写回的
GPR。S4 把请求交给 [LSU](../rtl/core/SK_lsu.sv)。`STG/STS` 提交后可以继续执行独立的
算术指令，访存槽保留到写入完成。同一 warp 的访存有序，不同 warp 之间需要同步时用 `BAR`。

**写回当拍能否放行**　假设 W0 的旧 `LDS r6,[r1]` 在第 T 拍写回最后一组 lane。

| 第 T 拍处于 S3 的下一条指令 | 结果 | 原因 |
|---|---|---|
| `LDS r6,[r2]` | 通过 | 只覆盖旧值。S3 先清旧标记再置新标记，第 T+1 拍才进空出的槽 |
| `LDS r7,[r2]` | 通过 | 源无依赖，目标未占用。新请求仍到第 T+1 拍才进槽 |
| `LDS r6,[r6]` | 重发 | 地址要读 r6，S3 组合读口在时钟沿前看到旧值。RAW 优先 |
| `BAR` 或 `EXIT` | 重发 | 要看到槽和 scoreboard 都已清空 |

这里假设 r1、r2、r7 都独立。重发与完成同拍时，`lsu_done[W0]` 会清除等待，
W0 下一拍可以重新竞争发射。提前读数据需要前递，本核没有增加这条路径。

**结束与重启**　一次 block 结束有两条路径。

- 正常执行 `S_RUN → S_FLUSH → S_DONE`。全部 warp 退出、LSU 排空后，
  核向 L1 发一次结束写回，收到完成信号后才向控制器报告结果。写回也可能失败。
- 指令出错时执行 `S_RUN → S_DRAIN → S_DONE`。锁存首错和 trap，停发并清掉
  `f1/ifid/idex/exwb` 有效位。LSU、合并器、L1 撤销片上请求并禁止旧结果写回。
  [AXI 主口](../rtl/mem/SK_axi_master.sv)独立保留已经拉高的 AR、AW、W 和相应载荷，
  直到各通道握手。它接完所有 R 和 B，排空期间的错误不覆盖首错。若总线一直不响应，
  核保持忙。已经对外生效的写入不会回滚。

`S_IDLE` 和 `S_DONE` 都可以接受 `start`。非法启动直接报告 `BAD_LAUNCH`。
新 block 清 PC、掩码、谓词、寄存器堆和调度状态，使缓存失效。
`SK_ctrl` 只在全部 block 成功或某个 block 失败后向主机报告 `done`。

历史：P1/P2 是 2 级（BRAM 取指 + 一个执行级，同拍写回），单 warp × `SK_NUM_LANES`
个 lane；2 级在 200 MHz 下收不收敛（§12.6），拆流水线是 P3 的第一件事。lane 数取 8
时还可以在 S3/S4 之间加一级操作数读，变成 6 级。

## 8. 存储层次

| 存储 | 实现 | 说明 |
|---|---|---|
| 通用寄存器堆 | 每线程 32×32 位 LUTRAM 和 31 个有效位 | 3 个组合操作数读口和 1 个独立扫描口。每 warp 一个写地址，按 lane 使能，见 §12.5 |
| mask 单元 | `M`（N 位 FF）+ mask 指令 | 保存的 mask 值占 GPR；`M` 是唯一的硬件 mask 状态 |
| IMEM | 16 KiB 同步 RAM，U250 的 R1 综合推断为 1 个 URAM | 主机通过 AXI-Lite 装载，取指只从这里 |
| shared memory | 核内 BRAM，`SK_NUM_LANES` 个 bank，默认 32 KB | `LDS/STS` 每轮每个 bank 可访问一个字，同址读广播，同 bank 的不同字分轮处理 |
| L1 | 16 KiB、直接映射、行 64 B、写回和写分配 | 256 个索引，默认 4 个缺失记录项。其他索引的命中可提前返回 |
| global memory | AXI4 主口，512 位，单拍行事务 | 读按地址握手次序返回，脏行写回一次一笔 |

**从执行级到两条队列**　以 S4 将请求交给 LSU 的上升沿为第 0 拍。第 1 拍按
§5.5 检查所有活跃 lane，再把 warp 编号送进对应地址空间的
[短 FIFO](../rtl/core/SK_lsu_queue.sv)。空掩码在第 1 拍直接完成，地址检查失败则
记录异常。两种情况都不进队。同一拍若还有更早的全局请求报错，优先记录全局错误。
地址与写数据放在按 warp 索引的槽里，队列不复制它们。
槽总共只有 `NUM_WARPS` 个，任一队列能容纳所有 warp。两条队列各按到达顺序发出请求。
共享队首发完最后一轮让位，全局队首在合并器接收时让位。请求槽都保留到最后一组完成。

**共享内存怎样分轮**　bank 编号取字地址低位，默认 4 个 bank。入口检查时并行比较
每对 lane 的 bank 和字地址。每个字只保留最高活跃 lane 作代表，其余同址 lane 留作
读结果的接收者。每轮从各 bank 的剩余代表中选编号最高的一个。只要还有别的字要访问，
下一拍接着发。空闲 bank 不占用其他 bank 的轮次。

例如 4 个活跃 lane 的字节地址按编号依次为 `[0, 16, 0, 4]`，对应 bank 为
`[0, 0, 0, 1]`。lane 2 代表地址 0，第一轮与 lane 3 并行，第二轮服务 lane 1。
写时地址 0 留下 lane 2 的值，读时 lane 0、2 同拍收到同一个值。只有两个不同的字
落在 bank 0，因此这条指令多用一轮。屏蔽 lane 2 后，地址 0 的代表改为 lane 0。

| 拍 | 队首无积压、写口空闲时的两轮 `LDS` | 同地址模式的 `STS` |
|---|---|---|
| 0 | 占槽，保存 33 位地址 | 同左 |
| 1 | 检查、去重、入队 | 同左 |
| 2 | 向 bank 0、1 发读 | 写地址 0、4 |
| 3 | 返回 lane 0、2、3，向 bank 0 发读，队首让位 | 写地址 16，完成并释放槽 |
| 4 | 返回 lane 1，完成并释放槽。可同时发另一 warp 的第一轮 | 已可服务下一条请求 |

[共享 SRAM](../rtl/mem/SK_smem.sv) 在采样读地址时也寄存各 lane 的 bank 编号。
连续两轮可以换地址。若提交占用返回 warp 的写口，读数据、映射、返回掩码和队首
一起保持，不重发 SRAM 访问。所有接收者写回后才清除 scoreboard。不同 warp 的
共享读返回、共享写完成、全局完成和空掩码完成可在同拍置位各自的 `lsu_done`。

### 8.1 全局请求经过哪些缓冲

一条 `LDG` 可能访问多行。同一行可能有多个 lane，各自要读的字也可能相同。
把每一层保存的内容列出来，就能看出为什么给每个 warp 留一个槽也能有多笔读在途。

| 存放位置 | 保存什么 | 什么时候能让下一个请求用 |
|---|---|---|
| [LSU 请求槽](../rtl/core/SK_lsu.sv)，每 warp 一个 | 指令 PC、目标 GPR、地址、写数据、活跃掩码和方向 | 这条指令最后一组完成 |
| [全局 FIFO](../rtl/core/SK_lsu_queue.sv) | 等待分组的 warp 编号 | 合并器接收请求，`gm_req_start=1` |
| [合并器](../rtl/mem/SK_coalescer.sv)前端 | 一条请求的地址、已处理的 lane 和当前组 | L1 接收末组。非末组等自己的响应后再分下一组 |
| [L1](../rtl/mem/SK_l1_cache.sv) 的缺失记录项（MSHR） | 行地址、首尾 beat、读写方向、返回标签 | 本笔 R 握手，内容交给返回槽 |
| L1 返回槽，全核一个 | 512 位行数据和正在处理的组 | load 的末 beat 被接收，或 store 已合并并写入阵列 |

**分组**　从尚未处理的最低编号 lane 选一条 64 B 行，收拢该行所有活跃 lane。
合并器与 L1 之间只传输组内第一个到最后一个 8 B beat 之间的区间。中间可以有空拍，空拍不写任何字。
每个组带 `{warp 编号, 组掩码, 每 lane 的 4 位行内字号}`。例如默认 4×4 的标签为
`2 + 4 + 4 × 4 = 22` 位。一个 MSHR 的有效载荷只要 `26 + 3 + 3 + 1 + 22 = 55` 位。
层次利用率还会计入指针、有效位、选通逻辑和综合优化，不能直接拿 55 乘项数估算总 FF。

**返回**　同一 warp 只有一组在下游，所以返回的 warp 编号足以找回 LSU 槽内的 PC、
目标寄存器和写数据，另一个 warp 的命中可以先回来。每拍按字号选中属于这个 beat 的
lane，用最低位选择高低 32 位。同一字的 load 可以广播，store 取最高活跃 lane。
若两路同时要写同一个 warp，提交优先，load 暂停，保留 beat、数据和标签。仅在最后一组写完后清
scoreboard。若以后允许同一 warp 多个 load，就需要逐请求的标识和逐目标的完成记录。

**读时序**　假设队列原先为空、一次命中或一次干净缺失，没有背压。第 0 拍进 LSU，
第 1 拍检查入队，第 2 拍合并器接收，第 3 拍分组，第 4 拍 L1 接收，第 5 拍查标签并读
BRAM。命中在第 6 拍取行，第 7 拍可写回第一个 beat。干净缺失在第 6 拍占用 MSHR，
第 7 拍 AR 握手，收到 R 的下一拍才开始写回。单行请求的下一条独立请求最早第 5 拍
就能进合并器。实测波形见[工程手册](practice.md#193-怎样量出真实在途数)。

### 8.2 怎样防止同一行被填两次

`addr[5:0]` 是行内字节偏移，`addr[13:6]` 是索引，`addr[31:14]` 是标签。
地址 0 和 64 使用两个索引，可以同时缺失。地址 0 和 4 需要同一行，地址 0 和
16,384 是不同标签却争用同一个物理位置。后两种情况都必须等前一个请求把缓存内容确定下来。

- **查表与返回分开**　前端按到达次序检查。索引只要还在 MSHR 内就不能再接收，
  写分配还要等 `R_STORE` 合并完。读填充把行写入 BRAM 的那一拍，或写合并到
  `R_COMMIT` 的那一拍，就可接收相同索引的新请求。新请求下一拍才查表，能看到新值。
  若命中数据已读出而返回槽仍忙，同步读口保持数据。新到的 R 优先使用空闲返回槽。
- **缺失排队**　每项在 AXI 主口接收内部读地址时分配。已满时仍能查表并服务命中。
  前端遇到同索引冲突、满队列上的新缺失或尚未完成的脏行替换时，后续请求不能绕过队首。
  本核不把同一行的多个等待者合并到一个 MSHR。
- **脏行替换**　先等所有较早填充和返回槽排空，再写回受害行。AW 和 W 分别握手，
  B 成功后才清脏位、发替换读。写回失败时不填新行，错误归到触发替换的指令。
  正常结束每个 block 扫描一遍脏位，第一笔失败就停止扫描并报告错误，此时没有唯一的
  故障指令。下一次启动使全部旧行失效。

#### 8.2.1 一样的流量为什么耗时不同

用 [R8 的向量加](../cases/bench/grid/vec.s)做一次预测。每轮四个 warp 共同处理 64 个字，
各自先读 A、B，再写 C。A、B、C 的起始索引分别是 64、128、0。一开始没有冲突。
每向前走一条缓存行，三个索引都加 1，到 256 回绕。B 先回绕，在读第 129 行时就需要
索引 0。前面写过的 C 第 1 行还脏着。两个地址分别是 `0x58000` 和 `0xb0000`，
它们相差 22 个 16 KiB，正好占同一个位置。

运行 `make grid-check`，打开 `build/grid/lines/4096-56000-20.csv`。这里的拍号从此次
启动清零性能计数器时算起，地址是核内字节偏移，AXI 额外等待设为 20 拍。

| 拍 | 事件 | 硬件正在做什么 |
|---:|---|---|
| 6275 | LD，`0x58000` | 合并器把 B 的读请求交给 L1 |
| 6280 | AW，`0xb0000` | 之前的读已排空，L1 发出旧 C 行的写地址 |
| 6302 | B | 写响应返回，允许离开 `F_ACK` |
| 6305 | AR，`0x58000` | 现在才发出刚才那笔 B 的读地址 |

这里的 B 响应是 AXI 写响应通道。它与输入数组 B 恰好用了同一个字母。
沿着 [L1 前端状态机](../rtl/mem/SK_l1_cache.sv)看 `F_WRITE → F_ACK → F_MISS`，
这段时间即使还有空 MSHR，后面的请求也绕不过来。

把同样的 4096 个字切成两块，每块 2048 个字，恰好在 B 要占用旧 C 的索引之前结束。
每个 block 都要清空脏行，下次启动又要清有效位。切得更细也会增加启动、循环准备和
扫描开销。用 [20 组逐行重放](r8/lines.csv)可以分别看到两种代价。

| 块长（字） | 运行中驱逐 | 块末写回 | 20 拍额外等待下的周期 | 80 拍额外等待下的周期 |
|---:|---:|---:|---:|---:|
| 256 | 0 | 256 | 24,576 | 51,456 |
| 1024 | 0 | 256 | 20,112 | 46,992 |
| 2048 | 0 | 256 | 19,368 | 46,248 |
| 4096 | 128 | 128 | 19,809 | 51,546 |

各行都是 768 次读、256 次写。把 B 的基址改为 `0x57000`，起始索引变成 192，
只要 64 行就会遇到旧 C。此时每块 2048 字也会发生 128 次运行中驱逐，表中这四个
候选里 1024 字最快。这个对照说明选块长要同时看缓存索引、写回顺序和块间开销。

### 8.3 核外一拍传一行

[AXI 主口](../rtl/mem/SK_axi_master.sv)与 L1 之间直接传 512 位。外部地址为
`GMEM_BASE` 加核内对齐的 32 位偏移，计算结果保留 64 位。每笔 `LEN=0`、`SIZE=6`。
所有读共用一个有序流，R 按 AR 握手顺序配给队首，AXI 接口不传 warp 编号。
若将来分配多个 ID 并允许乱序返回，需要按返回的 ID 查找对应项。

外部实际在途读数只在 AR 握手后加一、R 握手后减一，同拍发生时保持不变。
即使异常已清空 MSHR，这个数仍可大于零。非成功 `RRESP/BRESP`、单拍读缺少 `RLAST`
都映射为 `GMEM_OOB`，错误读不提交数据。具体计数口径见 §13。

M5 对照中，`SK_COALESCE=0` 让每个 lane 独自成组。`SK_L1=0` 时只处理一笔事务，
旁路读从整行提取需要的区间，旁路写带字节使能，不分配缓存行。两种模式都先在
LSU 按 §5.5 检查整个请求的对齐和范围。

## 9. 主机接口

GPU 顶层做成标准 Vitis RTL kernel（`rtl/top/SK_afu.sv`）：

- `s_axi_control`（AXI-Lite）：`SK_ctrl`，寄存器表见 §5.6（参数、start/done、
  IMEM 装载口、STATUS、调试扫描口）。
- `m_axi_gmem`（AXI4）用于 512 位单拍行事务，默认最多 4 笔读在途，写回逐笔完成。
  地址为 `GMEM_BASE` 加核内 32 位偏移。
- `ap_clk` / `ap_rst_n`：Vitis 约定的时钟复位。

`SK_top`（`rtl/top/SK_top.sv`）= `SK_ctrl` + `SK_core` + AXI 主口，是仿真和上板共用的
一层；`SK_afu` 只是它的上板包装（把 testbench 专用的 shared memory 主机口 tie 掉、
接 512-bit 主口）。仿真里 `tb_top` 用 AXI-Lite 主机驱动 `SK_top`，走的就是板上的
主机流程，所以"寄存器映射 / IMEM 装载 / start-done 握手"在本地回归里就能验。

核里的指针是 32 位偏移，AXI master 把 `GMEM_BASE`（64 位设备地址）加到偏移上——上板时
BO 的地址可能超过 4 GB，而 ISA 的寄存器只有 32 位。目前只用一块 BO，所有 `PTR_*`
都是它内部的偏移（和 case 里用绝对偏移的写法一致，仿真里 base = 0）。

AXI 发送方拉高 `valid` 后，在与 `ready` 握手前保持它和负载不变。控制口与存储口
承担不同的工作。PCIe 上传 A、B、C 是从主机往 DDR 搬数据，核执行 LDG、STG 时走
板上的 AXI 主口。一次 PCIe 上传后可以发生多次核内读写。两个接口的字节数和等待
时间分别计量，见[上板复测](practice.md#28-单核选型与复测)。

## 10. 时钟与复位

- 核内使用单时钟域，同步复位、低有效。包装层端口为 `ap_clk`、`ap_rst_n`。
- U250 的 `ss_ucs/aclk_kernel_00` 驱动 `ap_clk`，在镜像和 XRT 中名为 `DATA_CLK`。
  同频对照请求 150 MHz。XRT 同时显示的 500 MHz `KERNEL_CLK` 对应 `aclk_kernel_01`。
  [独立实现](../syn/impl_afu.tcl)的 5 ns 约束用于比较核本身的时序余量。
- 所有跨模块信号必须寄存，规则见 [practice.md](practice.md) §1。

## 11. 开放问题

- `IF/ELSE` 和简单分支是否用 if-conversion（`SEL`/`@p`）替代 mask 序列，阈值和
  默认策略等写汇编器优化时再定。
- 要不要把 `IF/ELSE/ENDIF`、`LOOP` 这类结构化语法和 mask 寄存器分配做进汇编器——
  现在只做翻译、掩码序列手写；写起来太啰嗦再说。
- 汇编器静态检查（跨区域跳转、`BAR` 的 mask、掩码寄存器压力）——同上，先不加，
  靠代码审查和硬件运行时兜底。
- 掩码寄存器组只有 8 个：更深的嵌套要不要溢出到 shared、怎么溢出（软件阶段再定）。
- 是否需要 mask 零/非零之外的统一分支条件（v0.1 先不做，需要时再加指令）。
- `SHFL.IDX` 的取模：v0.1 的 `WARPSZ` 是 4/8（2 的幂），硬件用低位掩码就够；将来
  `WARPSZ` 不是 2 的幂时要真取模（比较链或除法器）。
- 当前默认 4 lane。R2 已把寄存器堆改成分布式 RAM。扩大到 8 lane 时要复查
  操作数选择、LSU 和布线延迟，按固定工作量比较每秒输出数及单位面积吞吐。
- IMEM 16 KB、shared 32 KB 是否够用：sgemm 64×64 的 A+B 正好占满 32 KB，再大的
  矩阵要分块（§12.11 的 bench 就是这么写的）。
- shared 的 bank 数等于 lane 数。默认 4 bank 下，原版 sgemm 转置 A 的代价在协作
  写入阶段，每条 `STS` 最多要分四轮。换一种线程到输出列的映射能让 A 保持行主序，
  内层同址读广播，详见 [R3 的分块实验](plan.md#r3-性能计数与基准程序)。
- [R4](plan.md#r4-取指与调度) 的四个 warp 已能填满纯算术的发射口。增加 warp 能否
  隐藏更多等待取决于访存并发和程序的工作分配。若想让一个 warp 在前一条执行完
  之前再发射，还要处理数据前递、分支和异常取消。
- [R5](plan.md#r5-共享内存与访存调度) 的共享和全局队列已分开。同一 warp 仍只有
  一个槽。若增加槽数，需要给返回数据和异常加上请求标识，scoreboard 也要能按目标
  单独清位。[R6](plan.md#r6-全局访存并发) 已让不同 warp 的全局缺失重叠。
- sgemm 是否需要 `MUL` 之外的整数除法，还是用移位/循环代替。
- 字节/半字访存什么时候加（v0.1 只做 32 位字）。
- 读缺失能重叠后，下一处瓶颈可能是写回。考虑写缓冲时还要处理同地址读的顺序、
  写错误的归属和 block 结束排空。先对比读写各自增加的周期，再决定是否值得。
- 流式写能否省掉写缺失的取行？以 1,024 项向量加为例，三个数组各占 64 行。
  full 共读 192 行，其中 128 行来自 A、B，另有 64 行为了写 C 而读入，结束再写回
  64 行。若要省下 C 的取行，需要证明整行所有字节都会被覆盖，或保留未写字节。
- ~~AXI 数据宽度~~（P6.2 已定）：master 直接做成 512-bit、一次一整行，不再需要
  位宽转换——上游请求本来就都落在一条 64 B 行内，压成 len=0 的事务最省。

## 12. 关键决策

### 12.1 自定义 32 位定长 ISA，不用 RISC-V

指令集完全自己设计，不背 RISC-V 兼容包袱，也不考虑高级编译器：kernel 手写汇编，
工具链只有汇编器和黄金模型。好处是编码、译码、汇编全部在掌控之中，
教学覆盖面完整；代价是没有现成工具链，汇编器和黄金模型必须在 P0 先写好。

### 12.2 去掉统一/标量通路

所有指令都在每条 lane 上执行，统一值靠冗余计算。好处是只有一条执行通路，
流水线和验证都简单；代价是地址计算、循环计数这类工作被重复执行 N 遍，
面积和功耗上有浪费。

### 12.3 控制流统一 + 汇编器管理 mask

分支只做 warp 级统一判断，v0.1 只有 mask 零/非零两种条件加无条件跳转；per-lane
条件只写谓词、只更新 mask。保存的 mask 值放在 GPR 里（全 lane 同一副本，由汇编器
分配和复用）；硬件只有执行 mask `M`，`.P`/`.PM` 类 mask 指令把谓词按 `p & M` 读、
之后做普通位运算（结果不强制 ⊆ `M`，`.PM` 还同拍写 `M`）。重汇聚由汇编器在 merge
点显式 `MREST`，循环用 mask 收窄 + "已退出 lane"掩码处理 `break/continue`；
`break/continue` 的支持范围由汇编器/语言决定，硬件不限制。`BAR` 要求完整 mask。

**好处**：硬件非常简单——没有重聚栈、没有重聚比较器、没有栈深限制、分支在译码级
就能解析；分歧的正确性主要落在生成出来的 mask 序列上，硬件可以做成一组很简单的
位运算。mask 值用 GPR 保存，不需要专用 mask 寄存器堆。

**代价**：mask 序列要手写——每个 `IF/ELSE` 大约几条 mask 指令、循环每轮几条，寄存器
压力也落在写 kernel 的人身上（`r24–r31` 八个掩码寄存器，不够就溢出到 shared，留到
软件阶段处理）；验证负担从硬件转移到"手写的 mask 序列"上，所以 §6 的模板和
`cases/kernels/` 里的例子就是规范，测试也跟着测这些序列。

具体做法（P0）：汇编器只做编码（`tools/src/asm.rs`，一行一条指令）；掩码序列按 §6 的
模板手写。`IF` 的 merge 用两条路径退出 mask 的 `MOR`，这样路径里的 break/continue
收窄不会被 merge 撤销。`.P` 的 `M` 只作用在谓词上（`p & M`），所以从比 `M` 宽的外层
mask 里删 lane 可以直接写（见 §6.4）；要交集就显式把当前 mask 当 `ra`。`M` 的写入者
是 `MREST`、`MCLR.P` 和 `.PM`。

### 12.4 两个地址空间、独立 load/store

shared memory（`LDS/STS`，16 位地址，片上 BRAM 多 bank）和 global memory
（`LDG/STG`，32 位地址，AXI4）各自独立编址，指令本身区分空间。好处是访存路径
清晰、不依赖地址译码；代价是两套访存指令和两套地址计算。

### 12.5 寄存器堆如何保留组合读

`FMA r31, r4, r3` 在 S3 同时读 `r4`、`r3` 和旧的 `r31`，调试口还可以读另一个
线程的任意寄存器。U250 的 BRAM 同步读，要满足这组端口需要复制存储并重新安排
读地址到达的时间。为保留现有流水线，[SK_regfile](../rtl/core/SK_regfile.sv)
给每个 `(warp, lane)` 分配一个 32 字 × 32 位的分布式 RAM，四个读口共用一套写入。
各 warp 独立写入，同一 warp 内共用写地址，每条 lane 单独决定是否写。

**换 block 时只清有效位。** 每线程的 `written_q[31:1]` 表示本 block 写过哪些字。
写入沿同时更新数据和对应的有效位，清零优先。四个读口都并行读数据和有效位，
无效则返回 0。`r0` 的有效位恒接 0，写入被丢弃。4×4 有 `16 × 32 × 32 = 16,384`
位寄存器数据，只需同时清 `16 × 31 = 496` 个有效位。RAM 里的旧比特可以保留，
直到该线程重新写入该字。

为什么有效位要分到每条 lane？看[双 block 用例](../cases/directed/regfile.s)里
warp 0 的前两个线程。每轮先按奇偶性给部分线程的 `r31` 赋初值，再执行乘加。

| 时刻 | lane 0 读 `r31` | lane 1 读 `r31` |
|---|---:|---:|
| block 0 执行完乘加 | 17 + 5 × 3 = 32 | 0 + 6 × 3 = 18 |
| block 1 开始 | 0 | 0 |
| block 1 仅奇数线程写初值 | 0 | 18 |
| block 1 执行完乘加 | 0 + 5 × 3 = 15 | 18 + 6 × 3 = 36 |

如果整个 warp 共用 `r31` 的有效位，lane 1 写初值时会让 lane 0 读到旧的 32，
结果就变成 47。另一个成本来自读口复制。Vivado 为四个组合读口保留数据副本，
写入要送到所有副本。还要经过有效位门控和 warp 选择，时钟余量需要用
[布线结果](plan.md#r2-寄存器堆)核对。移到 ASIC 时要根据可用的寄存器堆宏、
读写端口和布线成本重新取舍，FPGA 的 LUT 数无法直接换算成芯片面积。

### 12.6 起始配置 1 核 4 warp × 4 lane

warp 宽度直接决定寄存器堆、操作数网络、ALU、`SHFL` 交换网络和 shared bank 的规模。
P2 把核按 4/8/16 lane 各综合了一遍（`make synth`：xcu250、200 MHz 约束、到
`opt_design` 为止，只统计核本身）。

| lane | LUT | FF | URAM | DSP | WNS @200 MHz |
|---|---|---|---|---|---|
| 4 | 10104 | 4172 | 1 | 15 | −2.50 ns |
| 8 | 17675 | 8175 | 1 | 27 | −2.34 ns |
| 16 | 35831 | 16184 | 1 | 51 | −2.77 ns |

当时 16 KB IMEM 推断为 URAM，寄存器堆使用 FF 和选择器。这里及下两张表中的
WNS 均为综合后估计，布局布线可能改善或恶化余量。

P2 选择 **4 lane**。三个配置都没达到 200 MHz，瓶颈在当时的两级流水。
8 lane 已经使用 17.7K LUT，16 lane 的 35.8K LUT 超过当时的 30K 预算。
而且 P2 的访存每拍只服务一条 lane，加宽 warp 也会拉长单条访存指令的服务时间。

**P3 复议（拆成 5 级之后，同样的脚本、只统计核本身）：**

| lane | LUT | FF | URAM | DSP | WNS @200 MHz |
|---|---|---|---|---|---|
| 4 | 24463 | 18662 | 1 | 12 | +0.43 ns |
| 8 | 47471 | 36365 | 1 | 24 | +0.62 ns |
| 16 | 89665 | 71918 | 1 | 48 | +0.46 ns |

拆成 5 级之后，三个配置在 5 ns 约束下的综合后估计余量都转正了。
但面积按 lane 数近似线性长（大头是 FF 实现的寄存器堆读 mux + 每 lane 一套 ALU），
8 lane 已经 47K LUT，是当时 30K 预算的 1.6 倍。再加上访存还是一拍一条 lane，
lane 翻倍只会让每条 `LDS/STG` 更慢。所以仍然取 **4 lane**；要上 8 lane 的前提是
先降低寄存器堆成本并加入访存合并。两项改动分别在 R2 和 P5 完成。

**P5 至 R2 的 4×4 单核**　以下均为 `make synth SYN_LANES=4` 的 `SK_core` 口径，
在 `opt_design` 后统计，不含外层的 `SK_ctrl` 和平台。

| 阶段 | LUT | FF | BRAM | URAM | DSP | WNS @200 MHz |
|---|---|---|---|---|---|---|
| P5（64-bit master） | 32337 | 22093 | 16 | 1 | 12 | +0.538 ns |
| P6（512-bit master） | 33156 | 22652 | 16 | 1 | 12 | +0.523 ns |
| R1（正确性修复） | 33871 | 22765 | 16 | 1 | 12 | +0.341 ns |
| R2（LUTRAM 寄存器堆） | 19225 | 7300 | 16 | 1 | 12 | +0.433 ns |

P5 增加 L1、合并器和 AXI，面积超过最初 30K LUT 的预算。R2 仅改变寄存器堆，
整个 `SK_core` 比 R1 少用 14,646 个 LUT 和 15,465 个 FF，硬存储和 DSP 用量不变。
综合后最慢路径仍从 DSP 到执行结果寄存器。要判断读口选择逻辑加长了多少布线，
还要看带控制口的 `SK_afu` [独立布局布线报告](plan.md#r2-验收记录)。

### 12.7 内存层次分步走

P0–P4 只用 shared memory + 简单 AXI；P5 按"合并 > cache > bank"的收益顺序补：
先 coalescer（同一 cache line 的多条 lane 合成一次事务），再 L1（时间局部性），
最后 shared 多 bank（把"每拍一条 lane"变成"一轮一个 bank"）。每一步都留了开关
单独跑对照（§12.11），收益用实测数字确认，而不是靠直觉。

### 12.8 上板走 Vitis RTL kernel + XRT

Vitis RTL kernel + XRT 是 Xilinx 官方支持的上板路线，平台、shell 和驱动都有正式
发布包，不需要自己维护平台。代价是 GPU 顶层必须符合 AXI-Lite 控制 + AXI4 主 +
`ap_ctrl` 的约定（见 §9）。

### 12.9 谓词门控对齐 NV 风格：`@!p` + `CMP` 组合修饰

- `func` 从 7 位收到 4 位（每组最多 16 个编码）；省出的 bit29 做 `pinv`（`@!p`），
  bit31:30 保留。
- R/SR 格式有取反位，RI 没有（立即数 + pred 已经占满）：汇编器对 RI 上的 `@!p` 直接
  报错，要取反就写互补条件（`GE`↔`LT`、`NE`↔`EQ`、`GEU`↔`LTU`）。
- RI 维持 12 位立即数、**不**为了 `@!p` 收缩到 11 位（`ORI` 会够不到 bit11，`LI` 的
  三段拼装也得跟着改）：RI 上只支持 `@p`。
- `CMP` 的 `AND/OR/XOR` 修饰用**主操作码的子码**区分（类 `00` 的 `0100`–`0111`，
  `bop = op[1:0]`）：4 位 `func` 装不下 6 个条件 × 4 种修饰，而子码段还有空位。
- 好处：取反不占谓词号、写 kernel 少一条 `CMP`+`MANDN` 的绕行；硬件只多一个位和一条
  读改写路径。代价：子码多花 3 个；RI 上的 `@!p` 要用互补条件。
- 主操作码按"类 + 子码"重排（[§5.3](#53-编码格式)）：`op[5:4]` = 类、`op[3:0]` = 子码，
  新指令只在段内分配。`func` 的价值在于"同一段里的变体"（ALU 的 13 种、条件码、mask 的
  11 种），主操作码的类只回答"用哪个执行单元、什么格式"。
- 执行模型同步对齐 CUDA：`GRID_DIM` 生效、block 之间串行、新增只读 `S_BID`；`BLOCK_DIM`
  （主机写）就是 `blockDim.x`、`WARPSZ` 就是 `warpSize`、`BID` = `blockIdx`、
  `TID` = `threadIdx`。`BLOCK_DIM` 必须是 `WARPSZ` 的整数倍，不支持部分 warp，
  所以 `full` mask 仍然是常量、`BAR` 规则不变。

### 12.10 warp 协作指令：`SHFL` + `VOTE`

- `SHFL.IDX/UP/DOWN/BFLY` 做 warp 内 lane 间传值，`VOTE.ANY/ALL` 做谓词投票；两者都在
  R 格式里（`func` 选模式），不动访存和掩码单元。
- 修订 §5.1、§5.4 里"不提供 warp 级归约指令"的说法：改成"不提供 warp 级**数据**归约
  指令；归约由软件用 `SHFL.*` 按 log N 步搭"。理由：没有统一通路、warp 只有 4 条，
  走 shared 归约要两次全块同步；代价是执行级多一个 N×N lane 交换网络（N = 4 是每 lane
  一个 4:1 mux、N = 8 是 8:1），面积和时序压力随 N² 长，所以这条只在 `WARPSZ ≤ 8` 时
  划算，要综合实验（见 §12.6、§11）。
- `VOTE` 的结果落在 **GPR**（0/1、写所有 lane）而不是谓词：本 ISA 的统一分支
  `BRZ/BRNZ` 读 GPR，这样投完票不用再搬一次就能分叉；写所有 lane 是为了 lane 0 不在
  `M` 里时也能读到结果。硬件只是 `M & pred_word` 后面接一棵 OR/AND 树。
- 落地阶段：P4（和 mask 控制流单元同一批，见 [plan.md](plan.md)）。

### 12.11 内存层次实测（M5）

下表为 R1 的 `make m5` 复测，报告在 `build/m5/report.txt`。
`cases/bench/` 两个程序都使用 4×4、16 线程，AXI 读写各加 20 拍固定等待。
这是对照实验的假设值。`cycles` 包含主机轮询，IPC 分母取核内 `perf.cycles`。
R1 快照中名为 `axi_stall` 的字段统计 AXI 忙周期，R3 将该项更名为 `axi_busy`，见 §13。

- `base`：`SK_COALESCE=0`、`SK_L1=0`——每条 lane 一笔事务，P4 的行为；
- `coal`：只开 coalescer，L1 关；
- `full`：默认配置（coalescer + 16 KB 写回 L1）。

| 用例 | 配置 | cycles | IPC | AXI rd/wr 事务 | 总线字节 | AXI 忙周期 |
|---|---|---|---|---|---|---|
| vecadd_stream (n=1024) | base | 82537 | 0.050 | 2048 / 1024 | 196608 | 74752 |
| vecadd_stream (n=1024) | coal | 22633 | 0.184 | 512 / 256 | 49152 | 19456 |
| vecadd_stream (n=1024) | full | 15209 | 0.274 | 192 / 64 | 16384 | 8000 |
| sgemm64 | base | 1245157 | 0.559 | 8192 / 4096 | 786432 | 299008 |
| sgemm64 | coal | 1087461 | 0.641 | 2048 / 4096 | 393216 | 153600 |
| sgemm64 | full | 997617 | 0.698 | 768 / 256 | 65536 | 32000 |

读法：

- **口径**：master 是 512-bit、一次一整行，所以**总线字节 = 事务数 × 64**。这也解释了
  base 为什么这么亏：vecadd 每条 lane 的 4 B 读都要搬回一整行（64 B），
  2048+1024 笔事务 = 192 KB。
- **合并器**：连续访问（vecadd）读+写事务都正好降到 1/4；sgemm 的读也降到 1/4，
  但 C 的写是"每条 lane 一行"，四个地址跨四条 line，合并不了——写的事务数不变。
- **L1**：把 sgemm 的写从 4096 笔降到 256 笔（每行填一次、逐出时整行写回），总事务
  数再降 6 倍；vecadd 的工作集只有 12 KB，命中率没那么高（每条 line 第一次还是
  miss），但事务数仍是 base 的 1/12、总线字节 12 倍差距。
- **取舍**　与 base 相比，full 使两个程序的总线字节都减至 1/12，
  向量加加速约 5.43 倍，矩阵乘加速约 1.25 倍。矩阵乘还要在片上完成大量 `LDS` 和整数乘加，
  减少总线流量对这部分没有直接帮助。与 `9174663` 相比，R1 旁路读会多等一拍完成信号，
  base、coal 周期增加，换来读错始终可见。full 的向量加周期不变。

复现：`make m5`（三种配置各编一份 Verilator 模型，几秒钟）。

### 12.12 上板实测（P6）

U250 板卡（shell 4.1 + XRT 2.21.75），用的 bitstream 是
`build/u250_150/skein.xclbin`：**150 MHz、CU 钉 SLR2、数据走 `DDR[1]`**。
这是 P6 当时唯一把布线跑通的一条。同样的配置在 200 MHz（不钉 SLR / SLR0 / SLR2 / SLR3
四条）全部 `Kernel link failed to complete`；150 MHz 这条 1h39m 链完，
布线后时序 WNS **+0.012 ns**、WHS **+0.010 ns**（时序收敛）。原因见 practice.md §2.4。

| 测试 | 结果 | cycles | retired | 说明 |
|---|---|---|---|---|
| smoke（寄存器读写 + SHAPE） | PASS | — | — | SHAPE 读回 `0x0404`（4 lane × 4 warp） |
| vecadd n=1024（`cases/bench/vecadd_stream`） | PASS | 20474 | 4160 | 1024 个结果与主机参考逐位一致 |
| sgemm64（`cases/bench/sgemm64`） | PASS | 1016740 | 696616 | 4096 个输出全对（shared + BAR） |

读法：

- P6 板测对应旧程序。按同一核内计时范围，`9174663` 仿真为向量加 15,199 拍、
  矩阵乘 997,613 拍。板上周期更高，固定等待模型未包含真实平台上全部的访存开销。
  这些板测数据不能替代 R1 或后续版本的新板测。
- sgemm 的 IPC ≈ 0.685（696616 / 1016740），与当时仿真 full 配置的 0.698 接近。
  还需要区分发射空拍、共享内存冲突和全局访存等待，才能确定哪一部分值得优先优化。
- 上板前必须让卡跑在 **xdma shell** 上（flash 里装的是 base 平台），步骤见
  practice.md §2.6；shell 是**易失**的，重载驱动/重启后会回到 base，要重装一次。

### 12.13 从独立布线到完整平台（R7）

单核讨论有三个不同的边界。CU 是 `SK_afu_1`，包括 SIMT 核、缓存和 AXI 端口。
把它接入平台后，用户分区还要放控制、互连和内存子系统。全设计再加上静态区。
比较 lane 数和 warp 数时看 CU，改变 DDR 通道时还要看后两层。

**以 SLR2 接 DDR[1]、150 MHz 为例**　用 Vivado 2022.1 重新打开三个完整链接的
布线检查点。每个核都在 SLR2，且最慢的核内路径两端也都在 SLR2。延迟单位为 ns。

| 形状 | CU LUT | 用户分区 LUT | 全设计 LUT | CU 建立余量 | 逻辑 + 布线 | 核内最慢建立路径 |
|---|---:|---:|---:|---:|---:|---|
| 4×4 | 13,543 | 41,738 | 98,553 | +1.007 | 3.346 + 2.202 | DSP 内部寄存器 → EX/WB |
| 4×8 | 18,504 | 46,764 | 103,579 | +0.593 | 0.446 + 5.332 | L1 响应 → LUTRAM 寄存器堆写数据 |
| 8×4 | 24,423 | 52,669 | 109,484 | +0.622 | 0.166 + 5.425 | IF/ID 指令位 → ID/EX 的 ALU 操作码 |

**怎样判断该在哪里加流水**　8×4 的[独立实现](plan.md#r71-固定工作量与独立布线)
最慢路径经过 DSP。完整平台上，`ifid_insn_q[25]` 到 `idex_ctrl_q.alu_op[3]` 的一个
副本只过一级 LUT6，数据路径却长达 5.591 ns。其中 5.376 ns 花在扇出为 59 的第一段网，
整条路径布线占 97%。在这个实现点，先看指令位的负载分布、寄存器复制及其放置位置。
给乘法器再加一级会改变相关指令的等待时间，对这条控制线没有直接帮助。

**读报告也要选对范围**　三个设计的全局建立余量都是 +0.057 ns，最慢路径在 PCIe
静态区。4×8 的 `DATA_CLK` 同时钟组只有 +0.454 ns，路径在 SmartConnect 的主机侧 S00。
只筛选 CU 才得到上表的 +0.593 ns。全设计、时钟组、核内三种余量回答的问题不同。
换频率会改变综合和布局布线，不能用一次布线的余量直接推算另一次链接能达到的频率。

**只改 DDR 通道，再找一次关键路径。** 同一份 8×4 的 `.xo` 仍放在 SLR2，改接
DDR[2]。SmartConnect 中接 CU 的 S01 端口内部级从 1,278 个跨区负载降到 0。
此时核内最慢路径又换了位置，在[访存合并器](../rtl/mem/SK_coalescer.sv)内从
`mask_q[0]` 到 `last_beat_q[0]`，逻辑 1.769 ns、布线 3.994 ns、建立余量 +0.797 ns。
同一段 RTL 的不同布局可以指向不同的优化方向。先复核多份[布线结果](r7/paths.csv)，
再决定改哪一级。新通道还要在用户分区放一套 DDR 控制器。对 8×4 来说，换通道增加
19,119 LUT，满载行主序矩阵乘的核内吞吐增加 4.3%。见[上板取舍](plan.md#r73-上板与单核取舍)。

**把同一份 8×4 的核重新链接到 200 MHz。** 两条核内最慢建立路径都落在 lane 3，
经过[整数乘加和结果选择](../rtl/core/SK_alu.sv)，到 EX/WB 寄存器。前一次实现里的
取指控制线和合并器都没有排在第一位。可以在 `timing.rpt` 中搜索
`exwb_data_q_reg[3][29]` 和 `exwb_data_q_reg[3][30]`，核对起点、终点和中间的网。

| 数据口 | 起点 → EX/WB 终点位 | 逻辑 + 布线 (ns) | 时钟偏斜 (ns) | CU 建立余量 (ns) |
|---|---|---:|---:|---:|
| DDR[1] | ID/EX 操作数 A 的寄存器副本 → 位 29 | 3.174 + 1.661 | −0.066 | +0.065 |
| DDR[2] | DSP 内部 B 输入寄存器 → 位 30 | 3.166 + 1.562 | −0.175 | +0.063 |

**为什么数据走得更快，余量反而更小？** DDR[2] 的数据通路短 0.107 ns，但目的端
相对源端的时钟又早到 0.109 ns，可用时间也缩短了。按这份报告的符号，要求的周期
为 4.999 ns，时钟不确定度扣除 0.058 ns，目的触发器的建立时间项给要求时刻加
0.025 ns。于是 DDR[2] 的余量为 `4.999 − 4.728 − 0.175 − 0.058 + 0.025 = 0.063 ns`。
偏斜已包含公共时钟路径的悲观量修正，不再另算一次。也可以直接读要求时刻
12.611 ns 和到达时刻 12.548 ns，两者相减得到同一结果。

若继续提高核频，可以试着在乘法到写回之间插入寄存器。这样也会推迟相关指令可读到
结果的时间。应先用[单 warp 和四个 warp 的对照](practice.md#19-多-warp-流水线的实现注意)
测量多出的等待，再以布线后实际频率换算总用时。当前实现没有为此增加流水级。

### 12.14 给双核的乘法器加一级寄存器会更快吗

在 R8 的 `dual-22-200` 中，全设计最慢建立路径从 CU1 的 lane 5 出发。打开
`audit/timing.rpt`，搜索 `exwb_data_q_reg[5][31]/D`。从 DSP 的 B 输入寄存器出发，
经过两颗相邻 DSP 的级联、进位链和 LUT，最后到 EX/WB 的第 31 位。17 级逻辑共
3.251 ns，布线 1.489 ns。要求时刻 12.491 ns，实际到达 12.442 ns，余量只剩
0.049 ns。可以从[整数乘法和乘加](../rtl/core/SK_alu.sv)沿
[`alu_r → x_data → exwb_data_q`](../rtl/core/SK_core.sv)追到这个寄存器。
在这个设计里，给 DDR 多接一条通道无法直接缩短这段组合运算。

先在纸上排一次周期。假设四个 warp 都在做普通算术，每个 warp 的下一条指令
都依赖上一条的结果，忽略启动和尾部排空。当前每个 warp 间隔 4 拍就能再发射，
四个一起每拍发射一条。增加一级时有两种排法值得验证。

- **把释放 `warp_busy` 也推迟一拍。** 若每个 warp 必须等 5 拍才能再次发射，
  四个 warp 的发射率上限变成每拍 4/5 条。要追平原来的 200 MHz × 1 条/拍，
  新频率就要达到 250 MHz。这是特定指令流的收支平衡点，不能拿来预测整张矩阵的用时。
- **仍在原执行级决定下一 PC 和释放时机。** 第 0 拍发射的乘法原本第 4 拍提交，
  延到第 5 拍后，下一条仍可第 4 拍发射、第 6 拍读寄存器。从这对指令看，
  数据来得及。还要检查新一级的有效位、warp 号、目的寄存器、写掩码、异常和
  退出顺序。若只有乘法慢一拍，还要解决它与下一条短指令同拍提交时的端口冲突。

两种排法都只是设计推演。比较候选实现时，用同一任务的实际周期数除以收敛后的
频率，再检查多出来的寄存器和控制逻辑占用。复制计算单元时，每份代价都会跟着复制。

## 13. 性能计数器

先选定工作量和计时范围。例如 64×64 整数矩阵乘需要 `64³ = 262,144` 次有效乘加。
用这个数除以核内周期可比较同频下的计算吞吐。`retired / cycles` 是每拍退休的
warp 指令数（IPC），包括地址计算、循环分支和同步。优化程序会改变这个分子。

[SK_ctrl](../rtl/top/SK_ctrl.sv) 在一次 launch 的第一个 block 启动时清零。
[SK_core](../rtl/core/SK_core.sv) 输出事件，[SK_perf](../rtl/perf/SK_perf.sv)
只在 `S_RUN`、`S_FLUSH`、`S_DRAIN` 更新。跨 block 峰值取最大，其他项取和。去掉主机装载、轮询
和 block 间的启动空档。`done` 后冻结，读回再启动下一次。计数器均为 32 位无符号数，
溢出会回绕。lane 计数、在途积分和整行计数都可能每拍加多于 1，长任务按最快的计数器缩短窗口。

### 13.1 每拍只分到一类

`S_RUN` 时先看有没有发射。没有发射时，只看仍处于 RUN 的 warp，按 `warp_busy`
和 `warp_wait` 分组。前者在主流水里，后者重发后等访存完成。完成当拍清除
等待标志，下一拍即可重新竞争发射。
某些 warp 在等数据、其余 warp 在流水里时，统计为混合空拍。这样不会因轮询起点改变归因。
`BAR` 等待中的 warp 不参与分组。所有 warp 都离开 RUN 后，释放屏障或检测结束仍需一拍。

```text
cycles = issued + stall_pipe + stall_mem + stall_mixed + stall_no_warp
       + flush_cycles + drain_cycles
replay = replay_dep + replay_slot + replay_fence
```

正常结束还满足 `issued = retired + replay` 和 `drain_cycles = 0`。所以能把整个
launch 的发射数拆成退休数和重发数。单拍看，发射、译码重发和退休属于不同流水级，
可能同时发生。异常会丢弃在途指令，不能再用退休和重发还原发射数。
[工程手册](practice.md#191-用波形核对计数)中有同拍发射和重发的例子。

### 13.2 调试扫描地址

下表的地址是写入 `DBG_ADDR` 的值，随后读 `DBG_DATA`，见 §5.6。
仿真与 XRT 主机共用[地址表](../sw/runtime/skein_abi.h)。R3 保留 `0x30–0x52`
的位置，旧快照把 `0x3e` 标成了 `axi_stall`。比较历史结果时该项对应现在的 `axi_busy`。

| 地址 | 快照字段 | 何时计数 |
|---|---|---|
| `0x30` | `cycles` | 上述三个核状态，每拍一次 |
| `0x31–0x33` | `issued`、`retired`、`replay` | 调度发射、有效无故障指令提交、译码要求重发，单位为 warp 指令 |
| `0x34` | `barriers` | 全块屏障放行一次 |
| `0x35` | `stall_no_warp` | 无发射且没有处于 RUN 的 warp |
| `0x36` | `lsu_busy` | 至少一个 warp 的请求槽被占用，包含正在服务的请求 |
| `0x37–0x39` | `lds_txn`、`sts_txn`、`lds_replay` | 非空共享读、写请求完成数，及读的额外 bank 轮数 |
| `0x3a–0x3b` | `axi_rd_txn`、`axi_wr_txn` | AR 握手，或同一笔写的 AW 与 W 均已握手。外部每笔占 64 B 数据宽度 |
| `0x3c–0x3d` | `axi_rd_beats`、`axi_wr_beats` | 以 8 B 为单位。L1 成功接收整行读或 AW、W 均握手时加 8，旁路按实际拆包或组包的 beat 加 1 |
| `0x3e` | `axi_busy` | 地址或写数据待握手、有读或写在途、或写完成通知尚在寄存器中。R6 已移除适配器内的串行搬运 |
| `0x3f–0x43` | `l1_rd_hit`、`l1_rd_miss`、`l1_wr_hit`、`l1_wr_miss`、`l1_wb` | 按送入 L1 的行请求计命中和缺失，另计替换与结束时的脏行写回请求 |
| `0x44–0x52` | `class[0..14]` | 15 类退休指令，与黄金模型 `op_counts` 逐类核对 |
| `0x53` | `active_lanes` | 退休时累加这条指令执行前有效掩码中的 1 的个数 |
| `0x54` | `sts_replay` | 共享写的额外 bank 轮数 |
| `0x55–0x57` | `stall_pipe`、`stall_mem`、`stall_mixed` | 无发射且 RUN warp 仅在流水中、仅在等访存、两类都有 |
| `0x58–0x59` | `flush_cycles`、`drain_cycles` | 结束时扫描和写回 L1 的周期，异常后排空旧请求的周期 |
| `0x5a` | `axi_stall` | 外部五个通道任一出现 `VALID && !READY`，同拍最多一次 |
| `0x5b` | `axi_resp_wait` | R 或 B 通道 `READY && !VALID`，核已准备接收且响应尚未出现 |
| `0x5c–0x5e` | `replay_dep`、`replay_slot`、`replay_fence` | 按优先级归为寄存器依赖、访存槽被占用、`BAR` 或 `EXIT` 前未排空 |
| `0x5f` | `fma_lanes` | 只对退休的整数 `FMA` 累加有效 lane 数 |
| `0x60–0x62` | `axi_rd_sum`、`axi_rd_peak`、`axi_rd_active` | 每拍累加已握手 AR 减已握手 R 的差，记录峰值，以及差大于零的周期数 |
| `0x63–0x64` | `mshr_sum`、`mshr_peak` | L1 未收 R 的缺失记录项数的逐拍和、峰值。关闭 L1 时为零 |
| `0x65` | `mshr_full` | 所有缺失项都在用，包括暂时没有新请求的拍 |
| `0x66` | `mshr_block` | 前端已经到 `F_MISS`，同时没有空项 |
| `0x67` | `l1_set_block` | L1 前端空闲且上游有请求，但同索引仍在填充或合并写数据 |

### 13.3 哪些数能相加

- **有效 lane**　可门控的指令取 `M` 与指令门控谓词的交集，其他指令取执行前的
  `M`。只有支持取反的编码能用 `@!p`，访存指令需要在比较时反转条件。`SEL` 的谓词
  用来选值。控制、掩码和投票指令也按此口径统计，即使结果会广播。
  因此 `active_lanes / (retired × NUM_LANES)` 描述掩码利用率，不能据此推算 DSP 利用率。
- **重发和分轮**　[scoreboard](../rtl/sched/SK_scoreboard.sv) 发现读写未就绪的 load
  目标而要求重发时，优先记 `replay_dep`，即使访存槽也满了。[LSU](../rtl/core/SK_lsu.sv) 内部
  每个 bank 每轮服务一个不同的字。同址读广播、同址写去重。非空请求的额外轮数等于
  各 bank 中不同字数的最大值减一。等待写口不会多算一轮。空掩码的访存仍可退休，
  共享请求数和额外轮数均为零。内部多轮不需要把同一条指令重新发射。
- **总线等待**　等待旧 R 的同时，下一笔 AR 也可能被反压。只能保证
  `max(axi_stall, axi_resp_wait) ≤ axi_busy ≤ cycles`。多个读的等待区间也会重叠。
  LSU、AXI、L1 都能和发射或收尾重叠，不能把它们再加进 §13.1。
- **在途读**　以上升沿前的值计数。若 AR 在第 62 拍、R 在第 143 拍握手，就给
  `axi_rd_sum` 贡献 `143 − 62 = 81`。除以 `axi_rd_txn` 得平均读延迟，除以
  `axi_rd_active` 得有读在途期间的平均并发数，除以 `cycles` 得全程平均并发数。
  分母为零时没有相应样本。整段程序的读、写带宽分别为 `64 × 对应事务数 / cycles` B/拍。
- **片上占用**　L1 提前预留位置，地址寄存器至少占一拍。正常执行、AR 从不被反压时，
  `mshr_sum = axi_rd_sum + axi_rd_txn`。队列占满时若没有新缺失，`mshr_block` 仍为零。
  [R6 实验](plan.md#r6-验收记录)同时测量占满和实际阻塞。

[对拍工具](../tools/src/bin/skein-case.rs) 每次都校验互斥周期、重发分类和忙周期边界。
正常结束再比对[黄金模型](../tools/src/golden.rs)能独立计算的退休、屏障、活跃 lane、
共享请求和分轮。`--stats` 控制打印，测量和校验始终开启。计数方法见
[R3 验收记录](plan.md#r3-验收记录)，取指对照见 [R4 验收记录](plan.md#r4-验收记录)，
访存重叠见 [R5 验收记录](plan.md#r5-验收记录)。
