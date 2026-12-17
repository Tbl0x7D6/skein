# 在 v++ 完整链接保存的 routed DCP 上运行。调用方式见 check_link.py。
# 用物理原语的位置判别信号源和负载，避免把同一个 net 的层次片段算成多条线。
set_param general.maxThreads 4
# 批处理重开 DCP 不继承 v++ 工程的 board_part_repo_paths。沿用本次 XSA 的板卡定义。
set board [lindex $argv 1]
if {$board ne "" && [file isfile [file join $board board_files board.xml]]} {
    set_param board.repoPaths [linsert [get_param board.repoPaths] 0 $board]
}
open_checkpoint [lindex $argv 0]

proc slr {pin} {
    set cell [get_cells -quiet -of_objects $pin]
    if {![llength $cell]} {return ""}
    return [get_property SLR_INDEX $cell]
}

proc path_row {fd label args} {
    puts "Timing $label"
    set paths [get_timing_paths -quiet -max_paths 1 {*}$args]
    if {![llength $paths]} {return}
    set p [lindex $paths 0]
    set start [get_property STARTPOINT_PIN $p]
    set end [get_property ENDPOINT_PIN $p]
    puts $fd [join [list $label [get_property SLACK $p] [get_property DATAPATH_LOGIC_DELAY $p] \
        [get_property DATAPATH_NET_DELAY $p] [get_property STARTPOINT_CLOCK $p] \
        [get_property ENDPOINT_CLOCK $p] $start $end [slr $start] [slr $end]] "\t"]
    flush $fd
}

proc crossing_nets {} {
    # Vivado 2022.1 上 CROSSING_SLRS 可能为空。按每组放置好的单元收集信号，
    # 用 PARENT 合并分段。同一个信号可到多个 SLR，按 net 和目的 SLR 留一行。
    array set seen {}
    array set cross {}
    foreach region [get_slrs] {
        set i [get_property SLR_INDEX $region]
        set cells [get_cells -hier -quiet -filter "IS_PRIMITIVE && SLR_INDEX == $i"]
        if {![llength $cells]} {continue}
        set nets [get_nets -quiet -of_objects [get_pins -of_objects $cells] -filter {TYPE == SIGNAL}]
        if {![llength $nets]} {continue}
        set names [lsort -unique [get_property PARENT $nets]]
        puts "SLR$i: [llength $names] signal nets"
        foreach n $names {
            if {[info exists seen($n)]} {set cross($n) 1}
            set seen($n) 1
        }
    }
    set fd [open crossings.tsv w]
    puts $fd "from\tto\tnet\tsource\tsink"
    set crossing {}
    set memory {}
    set s01 {}
    set s02 {}
    set bridge {}
    foreach name [lsort [array names cross]] {
        set n [get_nets [list $name]]
        set driver [get_pins -quiet -leaf -of_objects $n -filter {DIRECTION == OUT}]
        if {[llength $driver] != 1} {continue}
        set from [slr $driver]
        if {$from eq ""} {continue}
        set visited {}
        foreach load [get_pins -quiet -leaf -of_objects $n -filter {DIRECTION == IN}] {
            set to [slr $load]
            if {$to eq "" || $to eq $from} {continue}
            # 同一张网还可能有本地负载。时序只经跨区的输入引脚，不能直接用整张网。
            lappend crossing $load
            if {[regexp {(^|/)(memory_subsystem|SK_afu_[12])/} $driver] ||
                [regexp {(^|/)(memory_subsystem|SK_afu_[12])/} $load]} {
                lappend memory $load
                # 目标互连的 S00 接主机，S01/S02 接 CU 或 SLR2 的两核汇合口。
                # check_link.py 同时从内存子系统的 BD 逐段检查这些连接。
                if {[regexp {/interconnect_(m00_axi_mem00|ddr4_mem01)/inst/s01_} "$driver $load"]} {
                    lappend s01 $load
                } elseif {[regexp {/interconnect_(m00_axi_mem00|ddr4_mem01)/inst/s02_} "$driver $load"]} {
                    lappend s02 $load
                }
                # d11 的跨区寄存器在上游汇合互连内，不经过目标互连的 S01 引脚。
                if {[regexp {/interconnect_slr2_m00_axi_mem00/} "$driver $load"]} {
                    lappend bridge $load
                }
            }
            if {$to in $visited} {continue}
            puts $fd [join [list $from $to $name $driver $load] "\t"]
            lappend visited $to
        }
    }
    close $fd
    return [list crossing $crossing memory_or_cu $memory s01 $s01 s02 $s02 bridge $bridge]
}

