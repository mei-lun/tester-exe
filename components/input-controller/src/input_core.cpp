#include "input_core.h"

#include <algorithm>
#include <chrono>
#include <condition_variable>
#include <cstddef>
#include <map>
#include <mutex>
#include <optional>
#include <stdexcept>
#include <thread>
#include <utility>

#include "key_table.h"
#include "version.h"

namespace testbox {
namespace {

using Clock = std::chrono::steady_clock;
constexpr char kLeftShiftName[] = "LEFTSHIFT";

InputResult failure(InputCode code, std::string message) {
    InputResult result;
    result.code = code;
    result.message = std::move(message);
    return result;
}

std::optional<MouseButton> parseMouseButton(const std::string& name) {
    if (name == "left") {
        return MouseButton::Left;
    }
    if (name == "right") {
        return MouseButton::Right;
    }
    if (name == "middle") {
        return MouseButton::Middle;
    }
    return std::nullopt;
}

// 字符数按 UTF-8 码点计，不是字节数。
std::size_t characterCount(const std::string& text) {
    std::size_t count = 0;
    for (const unsigned char byte : text) {
        if ((byte & 0xC0) != 0x80) {
            ++count;
        }
    }
    return count;
}

}  // namespace

std::string validateConfig(const InputConfig& c) {
    if (c.maxTextLength < 1 || c.maxTextLength > kHardMaxTextLength) {
        return "MaxTextLength must be between 1 and " + std::to_string(kHardMaxTextLength);
    }
    if (c.maxHoldMs < 1 || c.maxHoldMs > kHardMaxHoldMs) {
        return "MaxHoldMs must be between 1 and " + std::to_string(kHardMaxHoldMs);
    }
    if (c.pressDelayMs < 0 || c.pressDelayMs > kHardMaxPressDelayMs) {
        return "PressDelayMs must be between 0 and " + std::to_string(kHardMaxPressDelayMs);
    }
    if (c.typeCharDelayMs < 0 || c.typeCharDelayMs > kHardMaxTypeCharDelayMs) {
        return "TypeCharDelayMs must be between 0 and " + std::to_string(kHardMaxTypeCharDelayMs);
    }
    if (c.watchdogTickMs < kMinWatchdogTickMs || c.watchdogTickMs > kHardMaxWatchdogTickMs) {
        return "WatchdogTickMs must be between " + std::to_string(kMinWatchdogTickMs) + " and " +
               std::to_string(kHardMaxWatchdogTickMs);
    }
    // 单击、单键的按下时长必须短于最长保持时间，否则看门狗会在一次正常敲击中途把键释放掉。
    if (c.pressDelayMs >= c.maxHoldMs) {
        return "PressDelayMs must be smaller than MaxHoldMs";
    }
    return {};
}

const char* inputCodeName(InputCode code) {
    switch (code) {
        case InputCode::Ok: return "OK";
        case InputCode::InvalidArgument: return "INVALID_ARGUMENT";
        case InputCode::NotArmed: return "NOT_ARMED";
        case InputCode::DriverUnavailable: return "DRIVER_UNAVAILABLE";
        case InputCode::DriverError: return "DRIVER_ERROR";
        case InputCode::MoveFailed: return "MOVE_FAILED";
        case InputCode::UnsupportedOperation: return "UNSUPPORTED_OPERATION";
        case InputCode::RolloverFull: return "ROLLOVER_FULL";
        case InputCode::InvalidState: return "INVALID_STATE";
        case InputCode::UnsupportedCharacter: return "UNSUPPORTED_CHARACTER";
        case InputCode::ShuttingDown: return "SHUTTING_DOWN";
        case InputCode::Aborted: return "ABORTED";
        case InputCode::InternalError: return "INTERNAL_ERROR";
    }
    return "UNKNOWN";
}

struct InputCore::Impl {
    std::shared_ptr<InputBackend> backend;
    InputConfig config;  // 未 arm 时可以修改

    mutable std::mutex mutex;  // 保护下面的全部状态；发送输入时也持有它
    bool armed = false;
    bool shuttingDown = false;
    bool abortRequested = false;  // abort() 置位，下一次 arm 清除
    bool actionInProgress = false;
    bool releaseConfirmed = true;  // 是否确认系统上没有遗留的按下状态
    std::string lastDriverError;
    std::string armContext;
    std::map<std::uint8_t, Clock::time_point> heldKeys;      // usage → 到期时间
    std::map<std::string, Clock::time_point> heldModifiers;  // 规范键名 → 到期时间
    std::map<std::string, Clock::time_point> heldButtons;    // left / right / middle → 到期时间
    std::uint64_t expiredHoldCount = 0;
    std::vector<std::string> lastExpiredKeys;
    std::vector<std::string> lastExpiredButtons;

