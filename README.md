# Skein

Skein 是一个从零手写的小型 SIMT 处理器（GPGPU），目标是把 FPGA 加速器的完整流程走一遍：
指令集定义 → RTL 实现 → 仿真验证 → 时序/面积收敛 → Alveo U250 上板。

指令集是自己设计的 32 位定长 ISA，不依赖现成编译器；kernel 用手写汇编，配一个
汇编器和一个黄金模型。ISA 编码已经冻结（[design.md](docs/design.md) §5）；汇编器、
黄金模型和测试在 `tools/`（Rust），核在 `rtl/`（默认 4 lane × 4 warp、5 级流水、
非阻塞访存），两者用同一份程序逐寄存器对拍。P6 曾在 U250 上以 150 MHz 跑通。
R1 加入了[连续启动、协议和扩展形状验证](docs/plan.md#r1-验收记录)。
R2 改用 [LUTRAM 寄存器堆](docs/plan.md#r2-寄存器堆)，保留三个组合读口和独立调试读口。
R3 加入[性能计数与固定工作量基准](docs/plan.md#r3-性能计数与基准程序)，
用五版整数矩阵乘演示寄存器复用、共享内存分轮和全局写合并。
R4 [缩短取指流水](docs/plan.md#r4-取指与调度)，普通指令的同一 warp 发射间隔从
5 拍减到 4 拍。4 个 warp 已能填满纯算术的发射口。
R5 [分开调度共享和全局访存](docs/plan.md#r5-共享内存与访存调度)。共享内存每拍能接一轮，
另一条 warp 等 DDR 时仍可读写。4×4 混合程序在 AXI 额外延迟 20 拍时从 18,317 拍降到
16,317 拍。
R6 [允许不同 warp 的 L1 缺失重叠](docs/plan.md#r6-验收记录)，默认保留 4 个缺失记录项
（MSHR）。4×4 跑相同的独立行向量加，AXI 额外延迟 80 拍时，从 1 项到 4 项，
核内周期从 21,746 降至 12,545。四个 warp 若访问同一行，实际读峰值仍是 1。
这些周期来自 RTL 仿真。

[R7](docs/plan.md#r73-上板与单核取舍)在 U250 上实测了三个形状、两个 DDR 通道。
同为 150 MHz、SLR2、DDR[2]，8×4 用满 32 线程做 64×64 分块整数矩阵乘。
[每个 warp 独占输入、输出缓存行](docs/plan.md#矩阵乘的缓存行分工)，再
[提前读共享内存](docs/plan.md#提前读共享内存和多驻留-warp)，核内 512.98 µs，
含 PCIe 传输的热启动 555.19 µs。核内吞吐为默认 4×4 的 1.74 倍，按 CU 的 LUT 数
折算为 0.96 倍。每个 warp 独占一行的向量加由 4×8 领先。
三种形状共用一套 RTL，打包时选择 lane × warp。

8×4 还在两个通道上分别跑通了 [200 MHz 的完整平台](docs/plan.md#200-mhz-的完整链接)。
32 线程、DDR[2]、`layout_sched` 的矩阵乘核内 **395.82 µs**，端到端 **436.30 µs**。
[变频对照](docs/plan.md#核频提高三分之一能快多少)中，同一程序的核内吞吐提高
29.6%，普通向量加则提高 14.7%。另两种形状只做了 150 MHz 的完整平台实测。

[R8](docs/plan.md#r8-多核与多通道)在链接时放入两个 8×4 计算单元。主机按完整 block
[划分任务](docs/design.md#561-多个-cu-之间怎样分工)，每个 CU 有独立的缓存和 1 MiB 窗口。
在 16 份实测镜像中，200 MHz、两核放在 SLR2 共享 DDR[2]，跑 16 张 64×64 整数矩阵乘
从启动到完成 **3.187 ms**，吞吐为同频单核的 **1.990 倍**，计入主机传输为
**3.472 ms**。两核放在 SLR1 共享 DDR[1] 用 3.246 ms，用户分区节省 19,288 LUT。
见[选型与实测数据](docs/plan.md#r8-验收记录)和[上板复测步骤](docs/practice.md#213-双核分工与多通道复测)。

## 快速上手

本地回归使用 GNU Make、Bash、Rust/Cargo、Verilator、C++17、Python 3.8 以上、
`unzip` 和 `sha256sum`。综合与真实打包另需 Vivado 和 Vitis。

```bash
make test                                                        # Rust 测试：ISA + kernel
make asm SRC=cases/kernels/vecadd/vecadd.s                       # 汇编成 build/vecadd.bin
make sim SRC=cases/kernels/vecadd/vecadd.s ARGS="--trace"        # 在黄金模型里跑
make sim SRC=cases/kernels/vecadd/vecadd.s ARGS="--help"         # 两个工具的完整选项（clap 生成）
make rtl-sim                                                    # 把 cases/ 逐个送进 RTL 和黄金模型对拍
make regfile                                                    # 寄存器堆独立检查，包含清零、掩码写和四路组合读
make protocol                                                   # 连续启动、AXI 背压、读写注错
make lsu                                                        # 含 bench，逐拍检查分轮、同时写回、写口争用与屏障
make lsu-xsim                                                   # 可选，Vivado 四态仿真，检查空拍和四路同拍完成
make shapes                                                     # 检查 4×4、4×8、8×4 的线程编号、寄存器及访存掩码
make build-check                                                # 用工具替身验证构建失败和重复打包
make tb-trace                                                   # 编译带 FST 波形的模型（手动跑 tb_core_trace）
make wave CASE=cases/directed/sum.toml                          # 跑单个 case，波形 dump 到 build/sum.fst
make synth SYN_LANES=4                                           # Vivado 独立综合到 opt_design
make impl                                                       # Vivado 独立布局布线 SK_afu，默认 4×4、5 ns
make m5                                                          # M5 对照：base / coal / full 三种内存配置
make mshr                                                        # 4×4 对比 1、2、4 项，检查并发、背压、错误与重启
make bench                                                       # 4×4 运行 16 个程序，扫描三档 AXI 延迟，另验随机矩阵
make fetch                                                       # 包含 bench，逐拍检查 1–4 个活跃 warp 的发射
make bench-4x8                                                   # 4×8，比较 16 和 32 线程平分同样的工作
make bench-8x4                                                   # 8×4，同样跑 16 和 32 线程
make -j3 bench-shapes                                            # 三种形状共 240 组计时、25 组随机输入
make -j3 bench-layout                                            # 分开测量 A、B 读入、C 写出分工和共享读调度的收益
make -j3 board-check                                             # 包含 bench-shapes 和 bench-layout，无需 XRT 和板卡
make grid-check                                                  # 单双核分工、尾块、BO 边界、脏行替换和板测检查器，无需板卡
python3 sw/tests/replay_board.py build docs/r7/board.csv build/replay-r7  # 用 R7 板测重放 RTL，需先做 board-check
make -j4 regress                                                # Rust、RTL lint、对拍、协议、形状、取指、访存、基准和构建检查
```

完整的打包、链接、板测命令见[工程手册 §2.8](docs/practice.md#28-单核选型与复测)。
用同一份 `.xo` 比较 150 MHz 和 200 MHz 见[工程手册 §2.12](docs/practice.md#212-固定形状比较核频)。
单核和双核的固定工作量比较见[工程手册 §2.13](docs/practice.md#213-双核分工与多通道复测)。
下面以 R7 的 8×4、SLR2、DDR[2] 同频实验为例。先在 Vitis 2022.1 环境中链接，
再按手册将已检查的镜像、清单和对拍过的输入放到板卡机。每次复测都用新的结果目录。

```bash
# 编译机
./syn/u250/build_xo.sh build/u250-r7/8x4 --shape 8x4
XO="$PWD/build/u250-r7/8x4/SK_afu.xo" FOREGROUND=1 KERNEL_FREQ=150 \
    ./syn/u250/build_xclbin_alt.sh build/u250-r7/8x4-d2 syn/u250/link_slr2_ddr2.cfg --save-temps
python3 syn/u250/check_link.py build/u250-r7/8x4-d2
make -j3 board-check

# 板卡机，已加载 XDMA shell
./sw/runtime/build.sh
python3 sw/tests/board_bench.py build/u250-r7/8x4-d2 build build/board-r7/8x4-d2
python3 sw/tests/board_bench.py build/u250-r7/8x4-d2 build build/board-layout/8x4-d2 --layout
python3 sw/tests/board_bench.py build/u250-r7/8x4-d2 build build/board-schedule/8x4-d2 --schedule
```

第一次看流水线，运行 `make fetch` 后对照 `build/fetch/warp1.csv` 和
`build/fetch/warp4.csv`。两份记录中 W0 都在第 0、4、8 拍发射，看看中间三拍谁在工作。
[工程手册](docs/practice.md#19-多-warp-流水线的实现注意)还给出了沿波形跟踪 PC 和指令的方法。

`make bench` 生成 `build/bench/report.md` 和 `report.csv`，固定 16 线程和工作量，
用 `perf.cycles` 计算核内吞吐。`make bench-4x8` 的两份报告在
`build/bench-4x8/16/` 和 `build/bench-4x8/32/`，8×4 的路径同理。
`make bench-shapes` 汇总到 `build/bench-shapes/report.md` 和 `report.csv`。读报告时可跟着
[波形示例](docs/practice.md#191-用波形核对计数)区分发射空拍、译码重发和可重叠的访存等待。

执行 `make lsu` 后，对照[两条 warp 的程序](cases/directed/lsu_overlap.s)查看
`build/lsu/lsu_overlap-20.csv` 和 `lsu_overlap-2.csv`。前者第 47 拍 W0 收到 R，W1 完成
第三次共享读。后者第 31 拍两个 warp 一起写回。见[工程手册](docs/practice.md#192-两条-warp-怎样共用写口)。

执行 `make mshr` 后，打开 `build/mshr/report.md`，比较原程序 `vecadd_stream` 和
[每个 warp 独占一行的版本](cases/kernels/vecadd/lines.s)。再对照 `build/mshr/1/lines.csv`
和 `build/mshr/4/lines.csv` 的 `ar`、`r`、`pending` 列，数一数[第一笔数据回来前还能发几笔读](docs/practice.md#193-怎样量出真实在途数)。
同样的办法也能解释[为什么矩阵乘少执行一万条指令，周期几乎没变](docs/practice.md#210-让每个-warp-独占缓存行)。

执行 `make grid-check` 后，用 `build/grid/lines/report.csv` 对照相同输入、不同分块的向量加。
读写行数完全一样时，为什么多跑一个 block 还能更快？可以从[一次写回阻塞下一笔读](docs/design.md#821-一样的流量为什么耗时不同)开始看。

`make rtl-sim` 默认对拍 52 个用例。测试台通过 AXI-Lite 写入程序和参数、启动、
轮询完成并读回状态。每项结果的 `cycles` 包含轮询开销。加 `--stats` 可看核内
周期和[计数明细](docs/design.md#13-性能计数器)。

```bash
cargo run --manifest-path tools/Cargo.toml --bin skein-case -- \
    --rtl-tb build/obj_core/tb_core --stats --axi-latency 20 cases/kernels/memory/mixed.toml
```

## 目标

- 一个真正能跑的 SIMT 处理器：多 warp、warp 调度、mask 管理的分歧与重聚、屏障、访存合并。
- 完整闭环：黄金模型 → Verilator 仿真 → Vivado 综合 → Vitis RTL kernel → XRT 上板。
- 每个阶段结束时都有一个能演示的结果。

## 不做什么

图形管线、虚拟内存、精确异常、多核一致性、原子操作；张量单元留到 P7。
暂时不做高级编译器（控制流和 mask 序列手写）、不做统一编址、不做字节/半字
访存、不做多级 cache（P5 只有一个 16 KB 的 L1）。取舍理由记在[设计说明书](docs/design.md)。

## 文档

| 文档 | 内容 |
|---|---|
| [docs/design.md](docs/design.md) | 设计说明书：ISA、执行模型、mask 控制流、存储、关键决策 |
| [docs/plan.md](docs/plan.md) | 研发计划、验证方法、R1–R8 进度和历史板测 |
| [docs/practice.md](docs/practice.md) | 工程手册：RTL 编码规范、U250 上板 |

## 目录结构

```
rtl/       可综合 RTL。lib/ 通用原语，core/ 译码执行提交、LSU 与 SK_core，sched/ warp
           调度与 scoreboard，mem/ IMEM、4 bank shared、coalescer、16 KB L1 与
           512-bit AXI4 master，top/ 主机接口（SK_ctrl）与上板壳（SK_top / SK_afu）；
           SK_config.vh 是全局参数，SK_pkg.sv 是公共类型
tools/     Rust 工具链（一个 cargo crate）：src/isa.rs 编码定义、src/asm.rs 汇编器
           （一行一条指令）、src/golden.rs 黄金模型、src/case.rs 用例加载、
           src/bin/ 里的 skein-asm / skein-run / skein-case（命令行用 clap）、
           tests/ 测试
cases/     用例：程序 + launch 形状 + 初态 + 比对窗口，golden 和 RTL 共用（*.toml）；
           directed/ 定向、errors/ 错误码、kernels/<kernel>/ 按 kernel 分目录
           （kernel 汇编源码和它的用例放一起）、bench/ 包含 M5 负载和 R3 基准程序生成器
tb/        Verilator testbench：tb_top = AXI-Lite 主机 + SK_top（控制 + 核）+
           tb_axi_mem（AXI 从机 + 内存模型），tb_core.cpp 喂输入、跑、dump 状态；
           --print-shape 报核的形状，skein-case 用它决定哪些 case 能跑
syn/       synth_core.tcl 按 lane 数综合 SK_core，impl_afu.tcl 对 SK_afu 独立布局布线，
           u250/ 提供 Vivado 打包和 Vitis 链接脚本
sw/        主机程序：runtime/skein_run.cpp 是 XRT 上板驱动（写寄存器跑 vecadd/sgemm 并
           和主机侧参考值比对），tests/ 放上板用例
```

每个文件在对应阶段创建，清单见 [docs/plan.md](docs/plan.md)。

## 命名

RTL 模块前缀 `SK_`，文件名与模块名一致（例如 `SK_scoreboard.sv`）。
