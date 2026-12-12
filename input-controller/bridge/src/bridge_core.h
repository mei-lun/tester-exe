#pragma once

#include <cstdint>
#include <functional>
#include <memory>
#include <string>

#include "input_backend.h"
#include "protocol.h"

namespace hidbridge {

struct BridgeConfig {
    std::int32_t maxTextLength = 128;   // type_text 的最大字符数
    std::int32_t maxHoldMs = 3000;      // key_down / button_down 的最长保持时间
    std::int32_t pressDelayMs = 30;     // 单击、单键从按下到释放的间隔
    std::int32_t typeCharDelayMs = 30;  // type_text 相邻字符之间的额外间隔
    std::int32_t moveTimeoutMs = 2000;  // 闭环移动的截止时间
    std::int32_t watchdogTickMs = 10;   // 看门狗巡检周期
    bool moveToEnabled = false;         // 绝对移动默认关闭，坐标语义验证通过后才打开
};

// 以下为硬上限：命令行、配置和测试都不能突破。
constexpr std::int32_t kHardMaxTextLength = 256;
constexpr std::int32_t kHardMaxHoldMs = 60000;
constexpr std::int32_t kHardMaxPressDelayMs = 1000;
constexpr std::int32_t kHardMaxTypeCharDelayMs = 1000;
constexpr std::int32_t kMinMoveTimeoutMs = 10;
constexpr std::int32_t kHardMaxMoveTimeoutMs = 30000;
constexpr std::int32_t kMinWatchdogTickMs = 1;
constexpr std::int32_t kHardMaxWatchdogTickMs = 1000;

// 检查配置是否在硬上限之内、各时间参数是否自洽。返回空串表示合法。
std::string validateConfig(const BridgeConfig& config);

// 返回 true 表示对端已经断开，应当中止进行中的动作。
using AbortCheck = std::function<bool()>;

// 桥接核心：命令分发、arm 状态、长按记录与看门狗。它只认识 InputBackend，
// 不依赖 HIDDriverLib 的具体类型，因此可以在没有驱动的机器上完整测试。
class BridgeCore {
public:
    // 事件回调（hold_expired 等）可能来自看门狗线程，实现必须自己保证写入是串行的。
    using EventSink = std::function<void(const std::string& line)>;

    // config 不合法时抛 std::invalid_argument。
    BridgeCore(std::shared_ptr<InputBackend> backend, BridgeConfig config, EventSink eventSink,
               AbortCheck abortCheck);
    ~BridgeCore();
    BridgeCore(const BridgeCore&) = delete;
    BridgeCore& operator=(const BridgeCore&) = delete;

    // 处理一条已通过结构校验的请求，返回完整响应行（不含换行）。
    std::string handle(const Request& request);

    // 启动握手事件行（不含换行）。
    std::string readyLine();

    // 停止接收动作、释放全部输入并断开设备；可重复调用。返回是否确认没有遗留的按下状态。
    bool shutdown();
    bool shuttingDown();
    // 设备调用卡死、无法再安全继续时为 true：调用方写出响应后应当直接退出进程。
    bool fatal();

private:
    struct Impl;
    std::unique_ptr<Impl> impl_;
};

}  // namespace hidbridge