    std::mutex shutdownMutex;  // 串行化 shutdown()
    std::condition_variable watchdogCv;
    std::condition_variable actionCv;  // shutdown 等待进行中的动作结束
    bool stopWatchdog = false;  // 受 mutex 保护
    std::thread watchdog;

    explicit Impl(std::shared_ptr<InputBackend> inputBackend, InputConfig initialConfig)
        : backend(std::move(inputBackend)), config(initialConfig) {
        if (!backend) {
            throw std::invalid_argument("backend must not be null");
        }
        watchdog = std::thread([this] { watchdogLoop(); });
    }

    Impl(const Impl&) = delete;
    Impl& operator=(const Impl&) = delete;

    ~Impl() {
        try {
            shutdown();
        } catch (const std::exception&) {
            // 析构里不能再抛异常。
        }
    }

    bool hasHoldsLocked() const { return !(heldKeys.empty() && heldModifiers.empty() && heldButtons.empty()); }

    Clock::time_point holdDeadline() const {
        return Clock::now() + std::chrono::milliseconds(config.maxHoldMs);
    }

    std::uint8_t modifierMaskLocked() const {
        std::uint8_t mask = 0;
        for (const auto& entry : heldModifiers) {
            const std::optional<KeyDef> def = findKey(entry.first);
            if (def) {
                mask = static_cast<std::uint8_t>(mask | def->value);
            }
        }
        return mask;
    }

    // 按当前长按记录渲染并发送一份完整的键盘状态。键盘状态是唯一的真相来源，
    // 每次变化后整体重发，中途失败时只要再发一份空状态就能全部释放。
    void sendKeyboardLocked() {
        std::uint8_t keys[kKeyboardRollover] = {};
        std::size_t index = 0;
        for (const auto& entry : heldKeys) {
            if (index == kKeyboardRollover) {
                break;
            }
            keys[index++] = entry.first;
        }
        backend->keyboardReport(modifierMaskLocked(), keys);
    }

    std::vector<std::string> heldKeyNamesLocked() const {
        std::vector<std::string> names;
        for (const auto& entry : heldKeys) {
            names.emplace_back(keyName(entry.first));
        }
        for (const auto& entry : heldModifiers) {
            names.push_back(entry.first);
        }
        return names;
    }

    std::vector<std::string> heldButtonNamesLocked() const {
        std::vector<std::string> names;
        for (const auto& entry : heldButtons) {
            names.push_back(entry.first);
        }
        return names;
    }

    // 清空长按记录并发送中性状态：一份空键盘状态加三个鼠标键的释放。
    // 返回 true 表示全部都发送成功，可以确认系统上没有遗留的按下状态。
    bool releaseAllLocked() {
        heldKeys.clear();
        heldModifiers.clear();
        heldButtons.clear();
        if (!backend->connected()) {
            return releaseConfirmed;
        }
        bool released = true;
        try {
            sendKeyboardLocked();
        } catch (const BackendError&) {
            released = false;
        }
        for (const MouseButton button : {MouseButton::Left, MouseButton::Right, MouseButton::Middle}) {
            try {
                backend->mouseButton(button, false);
            } catch (const BackendError&) {
                released = false;
            }
        }
        releaseConfirmed = released;
        return released;
    }

    // 后端故障的统一处理：解除 arm、尽力释放、断开并立即重连一次。
    // 重连成功就再发一轮中性状态，补上故障瞬间来不及释放的按键/鼠标键。
    InputResult failDriverLocked(InputCode code, const std::string& message, InputResult detail = {}) {
        armed = false;
        armContext.clear();
        lastDriverError = message;
        bool released = releaseAllLocked();
        backend->disconnect();
        std::string connectError;
        if (backend->connect(connectError)) {
            if (releaseAllLocked()) {
                released = true;
            }
        } else {
            lastDriverError = message + "; reconnect failed: " + connectError;
        }
        detail.code = code;
        detail.message = message;
        detail.released = released;
        return detail;
    }

