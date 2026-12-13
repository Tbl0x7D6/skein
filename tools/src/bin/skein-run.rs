//! skein-run：在黄金模型里跑 IMEM 镜像。
//!
//! 选项见 `skein-run --help`。

use std::path::PathBuf;
use std::process::ExitCode;

use clap::Parser;
use skein::case::Case;
use skein::golden::{Config, Machine};
use skein::isa::{Sreg, Status, IMEM_WORDS, NUM_LANES, NUM_WARPS};

const DEFAULT_GMEM_BYTES: usize = 1 << 20;
const DEFAULT_SMEM_BYTES: usize = 32 * 1024;
const DEFAULT_MAX_STEPS: usize = 1_000_000;

/// 在黄金模型里跑 IMEM 镜像。
#[derive(Parser)]
#[command(name = "skein-run", version, max_term_width = 100)]
struct Args {
    /// IMEM 镜像（每条指令 32 位小端）；和 --case 二选一
    #[arg(value_name = "IMAGE", conflicts_with = "case")]
    image: Option<PathBuf>,

    /// case 文件（cases/*.toml）：形状、参数、初态都从它来
    #[arg(long = "case", value_name = "FILE")]
    case: Option<PathBuf>,

    /// 打印每条指令
    #[arg(long)]
    trace: bool,

    /// 结束状态写成 JSON
    #[arg(long, value_name = "FILE")]
    dump_state: Option<PathBuf>,

    /// 打印各分类的指令条数（性能计数，见 docs/design.md §13）
    #[arg(long)]
    stats: bool,

    /// 设置特殊寄存器，可重复：--set PTR_A=0x1000
    #[arg(long = "set", value_name = "NAME=VALUE", value_parser = parse_sreg)]
    sregs: Vec<(Sreg, u32)>,

    /// warp 数
    #[arg(long, value_name = "N", default_value_t = NUM_WARPS, value_parser = parse_nwarp)]
    nwarp: usize,

    /// warpSize：每个 warp 的 lane 数
    #[arg(long, value_name = "N", default_value_t = NUM_LANES, value_parser = parse_warpsz)]
    warpsz: usize,

    /// blockDim.x：block 线程数（默认用满容量 NWARP × WARPSZ）
    #[arg(long, value_name = "N", value_parser = parse_usize)]
    bdim: Option<usize>,

    /// block 数（按 block 顺序执行）
    #[arg(long, value_name = "N", default_value_t = 1, value_parser = parse_grid)]
    grid: u32,

    /// global memory 大小（字节）
    #[arg(long, value_name = "BYTES", default_value_t = DEFAULT_GMEM_BYTES, value_parser = parse_usize)]
    gmem_bytes: usize,

    /// shared memory 大小（字节）
    #[arg(long, value_name = "BYTES", default_value_t = DEFAULT_SMEM_BYTES, value_parser = parse_usize)]
    smem_bytes: usize,

    /// 执行步数上限（死循环保护）
    #[arg(long, value_name = "N", default_value_t = DEFAULT_MAX_STEPS, value_parser = parse_usize)]
    max_steps: usize,
}

/// 十进制、0x / 0b 前缀和下划线都接受。
fn parse_number(text: &str) -> Result<i64, String> {
    let text = text.trim().replace('_', "");
    let (negative, digits) = match text.strip_prefix('-') {
        Some(rest) => (true, rest.to_string()),
        None => (false, text.trim_start_matches('+').to_string()),
    };
    let value = if let Some(hex) = digits
        .strip_prefix("0x")
        .or_else(|| digits.strip_prefix("0X"))
    {
        i64::from_str_radix(hex, 16)
    } else if let Some(bin) = digits
        .strip_prefix("0b")
        .or_else(|| digits.strip_prefix("0B"))
    {
        i64::from_str_radix(bin, 2)
    } else {
        digits.parse::<i64>()
    };
    value
        .map(|value| if negative { -value } else { value })
        .map_err(|_| format!("不是合法的数字：{text}"))
}

fn parse_usize(text: &str) -> Result<usize, String> {
    let value = parse_number(text)?;
    usize::try_from(value).map_err(|_| format!("需要一个非负整数：{text}"))
}

fn parse_warpsz(text: &str) -> Result<usize, String> {
    let value = parse_usize(text)?;
    if !(1..=32).contains(&value) {
        return Err(format!("lane 数要在 1..=32：{text}"));
    }
    Ok(value)
}

fn parse_nwarp(text: &str) -> Result<usize, String> {
    let value = parse_usize(text)?;
    if !(1..=64).contains(&value) {
        return Err(format!("warp 数要在 1..=64：{text}"));
    }
    Ok(value)
}

fn parse_grid(text: &str) -> Result<u32, String> {
    let value = parse_usize(text)?;
    if !(1..=65535).contains(&value) {
        return Err(format!("block 数要在 1..=65535：{text}"));
    }
    Ok(value as u32)
}

