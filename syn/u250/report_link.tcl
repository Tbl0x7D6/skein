# 在 v++ 完整链接保存的 routed DCP 上运行。调用方式见 check_link.py。
# 用物理原语的位置判别信号源和负载，避免把同一个 net 的层次片段算成多条线。
set_param general.maxThreads 4
open_checkpoint [lindex $argv 0]

proc slr {pin} {
    return [get_property SLR_INDEX [get_cells -of_objects $pin]]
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
        [get_property ENDPOINT_CLOCK $p] $start $end] "\t"]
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
    set result {}
    foreach name [lsort [array names cross]] {
        set n [get_nets [list $name]]
        set driver [get_pins -quiet -leaf -of_objects $n -filter {DIRECTION == OUT}]
        if {[llength $driver] != 1} {continue}
        set from [slr $driver]
        set visited [list $from]
        foreach load [get_pins -quiet -leaf -of_objects $n -filter {DIRECTION == IN}] {
            set to [slr $load]
            if {$to eq "" || $to in $visited} {continue}
            puts $fd [join [list $from $to $name $driver $load] "\t"]
            lappend visited $to
        }
        if {[llength $visited] > 1} {lappend result $name}
    }
    close $fd
    return $result
}

set cu [get_cells -hier -filter {NAME == SK_afu_1 || NAME =~ */SK_afu_1}]
if {[llength $cu] != 1} {error "Expected one SK_afu_1, found $cu"}
set parent [get_property PARENT $cu]
set leaf [get_cells -hier -filter "IS_PRIMITIVE && NAME =~ $cu/* && LOC != \"\" && REF_NAME != GND && REF_NAME != VCC"]
# 综合可能消除层次边界上的时钟引脚。直接查询核内触发器使用的时钟。
set ff [filter $leaf {REF_NAME =~ FD*}]
set clk [get_clocks -of_objects [get_pins -of_objects $ff -filter {REF_PIN_NAME == C}]]
if {[llength $clk] != 1} {error "Expected one kernel clock, found $clk"}
set fd [open placement.txt w]
puts $fd "cu=$cu"
puts $fd "clock=$clk"
puts $fd "period_ns=[get_property PERIOD $clk]"
set pb [get_pblocks -quiet pblock_dynamic_SLR2]
if {[llength $pb]} {puts $fd "slr2_soft=[get_property IS_SOFT $pb]"}
foreach s [get_slrs] {
    set i [get_property SLR_INDEX $s]
    set placed [filter $leaf "SLR_INDEX == $i"]
    puts $fd "slr$i=[llength $placed]"
}
close $fd

# Vitis 2022.1 的 _vpl_pre_place.tcl 会把 HDPR-5 降为 Warning。
# 在只读复核的会话中恢复默认严重性，单独检查可重配置区域的资源类型。
set rule [get_drc_checks HDPR-5]
reset_property SEVERITY $rule
if {![get_property IS_ENABLED $rule] || [get_property SEVERITY $rule] ne "Error"} {
    error "HDPR-5 unavailable"
}
report_drc -checks $rule -file hdpr5.rpt
report_route_status -file route.rpt
report_timing_summary -delay_type min_max -max_paths 3 -file timing.rpt
report_utilization -slr -file slr.rpt
report_utilization -hierarchical -hierarchical_depth 8 -file hierarchy.rpt
report_utilization -cells $cu -file cu.rpt
if {$parent eq ""} {
    report_utilization -file region.rpt
    report_utilization -cells [get_cells memory_subsystem] -file memory.rpt
} else {
    report_utilization -cells [get_cells $parent] -file region.rpt
    report_utilization -cells [get_cells $parent/memory_subsystem] -file memory.rpt
}
report_design_analysis -congestion -min_congestion_level 3 -file congestion.rpt

set fd [open paths.tsv w]
puts $fd "path\tslack_ns\tlogic_ns\troute_ns\tstart_clock\tend_clock\tsource\tsink"
foreach {delay name} {max setup min hold} {
    path_row $fd $name -delay_type $delay
    path_row $fd kernel_$name -delay_type $delay -cell $cu
}
set cross [crossing_nets]
puts "Inter-SLR signals with placed drivers and loads: [llength $cross]"
if {[llength $cross]} {
    set memory {}
    foreach name $cross {
        if {[regexp {(^|/)(memory_subsystem|SK_afu_1)/} $name]} {lappend memory $name}
    }
    foreach {label nets} [list crossing $cross memory_or_cu $memory] {
        if {![llength $nets]} {continue}
        set group [get_nets $nets]
        path_row $fd ${label}_setup -delay_type max -through $group
        path_row $fd ${label}_hold -delay_type min -through $group
        report_timing -through $group -max_paths 10 -file $label.rpt
    }
}
close $fd
exit