    InputResult validateRelative(int dx, int dy) const {
        if (dx < -kMaxRelativeDelta || dx > kMaxRelativeDelta || dy < -kMaxRelativeDelta || dy > kMaxRelativeDelta) {
            return failure(InputCode::InvalidArgument,
                           "dx and dy must be integers in [-127, 127]");
        }
        return {};
    }

    static InputResult validateButton(const std::string& button) {
        if (!parseMouseButton(button)) {
            return failure(InputCode::InvalidArgument, "button must be one of: left, right, middle");
        }
        return {};
    }

    static InputResult validateKey(const std::string& key) {
        if (!findKey(key)) {
            return failure(InputCode::InvalidArgument, "unknown key name");
        }
        return {};
    }

    // 已经被 KeyDown 按住的键无法再敲一次：敲击结束时的释放会连带放掉调用方的长按。
    InputResult validateKeyTap(const std::string& key, const std::vector<std::string>& modifiers) const {
        const std::optional<KeyDef> def = findKey(key);
        if (!def) {
            return failure(InputCode::InvalidArgument, "unknown key name");
        }
        const bool held = def->kind == KeyKind::Usage ? heldKeys.count(def->value) > 0
                                                      : heldModifiers.count(std::string(def->name)) > 0;
        if (held) {
            return failure(InputCode::InvalidState, "the key is already held by KeyDown and cannot be tapped");
        }
        for (const std::string& name : modifiers) {
            const std::optional<KeyDef> mod = findKey(name);
            if (!mod || mod->kind != KeyKind::Modifier) {
                return failure(InputCode::InvalidArgument, "modifiers must contain modifier key names only");
            }
        }
        return {};
    }

    InputResult validateText(const std::string& text) const {
        if (static_cast<std::int64_t>(characterCount(text)) > config.maxTextLength) {
            return failure(InputCode::InvalidArgument,
                           "text is longer than MaxTextLength (" + std::to_string(config.maxTextLength) + ")");
        }
        for (const char c : text) {
            const std::optional<CharDef> def = mapAsciiChar(c);
            if (!def) {
                return failure(InputCode::UnsupportedCharacter,
                               "text contains a character that cannot be typed (printable ASCII, \\n and \\t only)");
            }
            // 被 KeyDown 占用的键打不出对应的字符；与其悄悄跳过，不如整段拒绝。
            if (heldKeys.count(def->usage) > 0) {
                return failure(InputCode::InvalidState,
                               std::string("text needs a key that is already held: ") + std::string(keyName(def->usage)));
            }
        }
        return {};
    }

    InputResult arm(const std::string& context) {
        std::lock_guard<std::mutex> lock(mutex);
        if (shuttingDown) {
            return failure(InputCode::ShuttingDown, "the controller is shutting down");
        }
        if (!backend->connected()) {
            std::string connectError;
            if (!backend->connect(connectError)) {
                lastDriverError = connectError;
                return failure(InputCode::DriverUnavailable,
                               "the input backend is not available: " + connectError);
            }
            // 新连接先发一轮中性状态，清掉上一次可能留在系统里的按下状态。
            releaseAllLocked();
        }
        armed = true;
        armContext = context;
        lastDriverError.clear();
        abortRequested = false;
        return {};
    }

    InputResult disarm() {
        std::lock_guard<std::mutex> lock(mutex);
        if (shuttingDown) {
            return failure(InputCode::ShuttingDown, "the controller is shutting down");
        }
        // disarm 立即拒绝后续动作，并释放全部按键和鼠标键。
        armed = false;
        armContext.clear();
        InputResult result;
        result.released = releaseAllLocked();
        return result;
    }

    InputResult releaseAll() {
        std::lock_guard<std::mutex> lock(mutex);
        if (shuttingDown) {
            return failure(InputCode::ShuttingDown, "the controller is shutting down");
        }
        InputResult result;
        result.released = releaseAllLocked();
        return result;
    }

    void abort() {
        std::lock_guard<std::mutex> lock(mutex);
        abortRequested = true;
        if (actionInProgress) {
            return;  // 正在执行的动作在下一个字符之前停下，并由它完成释放
        }
        armed = false;
        armContext.clear();
        releaseAllLocked();
    }

    InputResult moveRelativeLocked(int dx, int dy) {
        backend->mouseRelative(dx, dy);
        return {};
    }

