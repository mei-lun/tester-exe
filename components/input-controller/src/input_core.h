#pragma once

#include <cstdint>
#include <memory>
#include <string>
#include <vector>

#include "input_backend.h"

namespace testbox {

// 鼠标相对位移的单次上限。沿用原桥接协议的取值；SendInput 本身没有这个限制。
constexpr int kMaxRelativeDelta = 127;

struct InputConfig {
    std::int32_t maxTextLength = 128;   // TypeText 的最大字符数
    std::int32_t maxHoldMs = 3000;      // KeyDown / ButtonDown 的最长保持时间
    std::int32_t pressDelayMs = 30;     // 单击、单键从按下到释放的间隔
    std::int32_t typeCharDelayMs = 30;  // TypeText 相邻字符之间的额外间隔
    std::int32_t watchdogTickMs = 10;   // 看门狗巡检周期
    bool moveToEnabled = false;         // 绝对移动默认关闭，坐标语义验证通过后才打开
};

// 以下为硬上限：COM 接口的属性和测试都不能突破。
constexpr std::int32_t kHardMaxTextLength = 256;
constexpr std::int32_t kHardMaxHoldMs = 60000;
constexpr std::int32_t kHardMaxPressDelayMs = 1000;
constexpr std::int32_t kHardMaxTypeCharDelayMs = 1000;
constexpr std::int32_t kMinWatchdogTickMs = 1;
constexpr std::int32_t kHardMaxWatchdogTickMs = 1000;

// 检查配置是否在硬上限之内、各时间参数是否自洽。返回空串表示合法。
std::string validateConfig(const InputConfig& config);

enum class InputCode {
    Ok,
    InvalidArgument,        // 参数不合法，没有发出任何输入
    NotArmed,               // 还没有 arm，没有发出任何输入
    DriverUnavailable,      // 输入后端不可用
    DriverError,            // 输入后端操作失败（SendInput 被系统拒绝等）
    MoveFailed,             // 光标到不了目标位置
    UnsupportedOperation,   // 输入后端没有这项能力（滚轮、未启用的绝对移动）
    RolloverFull,           // 同时按住的键超过 6 个
    InvalidState,           // 当前按住的状态不允许这个动作
    UnsupportedCharacter,   // 文本里有无法键入的字符
    ShuttingDown,           // 已经 shutdown
    Aborted,                // 被 abort() 中止
    InternalError,          // 未预期的异常
};

// 错误码的名称（"INVALID_ARGUMENT" 等），与原桥接协议的错误码一致。
const char* inputCodeName(InputCode code);

struct InputResult {
    InputCode code = InputCode::Ok;
    std::string message;   // 失败原因；成功时为空
    long x = 0;            // 移动或点击之后的光标位置
    long y = 0;
    int typed = 0;         // TypeText 已经打出的字符数
    bool released = true;  // 是否确认没有遗留的按下状态
};

struct InputStatus {
    bool armed = false;
    bool connected = false;
    bool shuttingDown = false;
    bool releaseConfirmed = true;  // false 表示系统上可能还有未释放的按键或鼠标键
    std::vector<std::string> heldKeys;      // 规范键名，已排序
    std::vector<std::string> heldButtons;   // left / right / middle
    std::string armContext;
    std::string lastError;
    std::uint64_t expiredHoldCount = 0;     // 看门狗累计释放到期的长按次数
    std::vector<std::string> lastExpiredKeys;
    std::vector<std::string> lastExpiredButtons;
    BackendCapabilities capabilities;
    InputConfig config;  // 当前生效的配置
};

// 输入核心：动作分发、arm 状态、长按记录与看门狗。它只认识 InputBackend，不依赖 COM。
// 所有公开方法都可以从任意线程调用；每个动作在调用线程上同步执行。
//
// 行为约定：
// - 默认 DISARMED：arm() 之前任何动作都被拒绝，不发送输入。
// - 长按有上限：KeyDown、ButtonDown 按下的键和鼠标键到达 maxHoldMs 后由看门狗自动释放。
// - 动作失败（后端错误、移动不到位）后自动解除 arm 并释放全部输入，调用方需要重新 arm。
// - 只释放自己按下的键和鼠标键，不碰使用者手里正按着的。
class InputCore {
public:
    // config 不合法时抛 std::invalid_argument。
    explicit InputCore(std::shared_ptr<InputBackend> backend, InputConfig config = InputConfig());
    ~InputCore();
    InputCore(const InputCore&) = delete;
    InputCore& operator=(const InputCore&) = delete;

    InputConfig config() const;
    // 只在未 arm 时可以修改。不合法返回 InvalidArgument，已 arm 返回 InvalidState。
    InputResult setConfig(const InputConfig& config);
    InputStatus status() const;

    // 控制输入的开关。
    InputResult arm(const std::string& context);
    // 立即拒绝后续动作，并释放全部按键和鼠标键。正在执行的动作会先跑完。
    InputResult disarm();
    // 释放全部按键和鼠标键，不改变 arm 状态。
    InputResult releaseAll();
    // 中止：之后不再开始新动作；正在打字的 typeText 在下一个字符之前停下并释放。不阻塞。
    void abort();
    // 停止接收动作、释放全部输入并断开后端；可重复调用。之后只接受 status() 和 shutdown()。
    InputResult shutdown();

    // 以下动作在未 arm 时一律返回 NotArmed，非法参数无论是否 arm 都返回 InvalidArgument，且不发送输入。
    InputResult moveRelative(int dx, int dy);
    // 需要 config.moveToEnabled。坐标是虚拟桌面的物理像素，右下角是开区间。
    InputResult moveTo(long x, long y);
    InputResult click(const std::string& button);
    // 先移动到 (x, y) 再单击；移动失败时不点击。
    InputResult clickAt(const std::string& button, long x, long y);
    InputResult buttonDown(const std::string& button);
    InputResult buttonUp(const std::string& button);
    InputResult keyTap(const std::string& key, const std::vector<std::string>& modifiers);
    InputResult keyDown(const std::string& key);
    InputResult keyUp(const std::string& key);
    InputResult typeText(const std::string& text);

private:
    struct Impl;
    std::unique_ptr<Impl> impl_;
};

}  // namespace testbox
