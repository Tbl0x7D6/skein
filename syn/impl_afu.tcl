# U250 单核独立实现。由 make impl 在每个配置自己的输出目录内运行。
# -tclargs <lanes>x<warps> <period_ns> ?-mshrs 1|2|4? <SK_pkg.sv> <sources...>

proc usage {file label} {
    set fd [open $file r]
    set content [read $fd]
    close $fd
    if {![regexp "$label\\*?\\s*\\|\\s*(\\d+)" $content -> n]} {
        error "Missing $label in $file"
    }
    return $n
}

proc report_regfile_paths {} {
    # 选择操作数寄存器的数据脚，包含被 DSP 吸收的输入寄存器，排除时钟使能和复位。
    set cells [get_cells -hierarchical -filter {IS_SEQUENTIAL && (NAME =~ */idex_r*_q_reg* ||
        NAME =~ */idex_b_q_reg* || REF_NAME == DSP_A_B_DATA || NAME =~ */u_regfile/*_psdsp*)}]
    set pins [get_pins -of_objects $cells -filter {DIRECTION == IN &&
        (REF_PIN_NAME == D || REF_PIN_NAME =~ A* || REF_PIN_NAME =~ B*)}]
    report_timing -to $pins -delay_type max -max_paths 10 -file operands.rpt

    # 包含译码、有效位和选择器的路径可能比 RAM 数据本身慢，两者分开看。
    set ram [get_cells -hierarchical -filter {NAME =~ */u_regfile/* && REF_NAME =~ RAMD32*}]
    set data [get_pins -of_objects $ram -filter {DIRECTION == OUT}]
    report_timing -through $data -to $pins -delay_type max -max_paths 5 -file regfile_read.rpt

    # 写入也需要收敛，检查 RAM 的数据、地址、写使能和有效位寄存器。
    set state [get_cells -hierarchical -filter {NAME =~ */u_regfile/* && IS_SEQUENTIAL}]
    report_timing -to $state -delay_type max -max_paths 10 -file regfile_write.rpt
}

proc report_fetch_paths {} {
    # 两侧的寄存器切分决定取指路径。只看核内到地址脚的路径，排除主机装载。
    set mem [get_cells -hierarchical -filter {NAME =~ */u_imem/* &&
        (REF_NAME =~ URAM* || REF_NAME =~ RAMB*)}]
    if {[llength $mem]} {
        set addr [get_pins -of_objects $mem -filter {DIRECTION == IN && REF_PIN_NAME =~ ADDR*}]
        set core [get_cells -hierarchical -filter {NAME =~ */u_core/* && IS_SEQUENTIAL}]
        report_timing -from $core -to $addr -max_paths 5 -file fetch_addr.rpt
        report_timing -from $mem -max_paths 5 -file fetch_data.rpt
    }
    # PC 越界比较与同步读并行，路径可以起自核外的镜像长度寄存器。
    set oob [get_cells -hierarchical -filter {NAME =~ */u_imem/*oob* && IS_SEQUENTIAL}]
    if {[llength $oob]} {
        report_timing -to $oob -max_paths 5 -file fetch_oob.rpt
    }
}

proc report_lsu_paths {} {
    # 分开看队列和分轮状态、BRAM 入口、同步返回、完成信号唤醒调度的时序。
    set core [get_cells -hierarchical -filter {NAME =~ */u_core/* && IS_SEQUENTIAL}]
    set lsu [get_cells -hierarchical -filter {NAME =~ */u_lsu/* && IS_SEQUENTIAL}]
    set smem [get_cells -hierarchical -filter {NAME =~ */u_smem/* && REF_NAME =~ RAMB*}]
    set wait [get_cells -hierarchical -filter {NAME =~ */u_core/warp_wait_reg* && IS_SEQUENTIAL}]
    report_timing -from $core -to $lsu -max_paths 5 -file lsu.rpt
    if {[llength $smem]} {
        report_timing -from $core -to $smem -max_paths 5 -file smem_in.rpt
        report_timing -from $smem -to $core -max_paths 5 -file smem_out.rpt
    }
    if {[llength $wait]} {
        report_timing -to $wait -max_paths 5 -file warp_wait.rpt
    }
}

proc implement {shape period sources} {
    set depth default
    if {[lindex $sources 0] eq "-mshrs"} {
        set depth [lindex $sources 1]
        if {$depth ni {1 2 4}} { error "Expected -mshrs 1, 2 or 4" }
        set sources [lrange $sources 2 end]
    }
    if {[llength $sources] < 2 || ![regexp {^([1-9][0-9]*)x([1-9][0-9]*)$} $shape -> lanes warps]
        || ![regexp {^[0-9]+(\.[0-9]+)?$} $period] || $period <= 0} {
        error "Usage: impl_afu.tcl -tclargs <lanes>x<warps> <period_ns> ?-mshrs 1|2|4? <SK_pkg.sv> <sources...>"
    }
    # bank 索引和轮询指针靠截位回绕。掩码装入 32 位 GPR，SHAPE 的 warp 数占 8 位。
    if {$lanes < 2 || $lanes > 32 || ($lanes & ($lanes - 1)) ||
        $warps < 2 || $warps > 255 || ($warps & ($warps - 1))} {
        error "Invalid shape $shape: expected powers of two, 2..32 lanes and 2..128 warps"
    }
    set_param general.maxThreads 4
    set src [file dirname [lindex $sources 0]]
    set part xcu250-figd2104-2L-e
    file delete summary.txt

    # 保持与 SK_afu 的评审实验相同的顶层、时钟施加时点和实现步骤。
    set defs [open defines.sv w]
    puts $defs "`define SK_NUM_LANES $lanes"
    puts $defs "`define SK_NUM_WARPS $warps"
    if {$depth ne "default"} { puts $defs "`define SK_L1_MSHRS $depth" }
    close $defs
    set xdc [open timing.xdc w]
    puts $xdc "create_clock -period $period -name aclk \[get_ports ap_clk\]"
    close $xdc

    read_verilog -sv defines.sv $sources
    read_xdc timing.xdc
    synth_design -top SK_afu -part $part -mode out_of_context -flatten_hierarchy rebuilt -include_dirs $src
    opt_design
    report_utilization -hierarchical -file opt_hier.rpt
    report_timing_summary -max_paths 5 -file opt_timing.rpt
    place_design
    report_timing_summary -max_paths 5 -file place_timing.rpt
    route_design
    report_route_status -file route_status.rpt
    if {![report_route_status -boolean_check ROUTED_FULLY] ||
         [report_route_status -boolean_check ERRORS_IN_ROUTES]} {
        error "Incomplete routing, see route_status.rpt"
    }
    write_checkpoint -force route.dcp
    report_timing_summary -delay_type min_max -max_paths 10 -file route_timing.rpt
    report_utilization -hierarchical -file route_hier.rpt
    report_utilization -file route_util.rpt
    report_ram_utilization -include_lutram -file ram.rpt
    report_design_analysis -congestion -file congestion.rpt

    # 分开记录寄存器堆和整个 AFU。L1 自带 LUTRAM，仅看全核无法证明寄存器堆的推断。
    set bank [get_cells u_top/u_core/u_regfile]
    if {[llength $bank] != 1} { error "Expected one SK_regfile instance" }
    report_utilization -cells $bank -file regfile_util.rpt
    report_regfile_paths
    report_fetch_paths
    report_lsu_paths

    # 看 L1 预约比较、行缓冲和写回标签到 RF 的实际路径。
    set l1 [get_cells -hierarchical -filter {NAME =~ */u_l1/* && IS_SEQUENTIAL}]
    report_timing -to $l1 -max_paths 5 -file l1_in.rpt
    report_timing -from $l1 -max_paths 5 -file l1_out.rpt

    set summary "SK_afu $part $shape $period ns MSHRs=$depth Vivado [version -short]"
    foreach {scope rpt} {AFU route_util.rpt RF regfile_util.rpt} {
        append summary "\n  $scope"
        foreach {key label} {LUT {CLB LUTs} LUTRAM {LUT as Distributed RAM} FF {Register as Flip Flop}
                             RAMB36 RAMB36/FIFO RAMB18 RAMB18 URAM URAM DSP DSPs} {
            set n [usage $rpt $label]
            if {$scope eq "RF" && $key eq "LUTRAM" && $n == 0} {
                error "No distributed RAM inferred for SK_regfile"
            }
            append summary " $key=$n"
        }
    }
    foreach {delay key} {max WNS min WHS} {
        set path [get_timing_paths -delay_type $delay -max_paths 1]
        set slack [get_property SLACK $path]
        if {![string is double -strict $slack]} { error "Invalid $key" }
        append summary "\n  $key=$slack ns [expr {$slack < 0 ? "VIOLATED" : "MET"}]"
        append summary " [get_property STARTPOINT_PIN $path] -> [get_property ENDPOINT_PIN $path]"
        append summary "\n    data_ns=[get_property DATAPATH_DELAY $path]"
        append summary " logic_ns=[get_property DATAPATH_LOGIC_DELAY $path]"
        append summary " route_ns=[get_property DATAPATH_NET_DELAY $path]"
    }
    set fd [open summary.txt w]
    puts $fd $summary
    close $fd
    puts $summary
}

lassign $argv shape period
implement $shape $period [lrange $argv 2 end]
exit 0
