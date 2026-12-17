# Skein 顶层入口。阶段划分和验收标准见 docs/plan.md。
CARGO  ?= cargo
SRC    ?= cases/kernels/vecadd/vecadd.s
BUILD  ?= build
ARGS   ?=
K      ?=
VIVADO ?= $(firstword $(wildcard /tools/Xilinx/Vivado/*/bin/vivado) vivado)
SYN_LANES ?= 4 8 16
IMPL_SHAPES ?= 4x4
IMPL_PERIOD ?= 5.000
IMPL_MSHRS ?=
IMPL_DIR := $(BUILD)/impl/$(IMPL_PERIOD)ns$(if $(IMPL_MSHRS),/mshr$(IMPL_MSHRS))
IMPL_JOBS := $(addprefix impl-,$(IMPL_SHAPES))
KERNEL := $(basename $(notdir $(SRC)))
RTL_SRCS := rtl/SK_pkg.sv $(wildcard rtl/lib/*.sv rtl/core/*.sv rtl/mem/*.sv rtl/sched/*.sv rtl/perf/*.sv rtl/top/*.sv)
RTL_HEADERS := $(wildcard rtl/*.vh)
MEM_MODES := base coal full
MEM_DEFS_base := -DSK_COALESCE=0 -DSK_L1=0
MEM_DEFS_coal := -DSK_COALESCE=1 -DSK_L1=0
MEM_DEFS_full :=
MSHR_DEPTHS := 1 2 4
MSHR_JOBS := $(addprefix mshr-,$(MSHR_DEPTHS))
$(foreach d,$(MSHR_DEPTHS),$(eval MEM_DEFS_mshr$(d) := -DSK_L1_MSHRS=$(d)))
CORE_CHECKS := tb/tb_fetch_checks.sv tb/tb_lsu_checks.sv tb/tb_global_checks.sv
TB_SRCS  := tb/tb_top.sv tb/tb_axi_mem.sv tb/tb_axil_host.sv $(CORE_CHECKS)
PROTOCOL_SRCS := tb/tb_protocol_checks.sv $(CORE_CHECKS) tb/tb_protocol.cpp
TB_DEPS  := $(RTL_SRCS) $(RTL_HEADERS) $(TB_SRCS) tb/tb_core.cpp sw/runtime/skein_abi.h Makefile
RTL_TOP  ?= SK_core
TB_TOP   ?= tb_top
RTL_TB   := $(BUILD)/obj_core/tb_core
RTL_TB_TRACE := $(BUILD)/obj_core_trace/tb_core_trace
EXTRA_SHAPES := 4x8 8x4
EXTRA_BENCH := $(addprefix bench-,$(EXTRA_SHAPES))
CASES    ?= cases
CASE     ?=
WAVE     ?= $(BUILD)/$(basename $(notdir $(CASE))).fst

.PHONY: help asm sim test lint rtl-lint rtl-sim regfile lsu protocol shapes build-check tb-trace wave synth impl $(IMPL_JOBS) m5 m5-prepare regress clean
.PHONY: mshr $(MSHR_JOBS) mshr-prepare bench bench-prepare bench-shapes bench-shapes-prepare fetch lsu-xsim
.PHONY: $(EXTRA_BENCH) $(addsuffix -prepare,$(EXTRA_BENCH)) bench-layout board-check grid-check

help:
	@echo "make asm [SRC=...]   汇编 kernel 到 $(BUILD)/<kernel>.bin"
	@echo "make sim [SRC=...]   先汇编再用黄金模型跑，ARGS 透传（--trace/--set ...）"
	@echo "make test            跑 Rust 测试（ISA / lowering），K 过滤关键字"
	@echo "make lint            cargo fmt --check + clippy"
	@echo "make rtl-lint        verilator --lint-only 查 RTL"
	@echo "make rtl-sim         编译 Verilator 模型，跑 $(CASES)/ 的用例，与黄金模型对拍"
	@echo "make regfile         寄存器堆四读口、清零和随机掩码写检查"
	@echo "make lsu             检查共享访存轮次、并行回写、写口背压和屏障"
	@echo "make lsu-xsim        用 Vivado 四态仿真检查无效输入和四个请求同拍完成"
	@echo "make protocol        连续启动、AXI 背压和错误注入（base/coal/full）"
	@echo "make shapes          按 SHAPE 扫描所有线程，逐寄存器对拍 4×4、4×8、8×4"
	@echo "make tb-trace        编译带 FST 波形的模型：tb_core_trace --dump-wave <file.fst>"
	@echo "make wave            跑单个 case 并存波形：make wave CASE=cases/directed/sum.toml"
	@echo "make synth           SK_core 按 lane 数扫综合（SYN_LANES=\"4 8 16\"），报告在 $(BUILD)/syn/"
	@echo "make impl            U250 SK_afu 独立布局布线，IMPL_SHAPES=\"$(IMPL_SHAPES)\" IMPL_PERIOD=$(IMPL_PERIOD) ns [IMPL_MSHRS=1/2/4]"
	@echo "make m5              跑 M5 对照（base/coal/full 三种配置），报告在 $(BUILD)/m5/report.txt"
	@echo "make bench           4×4 固定工作量、AXI 0/20/80 拍和随机矩阵，报告在 $(BUILD)/bench/"
	@echo "make mshr            4×4 的 1、2、4 项缺失队列对照、连续启动、错误和随机掩码，报告在 $(BUILD)/mshr/"
	@echo "make bench-4x8       4×8 以 16、32 线程平分相同工作量，报告在 $(BUILD)/bench-4x8/"
	@echo "make bench-8x4       8×4 以 16、32 线程平分相同工作量，报告在 $(BUILD)/bench-8x4/"
	@echo "make bench-shapes    三种形状的等线程和满载对照，报告在 $(BUILD)/bench-shapes/"
	@echo "make bench-layout    对照矩阵乘的读写分工和共享读调度，报告在 $(BUILD)/bench-layout/"
	@echo "make board-check     运行 bench-shapes 和 bench-layout 并测试板测检查器，无需 XRT 和板卡"
	@echo "make grid-check      8×4 多 CU 的分块、窗口、RTL 和板测检查器测试，无需 XRT 和板卡"
	@echo "make fetch           运行 bench，再逐拍检查 1–4 个 warp 的发射序列，记录在 $(BUILD)/fetch/"
	@echo "make build-check     检查构建依赖、失败退出码和打包脚本，无需 Vivado"
	@echo "make regress         lint + test + rtl-lint + rtl-sim + regfile + lsu + protocol + shapes + fetch + board-check + grid-check + mshr + build-check"
	@echo "make clean           清理构建产物"

$(BUILD):
	mkdir -p $(BUILD)

asm: | $(BUILD)
	$(CARGO) run --quiet --manifest-path tools/Cargo.toml --bin skein-asm -- \
	    $(SRC) -o $(BUILD)/$(KERNEL).bin

sim: asm
	$(CARGO) run --quiet --manifest-path tools/Cargo.toml --bin skein-run -- \
	    $(BUILD)/$(KERNEL).bin $(ARGS)

test:
	$(CARGO) test --manifest-path tools/Cargo.toml $(K)

lint:
	$(CARGO) fmt --manifest-path tools/Cargo.toml --check
	$(CARGO) clippy --manifest-path tools/Cargo.toml --all-targets -- -D warnings

rtl-lint:
	verilator --lint-only -Wall --top-module $(RTL_TOP) -Irtl $(RTL_SRCS)
	verilator --lint-only -Wall --assert --top-module $(TB_TOP) -Irtl -Itb $(RTL_SRCS) $(TB_SRCS)
	verilator --lint-only -Wall --top-module SK_afu -Irtl $(RTL_SRCS)

$(RTL_TB): $(TB_DEPS) | $(BUILD)
	verilator --cc --exe --build -j 4 -Wall --assert --top-module $(TB_TOP) -Irtl -Itb \
	    -Mdir $(BUILD)/obj_core -o tb_core $(RTL_SRCS) $(TB_SRCS) tb/tb_core.cpp

# case 驱动的双仿真器对拍：golden 在 skein-case 里跑，RTL 由它调 $(RTL_TB)
rtl-sim: $(RTL_TB)
	$(CARGO) run --quiet --manifest-path tools/Cargo.toml --bin skein-case -- \
	    --rtl-tb $(RTL_TB) --work-dir $(BUILD)/cases $(CASES)

# 带波形的模型单独一份；regress 跑的仍然是不带 trace 的轻量版
$(RTL_TB_TRACE): $(TB_DEPS) | $(BUILD)
	verilator --cc --exe --build -j 4 -Wall --assert --top-module $(TB_TOP) -Irtl -Itb \
	    --trace-fst --trace-structs \
	    -Mdir $(BUILD)/obj_core_trace -o tb_core_trace $(RTL_SRCS) $(TB_SRCS) tb/tb_core.cpp

tb-trace: $(RTL_TB_TRACE)

# lane 数扫描：只用来决定 SK_NUM_LANES，不进 regress
synth:
	@for lanes in $(SYN_LANES); do \
	    echo "--- lanes=$$lanes"; \
	    $(VIVADO) -mode batch -nojournal -nolog -source syn/synth_core.tcl \
	        -tclargs $$lanes $(BUILD)/syn/lanes$$lanes || exit 1; \
	done

$(BUILD)/obj_regfile/tb_regfile: rtl/core/SK_regfile.sv tb/tb_regfile.sv Makefile | $(BUILD)
	verilator --binary --timing --assert -j 4 -Wall --top-module tb_regfile \
	    -Mdir $(@D) -o tb_regfile $(filter %.sv,$^)

regfile: $(BUILD)/obj_regfile/tb_regfile
	$< +verilator+rand+reset+2 +verilator+seed+42

# 各形状在各自的目录里运行 Vivado，允许并行布局布线。
$(IMPL_JOBS): impl-%: syn/impl_afu.tcl
	@mkdir -p $(IMPL_DIR)/$*
	cd $(IMPL_DIR)/$* && $(VIVADO) -mode batch -nojournal -source $(abspath $<) \
	    -tclargs $* $(IMPL_PERIOD) $(if $(IMPL_MSHRS),-mshrs $(IMPL_MSHRS)) $(abspath $(RTL_SRCS))

impl: $(IMPL_JOBS)
	@test -n "$(strip $(IMPL_SHAPES))" || { echo "IMPL_SHAPES 不能为空"; exit 1; }
	@cat $(foreach shape,$(IMPL_SHAPES),$(IMPL_DIR)/$(shape)/summary.txt)

# 手动跑一个 case 并 dump 波形：make wave CASE=cases/directed/sum.toml [WAVE=build/sum.fst]
wave: $(RTL_TB_TRACE)
	@test -n "$(CASE)" || { echo "用法：make wave CASE=<cases/.../x.toml> [WAVE=<file.fst>]"; exit 1; }
	$(CARGO) run --quiet --manifest-path tools/Cargo.toml --bin skein-case -- \
	    --rtl-tb $(RTL_TB_TRACE) --work-dir $(BUILD)/wave --wave $(WAVE) $(CASE)

# M5：coalescer / L1 的对照表。三种配置各编一个模型，跑 cases/bench/，AXI 延迟按 20 拍算：
#   base = 不合并不缓存（每 lane 一笔事务）
#   coal = 只开 coalescer，L1 关
#   full = 默认配置（coalescer + 16 KB L1 写回）
m5-prepare:
	@mkdir -p $(BUILD)/m5
	@: > $(BUILD)/m5/report.txt

# 每种配置单独检查构建和 case 的退出码。全部成功后才汇总，失败时保留分组日志。
m5-%: m5-prepare $(TB_DEPS)
	@verilator --cc --exe --build -j 4 -Wall --assert --top-module $(TB_TOP) -Irtl -Itb $(MEM_DEFS_$*) \
	        -Mdir $(BUILD)/obj_m5_$* -o tb_m5_$* \
	        $(RTL_SRCS) $(TB_SRCS) tb/tb_core.cpp \
	        > $(BUILD)/m5/$*.build.log 2>&1 || { cat $(BUILD)/m5/$*.build.log; exit 1; }
	@echo "=== $*" > $(BUILD)/m5/$*.log
	@$(CARGO) run --quiet --manifest-path tools/Cargo.toml --bin skein-case -- \
	        --rtl-tb $(BUILD)/obj_m5_$*/tb_m5_$* --work-dir $(BUILD)/m5/$* \
	        --require-all --axi-latency 20 --stats $(CASES)/bench \
	        >> $(BUILD)/m5/$*.log 2>&1 || { cat $(BUILD)/m5/$*.log; exit 1; }
	@cat $(BUILD)/m5/$*.log

m5: $(addprefix m5-,$(MEM_MODES))
	@cat $(foreach m,$(MEM_MODES),$(BUILD)/m5/$(m).log) > $(BUILD)/m5/report.txt

# 直接驱动 SK_top，独立控制 AXI 各通道。给可执行文件传第二个参数可保存 FST。
$(BUILD)/obj_protocol_%/tb_protocol: $(RTL_SRCS) $(RTL_HEADERS) $(PROTOCOL_SRCS) Makefile | $(BUILD)
	verilator --cc --exe --build -j 4 -Wall --top-module SK_top -Irtl $(MEM_DEFS_$*) \
	    --trace-fst --assert -Mdir $(@D) -o tb_protocol $(RTL_SRCS) $(PROTOCOL_SRCS)

protocol: $(foreach m,$(MEM_MODES),$(BUILD)/obj_protocol_$(m)/tb_protocol)
	@rc=0; for mode in $(MEM_MODES); do \
	    $(BUILD)/obj_protocol_$$mode/tb_protocol $$mode || rc=1; \
	done; exit $$rc

$(BUILD)/obj_%/tb_core: $(TB_DEPS) | $(BUILD)
	verilator --cc --exe --build -j 4 -Wall --assert --top-module $(TB_TOP) -Irtl -Itb \
	    -DSK_NUM_LANES=$(word 1,$(subst x, ,$*)) -DSK_NUM_WARPS=$(word 2,$(subst x, ,$*)) \
	    -Mdir $(@D) -o tb_core $(RTL_SRCS) $(TB_SRCS) tb/tb_core.cpp

shapes: $(RTL_TB) $(foreach s,$(EXTRA_SHAPES),$(BUILD)/obj_$(s)/tb_core)
	CARGO=$(CARGO) python3 tb/test_shapes.py $(BUILD)/shapes 4x4=$(RTL_TB) \
	    $(foreach s,$(EXTRA_SHAPES),$(s)=$(BUILD)/obj_$(s)/tb_core)

# R3 的生成程序、输入和快照都进构建目录，保持 M5 原先的两项对照不变。
bench-prepare:
	@rm -f $(BUILD)/bench/report.md $(BUILD)/bench/report.csv

bench: bench-prepare $(RTL_TB)
	CARGO=$(CARGO) python3 cases/bench/run.py --rtl-tb $(RTL_TB) --out $(BUILD)/bench

# 两种可驻留 32 线程的形状，各跑一次等线程和一次满载。
$(addsuffix -prepare,$(EXTRA_BENCH)): bench-%-prepare:
	@rm -f $(foreach t,16 32,$(BUILD)/bench-$*/$(t)/report.md $(BUILD)/bench-$*/$(t)/report.csv)

$(EXTRA_BENCH): bench-%: bench-%-prepare $(BUILD)/obj_%/tb_core
	@for threads in 16 32; do \
	    CARGO=$(CARGO) python3 cases/bench/run.py --rtl-tb $(BUILD)/obj_$*/tb_core \
	        --lanes $(word 1,$(subst x, ,$*)) --warps $(word 2,$(subst x, ,$*)) \
	        --threads $$threads --out $(BUILD)/bench-$*/$$threads || exit 1; \
	done

bench-shapes-prepare:
	@rm -f $(BUILD)/bench-shapes/report.md $(BUILD)/bench-shapes/report.csv

bench-shapes: bench-shapes-prepare bench $(EXTRA_BENCH)
	python3 cases/bench/compare.py $(BUILD)

bench-layout: $(RTL_TB) $(foreach s,$(EXTRA_SHAPES),$(BUILD)/obj_$(s)/tb_core)
	CARGO=$(CARGO) python3 cases/bench/layout.py $(BUILD)

board-check: bench-shapes bench-layout
	CARGO=$(CARGO) python3 tb/test_board.py $(BUILD)

$(BUILD)/test_grid: tb/test_grid.cpp sw/runtime/skein_grid.h sw/runtime/skein_abi.h Makefile | $(BUILD)
	$(CXX) -O2 -std=c++17 -Wall -Wextra -Werror $< -o $@

grid-check: $(BUILD)/test_grid $(BUILD)/obj_8x4/tb_core
	$(BUILD)/test_grid
	CARGO=$(CARGO) python3 cases/bench/grid/run.py $(BUILD)
	CARGO=$(CARGO) python3 tb/test_grid.py $(BUILD)
	python3 tb/test_grid_lines.py $(BUILD)

# 深度进入目标路径，防止把不同宏配置编译成同一份二进制。各深度共用同一套 R1 测试。
$(BUILD)/obj_mshr%/tb_core: $(TB_DEPS) | $(BUILD)
	verilator --cc --exe --build -j 4 -Wall --assert --top-module $(TB_TOP) -Irtl -Itb $(MEM_DEFS_mshr$*) \
	    -Mdir $(@D) -o tb_core $(RTL_SRCS) $(TB_SRCS) tb/tb_core.cpp

mshr-prepare:
	@rm -f $(BUILD)/mshr/report.csv $(BUILD)/mshr/report.md

$(MSHR_JOBS): mshr-%: mshr-prepare $(BUILD)/obj_mshr%/tb_core $(BUILD)/obj_protocol_mshr%/tb_protocol
	$(BUILD)/obj_protocol_mshr$*/tb_protocol mshr$*
	CARGO=$(CARGO) python3 cases/bench/run.py --rtl-tb $(BUILD)/obj_mshr$*/tb_core --out $(BUILD)/mshr/$*

mshr: $(MSHR_JOBS)
	CARGO=$(CARGO) python3 tb/test_mshr.py $(BUILD)

fetch: bench
	python3 tb/test_fetch.py $(RTL_TB) $(BUILD)/bench/latency-20/alu/alu.bin $(BUILD)/fetch

lsu: bench
	$(CARGO) run --quiet --manifest-path tools/Cargo.toml --bin skein-case -- \
	    --rtl-tb $(RTL_TB) --work-dir $(BUILD)/lsu --axi-latency 20 --require-all \
	    cases/directed/lsu_overlap.toml
	python3 tb/test_lsu.py $(RTL_TB) $(BUILD)/lsu $(BUILD)/bench/latency-20

# XSim 在 $fatal 后也可能返回 0，必须看到本轮的通过标志。
lsu-xsim: rtl/SK_pkg.sv rtl/core/SK_lsu_queue.sv rtl/core/SK_lsu.sv tb/tb_lsu_x.sv
	@mkdir -p $(BUILD)/lsu-xsim
	cd $(BUILD)/lsu-xsim && export PATH="$(dir $(VIVADO)):$$PATH" && \
	    xvlog -sv -i $(abspath rtl) $(abspath $^) && \
	    xelab tb_lsu_x -s lsu && xsim lsu -runall >run.log && \
	    cat run.log && grep -qx 'tb_lsu_x PASS' run.log

build-check:
	bash tb/test_build.sh

regress: lint test rtl-lint rtl-sim regfile lsu protocol shapes fetch board-check grid-check mshr build-check

clean:
	rm -rf $(BUILD) obj_dir tools/target
