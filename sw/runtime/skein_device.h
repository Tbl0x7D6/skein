// XRT 主机共用的 AXI-Lite 控制和 BO。一个 Device 只装载一次平台镜像，
// 每个 ComputeUnit 独立选 CU、分配 BO、写 IMEM、清除和读取性能计数。
#pragma once

#include <xrt/xrt_bo.h>
#include <xrt/xrt_device.h>
#include <xrt/xrt_kernel.h>
#include "skein_abi.h"

#include <algorithm>
#include <chrono>
#include <cstdint>
#include <cstdio>
#include <cstring>
#include <fstream>
#include <stdexcept>
#include <string>
#include <vector>

namespace skein {

// 控制寄存器（和 rtl/top/SK_ctrl.sv、docs/design.md §5.6 一致）
constexpr uint32_t REG_CTRL      = 0x000;
constexpr uint32_t REG_GRID      = 0x010;
constexpr uint32_t REG_BLOCK_DIM = 0x014;
constexpr uint32_t REG_PTR_A     = 0x018;
constexpr uint32_t REG_PTR_B     = 0x01C;
constexpr uint32_t REG_PTR_C     = 0x020;
constexpr uint32_t REG_ARG0      = 0x024;
constexpr uint32_t REG_ARG1      = 0x028;
constexpr uint32_t REG_ARG2      = 0x02C;
constexpr uint32_t REG_BASE_LO   = 0x030;
constexpr uint32_t REG_BASE_HI   = 0x034;
constexpr uint32_t REG_IMEM_ADDR = 0x038;
constexpr uint32_t REG_IMEM_DATA = 0x03C;
constexpr uint32_t REG_IMEM_WE   = 0x040;
constexpr uint32_t REG_STATUS    = 0x044;
constexpr uint32_t REG_SHAPE     = 0x048;
constexpr uint32_t REG_DBG_ADDR  = 0x04C;
constexpr uint32_t REG_DBG_SEL   = 0x050;
constexpr uint32_t REG_DBG_DATA  = 0x054;

// 调试扫描地址（docs/design.md §13）
constexpr uint8_t DBG_PERF_CYCLE = 0x30;
constexpr uint8_t DBG_PERF_RETIRED = 0x32;

// kernel.xml 里 `gmem_base`（连 m_axi_gmem 的那个指针参数）的 id 是 8，
// 前面 0..7 全是标量寄存器参数。BO 必须按这个参数的 memory group 分配，
// 早先写成 group_id(0)（= 标量参数 grid_dim）时 XRT 会去分配 host/userptr BO，
// 直接报 "failed to allocate userptr bo: Operation not permitted"。
constexpr int ARG_GMEM_BASE = 8;

[[noreturn]] inline void die(const std::string& message) {
    throw std::runtime_error(message);
}

using Clock = std::chrono::steady_clock;
inline auto ns(Clock::time_point a, Clock::time_point b) {
    return std::chrono::duration_cast<std::chrono::nanoseconds>(b - a).count();
}

inline std::vector<uint32_t> load_words(const std::string& path) {
    std::ifstream file(path, std::ios::binary);
    if (!file) die("打不开 " + path);
    std::vector<char> bytes((std::istreambuf_iterator<char>(file)),
                            std::istreambuf_iterator<char>());
    if (bytes.size() % 4 != 0) die(path + " 不是 4 字节对齐的镜像");
    if (bytes.empty() || bytes.size() / 4 > skein::IMEM_WORDS)
        die(path + " 的镜像长度必须在 1 到 " + std::to_string(skein::IMEM_WORDS) + " 字之间");
    std::vector<uint32_t> words;
    for (size_t i = 0; i < bytes.size(); i += 4) {
        uint32_t word = 0;
        std::memcpy(&word, bytes.data() + i, 4);
        words.push_back(word);
    }
    return words;
}

struct Device {
    xrt::device device{0};
    xrt::uuid uuid;

    explicit Device(const std::string& path) : uuid(device.load_xclbin(path)) {}
};

class ComputeUnit {
  public:
    explicit ComputeUnit(const Device& board, unsigned number = 1) {
        const std::string name = "SK_afu:{SK_afu_" + std::to_string(number) + "}";
        // CU 默认是 shared 访问，XRT 2.21 在 shared 下会拒绝 read_register /
        // write_register（"Cannot read or write kernel with shared access"），
        // 所以显式开 exclusive。
        kernel_ = xrt::kernel(board.device, board.uuid, name, xrt::kernel::cu_access_mode::exclusive);
        shape_ = read(REG_SHAPE);
        if (!lanes() || !warps()) die("无效的 SHAPE");
        group_ = kernel_.group_id(ARG_GMEM_BASE);
        bo_ = xrt::bo(board.device, BO_BYTES, group_);
        map_ = bo_.map<uint32_t*>();
        std::memset(map_, 0, BO_BYTES);
    }

    uint32_t read(uint32_t offset) { return kernel_.read_register(offset); }
    void write(uint32_t offset, uint32_t value) { kernel_.write_register(offset, value); }
    uint32_t lanes() const { return shape_ & 0xffu; }
    uint32_t warps() const { return (shape_ >> 8) & 0xffu; }
    int group() const { return group_; }
    uint64_t base() const { return bo_.address(); }

    uint32_t dbg(uint8_t addr, uint32_t wid = 0, uint32_t lane = 0) {
        if (wid >= warps() || lane >= lanes()) die("扫描口坐标超出 SHAPE");
        write(REG_DBG_SEL, skein::dbg_sel(lanes(), wid, lane));
        write(REG_DBG_ADDR, addr);
        return read(REG_DBG_DATA);
    }

    void load_imem(const std::vector<uint32_t>& image) {
        if (!(read(REG_CTRL) & 4)) die("写 IMEM 前 CU 仍忙");
        for (size_t i = 0; i < image.size(); i++) {
            write(REG_IMEM_ADDR, (uint32_t)i);
            write(REG_IMEM_DATA, image[i]);
            write(REG_IMEM_WE, 1);
        }
        // 读回同一设备的寄存器，让此前的 PCIe 写先完成。
        if (read(REG_SHAPE) != shape_) die("写 IMEM 后 SHAPE 改变");
    }

    uint32_t* at(uint32_t offset) { return map_ + offset / 4; }
    void upload(uint32_t offset, size_t bytes) {
        if (bytes) bo_.sync(XCL_BO_SYNC_BO_TO_DEVICE, bytes, offset);
    }
    void download(uint32_t offset, size_t bytes) {
        if (bytes) bo_.sync(XCL_BO_SYNC_BO_FROM_DEVICE, bytes, offset);
    }

    void configure(uint32_t grid, uint32_t threads, uint32_t a, uint32_t b, uint32_t c,
                   uint32_t arg0) {
        write(REG_BASE_LO, static_cast<uint32_t>(base()));
        write(REG_BASE_HI, static_cast<uint32_t>(base() >> 32));
        write(REG_GRID, grid);
        write(REG_BLOCK_DIM, threads);
        write(REG_PTR_A, a);
        write(REG_PTR_B, b);
        write(REG_PTR_C, c);
        write(REG_ARG0, arg0);
    }

    void start() { write(REG_CTRL, 1); }
    bool done() { return (read(REG_CTRL) & 6) == 6; }
    void check_status() {
        uint32_t status = read(REG_STATUS);
        if (status) die("STATUS = " + std::to_string(status));
    }

  private:
    xrt::kernel kernel_{};
    xrt::bo bo_{};
    int group_ = -1;
    uint32_t shape_ = 0;
    uint32_t* map_ = nullptr;
};

}  // namespace skein