    // 一次绝对移动到位后核对光标位置；到不了目标时解除 arm 并释放，调用方需要重新 arm。
    InputResult moveToLocked(long x, long y) {
        if (!config.moveToEnabled) {
            return failure(InputCode::UnsupportedOperation,
                           "absolute move is disabled until the coordinate semantics are verified on the target system");
        }
        long left = 0;
        long top = 0;
        long right = 0;
        long bottom = 0;
        if (!backend->getVirtualDesktopRect(left, top, right, bottom)) {
            return failure(InputCode::DriverError, "the virtual desktop rectangle is unavailable");
        }
        if (x < left || x >= right || y < top || y >= bottom) {
            return failure(InputCode::InvalidArgument, "target lies outside the virtual desktop");
        }
        const bool reached = backend->mouseMoveTo(x, y);
        InputResult result;
        // 读不到光标位置不影响对这次移动成败的判断。
        try {
            backend->getCursorPos(result.x, result.y);
        } catch (const BackendError&) {
        }
        if (reached) {
            return result;
        }
        return failDriverLocked(InputCode::MoveFailed, "the cursor did not reach the target", std::move(result));
    }

    // 一次点击封装成完整的 按下 → 短延迟 → 释放，不由调用方分开维护按键状态。
    InputResult clickLocked(const std::string& button, bool hasPosition, long x, long y,
                            std::unique_lock<std::mutex>& lock) {
        InputResult result;
        if (hasPosition) {
            result = moveToLocked(x, y);
            if (result.code != InputCode::Ok) {
                return result;  // 移动失败时不点击
            }
        }
        const MouseButton parsed = *parseMouseButton(button);
        backend->mouseButton(parsed, true);
        lock.unlock();
        std::this_thread::sleep_for(std::chrono::milliseconds(config.pressDelayMs));
        lock.lock();
        backend->mouseButton(parsed, false);
        return result;
    }

    InputResult buttonLocked(const std::string& button, bool down) {
        const MouseButton parsed = *parseMouseButton(button);
        if (down) {
            // 已经按住的鼠标键不重复发送，也不延长到期时间。
            if (heldButtons.emplace(button, holdDeadline()).second) {
                backend->mouseButton(parsed, true);
            }
            return {};
        }
        heldButtons.erase(button);
        backend->mouseButton(parsed, false);
        return {};
    }

    InputResult keyLocked(const std::string& key, bool down) {
        const std::optional<KeyDef> def = findKey(key);
        const std::string name(def->name);
        if (!down) {
            // 释放操作永远向后端发一份完整状态：即使记录里没有这个键，也把当前状态整体重发一遍。
            // 调用方在按键状态不确定时，可以对所有键逐一释放来强制回到松开状态。
            if (def->kind == KeyKind::Modifier) {
                heldModifiers.erase(name);
            } else {
                heldKeys.erase(def->value);
            }
            sendKeyboardLocked();
            return {};
        }
        // 已经按住的键不重复发送，也不延长到期时间。
        if (def->kind == KeyKind::Modifier) {
            if (heldModifiers.emplace(name, holdDeadline()).second) {
                sendKeyboardLocked();
            }
        } else if (heldKeys.count(def->value) == 0) {
            if (heldKeys.size() >= kKeyboardRollover) {
                return failure(InputCode::RolloverFull, "at most 6 keys can be held at once");
            }
            heldKeys.emplace(def->value, holdDeadline());
            sendKeyboardLocked();
        }
        return {};
    }