/// `NAME=VALUE` -> (特殊寄存器, 值)。
fn parse_sreg(text: &str) -> Result<(Sreg, u32), String> {
    let (name, value) = match text.split_once('=') {
        Some(pair) => pair,
        None => return Err(format!("写法应为 NAME=VALUE：{text}")),
    };
    let sreg = match Sreg::from_name(name) {
        Some(sreg) => sreg,
        None => return Err(format!("不认识的特殊寄存器：{name}")),
    };
    if !sreg.writable() {
        return Err(format!(
            "{} 是只读的；--set 只能设置 PTR_A/PTR_B/PTR_C/ARG0/ARG1/ARG2",
            sreg.text()
        ));
    }
    let value = parse_number(value.trim())?;
    let value = u32::try_from(value).map_err(|_| format!("值超出 32 位：{text}"))?;
    Ok((sreg, value))
}

fn load_image(path: &PathBuf) -> Option<Vec<u32>> {
    let bytes = match std::fs::read(path) {
        Ok(bytes) => bytes,
        Err(err) => {
            eprintln!("{}: {err}", path.display());
            return None;
        }
    };
    if bytes.len() % 4 != 0 {
        eprintln!(
            "{}: 不是 4 字节对齐的镜像（{} 字节）",
            path.display(),
            bytes.len()
        );
        return None;
    }
    if bytes.len() / 4 > IMEM_WORDS {
        eprintln!("{}: 超过 IMEM 容量 {IMEM_WORDS} 字", path.display());
        return None;
    }
    let words = (0..bytes.len() / 4)
        .map(|index| {
            let start = index * 4;
            u32::from_le_bytes([
                bytes[start],
                bytes[start + 1],
                bytes[start + 2],
                bytes[start + 3],
            ])
        })
        .collect();
    Some(words)
}

/// 镜像模式下的配置。
fn config_from_args(args: &Args) -> Config {
    Config {
        warpsz: args.warpsz.max(1),
        nwarp: args.nwarp.max(1),
        block_dim: args.bdim,
        grid: args.grid,
        smem_bytes: args.smem_bytes.max(4),
        gmem_bytes: args.gmem_bytes.max(4),
        sregs: args.sregs.clone(),
        trace: args.trace,
        max_steps: args.max_steps as u64,
    }
}

/// `--case` 模式下，形状和初态由 case 决定：给了这些选项就直接报错，别让人以为生效了。
fn case_mode_conflicts(args: &Args) -> Option<&'static str> {
    let mut conflicts = Vec::new();
    if !args.sregs.is_empty() {
        conflicts.push("--set");
    }
    if args.bdim.is_some() {
        conflicts.push("--bdim");
    }
    if args.warpsz != NUM_LANES {
        conflicts.push("--warpsz");
    }
    if args.nwarp != NUM_WARPS {
        conflicts.push("--nwarp");
    }
    if args.grid != 1 {
        conflicts.push("--grid");
    }
    if args.gmem_bytes != DEFAULT_GMEM_BYTES {
        conflicts.push("--gmem-bytes");
    }
    if args.smem_bytes != DEFAULT_SMEM_BYTES {
        conflicts.push("--smem-bytes");
    }
    if args.max_steps != DEFAULT_MAX_STEPS {
        conflicts.push("--max-steps");
    }
    conflicts.first().copied()
}

fn main() -> ExitCode {
    let args = Args::parse();
    let mut machine = if let Some(path) = &args.case {
        if let Some(conflict) = case_mode_conflicts(&args) {
            eprintln!("--case 模式下形状和初态由 case 文件决定，不要给 {conflict}");
            return ExitCode::FAILURE;
        }
        let case = match Case::load(path) {
            Ok(case) => case,
            Err(err) => {
                eprintln!("{err}");
                return ExitCode::FAILURE;
            }
        };
        match case.machine(args.trace) {
            Ok(machine) => machine,
            Err(err) => {
                eprintln!("{err}");
                return ExitCode::FAILURE;
            }
        }
    } else if let Some(image) = &args.image {
        let Some(words) = load_image(image) else {
            return ExitCode::FAILURE;
        };
        Machine::new(words, config_from_args(&args))
    } else {
        eprintln!("要么给 IMEM 镜像，要么给 --case <case.toml>");
        return ExitCode::FAILURE;
    };
    let status = machine.run();
    if machine.limit_hit {
        eprintln!("执行步数超过上限（死循环？）");
    }
    if let Some(path) = args.dump_state {
        if let Err(err) = std::fs::write(&path, machine.dump_state()) {
            eprintln!("{}: {err}", path.display());
            return ExitCode::FAILURE;
        }
        println!("状态 -> {}", path.display());
    }
    println!(
        "status={} steps={} barriers={}",
        status.text(),
        machine.steps,
        machine.barriers
    );
    if let Some((wid, pc)) = machine.fault {
        println!("停在 w{wid} pc={pc}");
    }
    if args.stats {
        let counts: Vec<String> = machine
            .op_counts()
            .map(|(class, value)| format!("{}={value}", class.text()))
            .collect();
        println!("ops: {}", counts.join(" "));
        let w = &machine.work;
        println!(
            "active_lanes={} fma_lanes={} lds={} sts={} lds_replay={} sts_replay={}",
            w.active_lanes, w.fma_lanes, w.lds_txn, w.sts_txn, w.lds_replay, w.sts_replay
        );
    }
    if status == Status::Ok {
        ExitCode::SUCCESS
    } else {
        ExitCode::FAILURE
    }
}