# 同一 XCLBIN 可以有一个或两个同名核的实例。不要从控制地址大小推断 CU 顺序。
set count [lindex $argv 2]
set cus {}
foreach i {1 2} {
    set cell [get_cells -quiet -hier -filter "NAME == SK_afu_$i || NAME =~ */SK_afu_$i"]
    if {![llength $cell]} {continue}
    if {[llength $cell] != 1 || $i != [llength $cus]+1} {error "Unexpected SK_afu_$i: $cell"}
    lappend cus $cell
}
if {![llength $cus] || ($count ne "" && [llength $cus] != $count)} {error "Unexpected CUs: $cus"}
set parent [get_property PARENT [lindex $cus 0]]
set suffixes [expr {[llength $cus] == 1 ? {{}} : {1 2}}]
foreach cu $cus suffix $suffixes {
    if {[get_property PARENT $cu] ne $parent} {error "CUs in different user regions"}
    set leaf [get_cells -hier -filter "IS_PRIMITIVE && NAME =~ $cu/* && LOC != \"\" && REF_NAME != GND && REF_NAME != VCC"]
    # 综合可能消除层次边界上的时钟引脚。直接查询核内触发器使用的时钟。
    set ff [filter $leaf {REF_NAME =~ FD*}]
    set clk [get_clocks -of_objects [get_pins -of_objects $ff -filter {REF_PIN_NAME == C}]]
    if {[llength $clk] != 1} {error "Expected one kernel clock, found $clk"}
    set fd [open placement${suffix}.txt w]
    puts $fd "cu=$cu"
    puts $fd "clock=$clk"
    puts $fd "period_ns=[get_property PERIOD $clk]"
    foreach i {2 1} {
        if {$i == 1 && $suffix eq "" && ![llength [filter $leaf {SLR_INDEX == 1}]]} {continue}
        set pb [get_pblocks -quiet pblock_dynamic_SLR$i]
        if {[llength $pb]} {puts $fd "slr${i}_soft=[get_property IS_SOFT $pb]"}
    }
    foreach s [get_slrs] {
        set i [get_property SLR_INDEX $s]
        set placed [filter $leaf "SLR_INDEX == $i"]
        puts $fd "slr$i=[llength $placed]"
    }
    close $fd
}

# Vitis 2022.1 的 _vpl_pre_place.tcl 会把 HDPR-5 降为 Warning。
# 在只读复核的会话中恢复默认严重性，单独检查可重配置区域的资源类型。
set rule [get_drc_checks HDPR-5]
reset_property SEVERITY $rule
if {![get_property IS_ENABLED $rule] || [get_property SEVERITY $rule] ne "Error"} {
    error "HDPR-5 unavailable"
}
report_drc -checks $rule -file hdpr5.rpt
report_route_status -file route.rpt
# 报告保留未指定外部延迟的实际引脚名，便于和同一平台的锁定设计逐项比对。
report_timing_summary -check_timing_verbose -delay_type min_max -max_paths 3 -file timing.rpt
# 平台的 set_bus_skew 约束独立于建立、保持和脉宽汇总。
report_bus_skew -file bus_skew.rpt
report_utilization -slr -file slr.rpt
report_utilization -hierarchical -hierarchical_depth 8 -file hierarchy.rpt
report_utilization -cells $cus -file cu.rpt
if {[llength $cus] > 1} {
    foreach cu $cus suffix $suffixes {
        report_utilization -cells $cu -file cu${suffix}.rpt
    }
}
if {$parent eq ""} {
    report_utilization -file region.rpt
    report_utilization -cells [get_cells memory_subsystem] -file memory.rpt
} else {
    report_utilization -cells [get_cells $parent] -file region.rpt
    report_utilization -cells [get_cells $parent/memory_subsystem] -file memory.rpt
}
report_design_analysis -congestion -min_congestion_level 3 -file congestion.rpt

set fd [open paths.tsv w]
puts $fd "path\tslack_ns\tlogic_ns\troute_ns\tstart_clock\tend_clock\tsource\tsink\tstart_slr\tend_slr"
foreach {delay name} {max setup min hold} {
    path_row $fd $name -delay_type $delay
    foreach cu $cus suffix $suffixes {
        path_row $fd kernel${suffix}_$name -delay_type $delay -cell $cu
    }
}
foreach {label loads} [crossing_nets] {
    puts "Inter-SLR loads $label: [llength $loads]"
    if {![llength $loads]} {continue}
    set group [get_pins $loads]
    path_row $fd ${label}_setup -delay_type max -through $group
    path_row $fd ${label}_hold -delay_type min -through $group
    report_timing -through $group -max_paths 10 -file $label.rpt
}
close $fd
exit