    InputResult keyTapLocked(const std::string& key, const std::vector<std::string>& modifiers,
                             std::unique_lock<std::mutex>& lock) {
        const std::optional<KeyDef> mainKey = findKey(key);
        std::vector<KeyDef> mods;
        for (const std::string& name : modifiers) {
            const std::optional<KeyDef> def = findKey(name);
            if (std::none_of(mods.begin(), mods.end(), [&](const KeyDef& existing) { return existing.name == def->name; })) {
                mods.push_back(*def);
            }
        }
        const bool usageKey = mainKey->kind == KeyKind::Usage;
        const std::string mainName(mainKey->name);
        const bool mainIsNew = usageKey ? heldKeys.count(mainKey->value) == 0 : heldModifiers.count(mainName) == 0;
        if (usageKey && mainIsNew && heldKeys.size() >= kKeyboardRollover) {
            return failure(InputCode::RolloverFull, "at most 6 keys can be held at once");
        }

        // 先按修饰键、再按主键；释放时逆序。只动本次新增的部分，不碰调用方已经按住的键。
        std::vector<std::string> addedMods;
        for (const KeyDef& mod : mods) {
            if (heldModifiers.emplace(std::string(mod.name), holdDeadline()).second) {
                addedMods.emplace_back(mod.name);
                sendKeyboardLocked();
            }
        }
        if (mainIsNew) {
            if (usageKey) {
                heldKeys.emplace(mainKey->value, holdDeadline());
            } else {
                heldModifiers.emplace(mainName, holdDeadline());
            }
        }
        sendKeyboardLocked();
        lock.unlock();
        std::this_thread::sleep_for(std::chrono::milliseconds(config.pressDelayMs));
        lock.lock();
        if (usageKey) {
            heldKeys.erase(mainKey->value);
        } else {
            heldModifiers.erase(mainName);
        }
        sendKeyboardLocked();
        for (auto it = addedMods.rbegin(); it != addedMods.rend(); ++it) {
            heldModifiers.erase(*it);
            sendKeyboardLocked();
        }
        return {};
    }

    InputResult typeTextLocked(const std::string& text, std::unique_lock<std::mutex>& lock) {
        std::vector<CharDef> plan;
        plan.reserve(text.size());
        for (const char c : text) {
            plan.push_back(*mapAsciiChar(c));  // 取值校验已确认每个字符都能映射
        }
        // 整段文本都能映射之后才开始发送，保证被拒绝的文本不会打出前半段。
        std::size_t typed = 0;
        try {
            for (std::size_t i = 0; i < plan.size(); ++i) {
                // 被 abort() 中止，或者执行期间收到了 shutdown()：在下一个字符之前停下并释放。
                if (abortRequested || shuttingDown) {
                    InputResult result = failure(InputCode::Aborted, "typing was stopped before the text was finished");
                    result.typed = static_cast<int>(typed);
                    result.released = releaseAllLocked();
                    return result;
                }
                const bool shiftAdded =
                    plan[i].shift && heldModifiers.emplace(kLeftShiftName, holdDeadline()).second;
                const bool keyAdded = heldKeys.emplace(plan[i].usage, holdDeadline()).second;
                if (shiftAdded || keyAdded) {
                    sendKeyboardLocked();
                }
                lock.unlock();
                std::this_thread::sleep_for(std::chrono::milliseconds(config.pressDelayMs));
                lock.lock();
                if (keyAdded) {
                    heldKeys.erase(plan[i].usage);
                }
                if (shiftAdded) {
                    heldModifiers.erase(kLeftShiftName);
                }
                if (keyAdded || shiftAdded) {
                    sendKeyboardLocked();
                }
                ++typed;
                if (i + 1 < plan.size()) {
                    lock.unlock();
                    std::this_thread::sleep_for(std::chrono::milliseconds(config.typeCharDelayMs));
                    lock.lock();
                }
            }
        } catch (const BackendError& e) {
            // 中途失败：带上已经打出的字符数，再走统一的后端故障处理。
            InputResult detail;
            detail.typed = static_cast<int>(typed);
            return failDriverLocked(InputCode::DriverError,
                                    std::string("driver operation failed while typing: ") + e.what(), std::move(detail));
        }
        InputResult result;
        result.typed = static_cast<int>(typed);
        return result;
    }

    // 执行一个动作：取值校验 → arm 状态 → 中止标志 → 调用后端。
    // validate 和 action 都在持有 mutex 时调用；action 可以解锁睡眠，但返回时必须重新加锁。
    template <typename Validate, typename Action>
    InputResult run(Validate&& validate, Action&& action) {
        try {
            // lock 声明在 try 之内：动作抛异常时先由它解锁，下面的 catch 才能重新加锁。
            std::unique_lock<std::mutex> lock(mutex);
            if (shuttingDown) {
                return failure(InputCode::ShuttingDown, "the controller is shutting down");
            }
            // 取值校验与 arm 状态无关：非法参数无论处于什么状态都返回同一种错误，且不发送任何输入。
            const InputResult problem = validate();
            if (problem.code != InputCode::Ok) {
                return problem;
            }
            // 默认 DISARMED：后端连接成功也不自动启用输入，必须由调用方显式 arm。
            if (!armed) {
                return failure(InputCode::NotArmed, "input is rejected until the caller arms the controller");
            }
            if (!backend->connected()) {
                return failDriverLocked(InputCode::DriverUnavailable, "the input backend is not connected");
            }
            if (abortRequested) {
                return failure(InputCode::Aborted, "the action was aborted before it started");
            }
            InputResult result;
            {
                actionInProgress = true;
                struct Guard {
                    Impl& self;
                    ~Guard() {
                        self.actionInProgress = false;
                        self.actionCv.notify_all();
                    }
                } guard{*this};
                result = action(lock);
            }
            if (abortRequested) {
                // 动作执行期间收到了中止请求：不再接受新动作，并把输入全部释放。
                armed = false;
                armContext.clear();
                if (result.code == InputCode::Ok) {
                    result.released = releaseAllLocked();
                }
            }
            if (hasHoldsLocked()) {
                watchdogCv.notify_all();
            }
            return result;
        } catch (const BackendError& e) {
            // 后端错误：解除 arm，不继续执行动作。
            std::lock_guard<std::mutex> lock(mutex);
            return failDriverLocked(InputCode::DriverError, std::string("driver operation failed: ") + e.what());
        } catch (const std::exception& e) {
            return failure(InputCode::InternalError, e.what());
        }
    }

    // 释放到期的长按。没有到期项时返回 false。
    bool expireHoldsLocked() {
        const Clock::time_point now = Clock::now();
        std::vector<std::string> keys;
        for (auto it = heldKeys.begin(); it != heldKeys.end();) {
            if (it->second <= now) {
                keys.emplace_back(keyName(it->first));
                it = heldKeys.erase(it);
            } else {
                ++it;
            }
        }
        for (auto it = heldModifiers.begin(); it != heldModifiers.end();) {
            if (it->second <= now) {
                keys.push_back(it->first);
                it = heldModifiers.erase(it);
            } else {
                ++it;
            }
        }
        std::vector<std::string> buttons;
        for (auto it = heldButtons.begin(); it != heldButtons.end();) {
            if (it->second <= now) {
                buttons.push_back(it->first);
                it = heldButtons.erase(it);
            } else {
                ++it;
            }
        }
        if (keys.empty() && buttons.empty()) {
            return false;
        }
        bool failed = false;
        try {
            sendKeyboardLocked();
        } catch (const BackendError&) {
            failed = true;
        }
        for (const std::string& name : buttons) {
            try {
                backend->mouseButton(*parseMouseButton(name), false);
            } catch (const BackendError&) {
                failed = true;
            }
        }
        ++expiredHoldCount;
        lastExpiredKeys = std::move(keys);
        lastExpiredButtons = std::move(buttons);
        if (failed) {
            // 释放失败说明后端已经不可用：解除 arm 并断开，等下一次 arm 重新连接。
            armed = false;
            armContext.clear();
            releaseConfirmed = false;
            lastDriverError = "releasing an expired hold failed";
            backend->disconnect();
        }
        return true;
    }

    void watchdogLoop() {
        std::unique_lock<std::mutex> lock(mutex);
        while (!stopWatchdog) {
            // 没有长按时不轮询：等到有新的长按或需要停止时再醒来。
            watchdogCv.wait(lock, [this] { return stopWatchdog || hasHoldsLocked(); });
            if (stopWatchdog) {
                break;
            }
            expireHoldsLocked();
            watchdogCv.wait_for(lock, std::chrono::milliseconds(config.watchdogTickMs));
        }
    }

    InputResult shutdown() {
        std::lock_guard<std::mutex> shutdownLock(shutdownMutex);
        std::unique_lock<std::mutex> lock(mutex);
        if (shuttingDown) {
            InputResult result;
            result.released = releaseConfirmed;
            return result;
        }
        shuttingDown = true;
        armed = false;
        armContext.clear();
        // 进行中的动作（TypeText 发现已关闭就会停下）跑完之前不能释放和断开。
        actionCv.wait(lock, [this] { return !actionInProgress; });
        stopWatchdog = true;
        lock.unlock();
        watchdogCv.notify_all();
        if (watchdog.joinable()) {
            watchdog.join();
        }
        lock.lock();
        releaseAllLocked();
        backend->disconnect();
        InputResult result;
        result.released = releaseConfirmed;
        return result;
    }

    InputStatus statusLocked() const {
        InputStatus status;
        status.armed = armed;
        status.connected = backend->connected();
        status.shuttingDown = shuttingDown;
        status.releaseConfirmed = releaseConfirmed;
        status.heldKeys = heldKeyNamesLocked();
        status.heldButtons = heldButtonNamesLocked();
        status.armContext = armContext;
        status.lastError = lastDriverError;
        status.expiredHoldCount = expiredHoldCount;
        status.lastExpiredKeys = lastExpiredKeys;
        status.lastExpiredButtons = lastExpiredButtons;
        status.capabilities = backend->capabilities();
        status.config = config;
        return status;
    }
};

InputCore::InputCore(std::shared_ptr<InputBackend> backend, InputConfig config) {
    const std::string problem = validateConfig(config);
    if (!problem.empty()) {
        throw std::invalid_argument("invalid input config: " + problem);
    }
    impl_ = std::make_unique<Impl>(std::move(backend), config);
}

InputCore::~InputCore() = default;

InputConfig InputCore::config() const {
    std::lock_guard<std::mutex> lock(impl_->mutex);
    return impl_->config;
}

InputResult InputCore::setConfig(const InputConfig& config) {
    std::lock_guard<std::mutex> lock(impl_->mutex);
    const std::string problem = validateConfig(config);
    if (!problem.empty()) {
        return failure(InputCode::InvalidArgument, problem);
    }
    if (impl_->armed) {
        return failure(InputCode::InvalidState, "settings can only be changed while the controller is not armed");
    }
    impl_->config = config;
    return {};
}

InputStatus InputCore::status() const {
    std::lock_guard<std::mutex> lock(impl_->mutex);
    return impl_->statusLocked();
}

InputResult InputCore::arm(const std::string& context) {
    return impl_->arm(context);
}

InputResult InputCore::disarm() {
    return impl_->disarm();
}

InputResult InputCore::releaseAll() {
    return impl_->releaseAll();
}

void InputCore::abort() {
    impl_->abort();
}

InputResult InputCore::shutdown() {
    return impl_->shutdown();
}

InputResult InputCore::moveRelative(int dx, int dy) {
    return impl_->run([&] { return impl_->validateRelative(dx, dy); },
                      [&](std::unique_lock<std::mutex>&) { return impl_->moveRelativeLocked(dx, dy); });
}

InputResult InputCore::moveTo(long x, long y) {
    return impl_->run([] { return InputResult{}; },
                      [&](std::unique_lock<std::mutex>&) { return impl_->moveToLocked(x, y); });
}

InputResult InputCore::click(const std::string& button) {
    return impl_->run([&] { return Impl::validateButton(button); },
                      [&](std::unique_lock<std::mutex>& lock) { return impl_->clickLocked(button, false, 0, 0, lock); });
}

InputResult InputCore::clickAt(const std::string& button, long x, long y) {
    return impl_->run([&] { return Impl::validateButton(button); },
                      [&](std::unique_lock<std::mutex>& lock) { return impl_->clickLocked(button, true, x, y, lock); });
}

InputResult InputCore::buttonDown(const std::string& button) {
    return impl_->run([&] { return Impl::validateButton(button); },
                      [&](std::unique_lock<std::mutex>&) { return impl_->buttonLocked(button, true); });
}

InputResult InputCore::buttonUp(const std::string& button) {
    return impl_->run([&] { return Impl::validateButton(button); },
                      [&](std::unique_lock<std::mutex>&) { return impl_->buttonLocked(button, false); });
}

InputResult InputCore::keyTap(const std::string& key, const std::vector<std::string>& modifiers) {
    return impl_->run([&] { return impl_->validateKeyTap(key, modifiers); },
                      [&](std::unique_lock<std::mutex>& lock) { return impl_->keyTapLocked(key, modifiers, lock); });
}

InputResult InputCore::keyDown(const std::string& key) {
    return impl_->run([&] { return Impl::validateKey(key); },
                      [&](std::unique_lock<std::mutex>&) { return impl_->keyLocked(key, true); });
}

InputResult InputCore::keyUp(const std::string& key) {
    return impl_->run([&] { return Impl::validateKey(key); },
                      [&](std::unique_lock<std::mutex>&) { return impl_->keyLocked(key, false); });
}

InputResult InputCore::typeText(const std::string& text) {
    return impl_->run([&] { return impl_->validateText(text); },
                      [&](std::unique_lock<std::mutex>& lock) { return impl_->typeTextLocked(text, lock); });
}

}  // namespace testbox
