#include "bridge_core.h"

#include <algorithm>
#include <chrono>
#include <condition_variable>
#include <cstddef>
#include <future>
#include <map>
#include <mutex>
#include <optional>
#include <stdexcept>
#include <thread>
#include <utility>
#include <vector>

#include <nlohmann/json.hpp>

#include "key_table.h"
#include "version.h"

namespace hidbridge {
namespace {

using json = nlohmann::json;
using Clock = std::chrono::steady_clock;
using namespace std::chrono_literals;

// 取消移动之后留给上游循环退出的时间；超过它说明设备调用本身卡死了。
constexpr auto kMoveCancelGrace = 500ms;
constexpr char kLeftShiftName[] = "LEFTSHIFT";

std::string okLine(std::int64_t id, json result) {
    json line{{"id", id}, {"ok", true}, {"result", result.is_null() ? json::object() : std::move(result)}};
    return line.dump();
}

std::string errorLine(std::int64_t id, const char* code, const std::string& message, json data = nullptr) {
    json error{{"code", code}, {"message", message}};
    if (data.is_object()) {
        error["data"] = std::move(data);
    }
    json line{{"id", id}, {"ok", false}, {"error", std::move(error)}};
    return line.dump();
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

}  // namespace

std::string validateConfig(const BridgeConfig& c) {
    if (c.maxTextLength < 1 || c.maxTextLength > kHardMaxTextLength) {
        return "max_text_length must be between 1 and " + std::to_string(kHardMaxTextLength);
    }
    if (c.maxHoldMs < 1 || c.maxHoldMs > kHardMaxHoldMs) {
        return "max_hold_ms must be between 1 and " + std::to_string(kHardMaxHoldMs);
    }
    if (c.pressDelayMs < 0 || c.pressDelayMs > kHardMaxPressDelayMs) {
        return "press_delay_ms must be between 0 and " + std::to_string(kHardMaxPressDelayMs);
    }
    if (c.typeCharDelayMs < 0 || c.typeCharDelayMs > kHardMaxTypeCharDelayMs) {
        return "type_char_delay_ms must be between 0 and " + std::to_string(kHardMaxTypeCharDelayMs);
    }
    if (c.moveTimeoutMs < kMinMoveTimeoutMs || c.moveTimeoutMs > kHardMaxMoveTimeoutMs) {
        return "move_timeout_ms must be between 10 and " + std::to_string(kHardMaxMoveTimeoutMs);
    }
    if (c.watchdogTickMs < kMinWatchdogTickMs || c.watchdogTickMs > kHardMaxWatchdogTickMs) {
        return "watchdog_tick_ms must be between 1 and " + std::to_string(kHardMaxWatchdogTickMs);
    }
    // 单击、单键的按下时长必须短于最长保持时间，否则看门狗会在一次正常敲击中途把键释放掉。
    if (c.pressDelayMs >= c.maxHoldMs) {
        return "press_delay_ms must be smaller than max_hold_ms";
    }
    return {};
}

struct BridgeCore::Impl {
    std::shared_ptr<InputBackend> backend;
    const BridgeConfig config;
    const EventSink eventSink;
    const AbortCheck abortCheck;

    mutable std::mutex mutex;  // 保护下面的全部状态；发送设备报告时也持有它
    bool armed = false;
    bool shuttingDown = false;
    bool fatal = false;
    bool releaseConfirmed = true;  // 是否确认设备上没有遗留的按下状态
    std::string lastDriverError;
    std::string armContext;
    std::map<std::uint8_t, Clock::time_point> heldKeys;      // usage → 到期时间
    std::map<std::string, Clock::time_point> heldModifiers;  // 规范键名 → 到期时间
    std::map<std::string, Clock::time_point> heldButtons;    // left / right / middle → 到期时间

    std::mutex shutdownMutex;
    std::condition_variable watchdogCv;
    bool stopWatchdog = false;  // 受 mutex 保护
    std::thread watchdog;

    Impl(std::shared_ptr<InputBackend> inputBackend, BridgeConfig cfg, EventSink sink, AbortCheck check)
        : backend(std::move(inputBackend)), config(cfg), eventSink(std::move(sink)),
          abortCheck(std::move(check)) {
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
            // 析构里不能再抛异常；释放失败时进程随后就会退出。
        }
    }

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

    // 按当前长按记录渲染并发送一份键盘报告。键盘状态是唯一的真相来源，
    // 每次变化后整体重发，中途失败时只要再发一份空报告就能全部释放。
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

    json capabilitiesLocked() const {
        const BackendCapabilities caps = backend->capabilities();
        return json{{"relative_move", caps.relativeMove}, {"absolute_move", caps.absoluteMove},
                    {"scroll", caps.scroll},           {"key_hold", caps.keyHold},
                    {"modifiers", caps.modifiers}};
    }

    json limitsLocked() const {
        return json{{"max_text_length", config.maxTextLength},
                    {"max_hold_ms", config.maxHoldMs},
                    {"max_mouse_delta", kMaxRelativeDelta},
                    {"press_delay_ms", config.pressDelayMs},
                    {"type_char_delay_ms", config.typeCharDelayMs},
                    {"move_timeout_ms", config.moveTimeoutMs}};
    }

    json statusLocked() const {
        return json{{"connected", backend->connected()},
                    {"armed", armed},
                    {"shutting_down", shuttingDown},
                    {"held_keys", heldKeyNamesLocked()},
                    {"held_buttons", heldButtonNamesLocked()},
                    {"arm_context", armContext},
                    {"move_to_enabled", config.moveToEnabled},
                    {"capabilities", capabilitiesLocked()},
                    {"limits", limitsLocked()},
                    {"last_driver_error", lastDriverError},
                    {"bridge_version", HIDBRIDGE_VERSION},
                    {"protocol", HIDBRIDGE_PROTOCOL_VERSION},
                    {"key_table_version", HIDBRIDGE_KEY_TABLE_VERSION}};
    }

    // 清空长按记录并发送中性报告：一份空键盘报告加三个鼠标键的释放。
    // 返回 true 表示全部报告都发送成功，可以确认设备上没有遗留的按下状态。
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

    // 驱动故障的统一处理：解除 arm、尽力释放、断开并立即重连一次。
    // 重连成功就再发一轮中性报告，补上故障瞬间来不及释放的按键/按钮。
    std::string failDriverLocked(std::int64_t id, const char* code, const std::string& message, json data) {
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
        if (!data.is_object()) {
            data = json::object();
        }
        data["released"] = released;
        return errorLine(id, code, message, std::move(data));
    }

    std::string handleArmLocked(const Request& request) {
        if (!backend->connected()) {
            std::string connectError;
            if (!backend->connect(connectError)) {
                lastDriverError = connectError;
                return errorLine(request.id, "DRIVER_UNAVAILABLE",
                                 "HIDDriver devices are not available: " + connectError);
            }
            // 新连接先发一轮中性报告，清掉上一次桥接异常退出可能留在设备里的按下状态。
            releaseAllLocked();
        }
        armed = true;
        armContext = request.context.value_or("");
        lastDriverError.clear();
        return okLine(request.id, json{{"armed", true}});
    }

    std::string handleMoveRelative(const Request& request) {
        if (*request.dx < -kMaxRelativeDelta || *request.dx > kMaxRelativeDelta ||
            *request.dy < -kMaxRelativeDelta || *request.dy > kMaxRelativeDelta) {
            return errorLine(request.id, "INVALID_ARGUMENT",
                             "dx and dy must be integers in [-127, 127]");
        }
        backend->mouseRelative(*request.dx, *request.dy);
        return okLine(request.id, json{{"completed", true}});
    }

    struct MoveOutcome {
        std::string error;  // 非空表示失败，内容是完整响应行
        long x = 0;
        long y = 0;
    };

    // 上游的闭环移动没有超时：到不了目标就一直循环。放到工作线程执行，这里按截止时间等待，
    // 超时后用 abort() 打断。调用期间必须释放 mutex，否则看门狗无法工作。
    MoveOutcome runMoveTo(std::int64_t id, std::int32_t x, std::int32_t y, std::unique_lock<std::mutex>& lock) {
        MoveOutcome outcome;
        if (!config.moveToEnabled) {
            outcome.error = errorLine(id, "UNSUPPORTED_OPERATION",
                                      "absolute move is disabled until the coordinate semantics are verified on the target system");
            return outcome;
        }
        long left = 0;
        long top = 0;
        long right = 0;
        long bottom = 0;
        if (!backend->getVirtualDesktopRect(left, top, right, bottom)) {
            outcome.error = errorLine(id, "DRIVER_ERROR", "the virtual desktop rectangle is unavailable");
            return outcome;
        }
        if (x < left || x >= right || y < top || y >= bottom) {
            outcome.error = errorLine(id, "INVALID_ARGUMENT", "target lies outside the virtual desktop");
            return outcome;
        }

        // 工作线程自己持有一份后端引用：即使核心先被销毁，设备调用期间对象也保持有效。
        std::packaged_task<bool()> task([backend = backend, x, y] { return backend->mouseMoveTo(x, y); });
        auto future = task.get_future();
        std::thread worker(std::move(task));
        lock.unlock();
        const bool finished =
            future.wait_for(std::chrono::milliseconds(config.moveTimeoutMs)) == std::future_status::ready;
        if (!finished) {
            backend->cancelMouseMove();
            if (future.wait_for(kMoveCancelGrace) != std::future_status::ready) {
                // 设备调用没有返回：不能再碰设备对象。上报后由调用方直接退出进程，
                // 句柄随进程关闭，设备状态按未知处理。
                worker.detach();
                lock.lock();
                armed = false;
                armContext.clear();
                fatal = true;
                releaseConfirmed = false;
                outcome.error = errorLine(id, "ACTION_TIMEOUT",
                                          "the move did not stop after being cancelled; driver state is unknown",
                                          json{{"stuck", true}, {"released", false}});
                return outcome;
            }
        }
        bool reached = false;
        try {
            reached = future.get();
        } catch (const std::exception&) {
            // 取消会关闭鼠标句柄，上游循环里的下一次发报告因此抛错；按超时处理。
        }
        worker.join();
        lock.lock();
        try {
            backend->getCursorPos(outcome.x, outcome.y);
        } catch (const BackendError&) {
            // 读不到光标位置不影响对这次移动成败的判断。
        }
        if (finished && reached) {
            return outcome;
        }
        // 超时取消后上游鼠标对象已失效：解除 arm、重连并释放，调用方需要重新 arm。
        outcome.error = failDriverLocked(id, "ACTION_TIMEOUT",
                                         "the cursor did not reach the target within the move timeout",
                                         json{{"x", outcome.x}, {"y", outcome.y}});
        return outcome;
    }

    std::string handleMoveTo(const Request& request, std::unique_lock<std::mutex>& lock) {
        const MoveOutcome outcome = runMoveTo(request.id, *request.x, *request.y, lock);
        if (!outcome.error.empty()) {
            return outcome.error;
        }
        return okLine(request.id, json{{"completed", true}, {"x", outcome.x}, {"y", outcome.y}});
    }

    std::string handleClick(const Request& request, std::unique_lock<std::mutex>& lock) {
        const std::optional<MouseButton> button = parseMouseButton(*request.button);
        if (!button) {
            return errorLine(request.id, "INVALID_ARGUMENT", "button must be one of: left, right, middle");
        }
        const bool hasPosition = request.x.has_value();
        if (hasPosition != request.y.has_value()) {
            return errorLine(request.id, "INVALID_ARGUMENT", "x and y must be given together");
        }
        MoveOutcome move;
        if (hasPosition) {
            move = runMoveTo(request.id, *request.x, *request.y, lock);
            if (!move.error.empty()) {
                return move.error;
            }
        }
        // 一次点击封装成完整的 按下 → 短延迟 → 释放，不由调用方分开维护按键状态。
        backend->mouseButton(*button, true);
        lock.unlock();
        std::this_thread::sleep_for(std::chrono::milliseconds(config.pressDelayMs));
        lock.lock();
        backend->mouseButton(*button, false);
        json result{{"completed", true}};
        if (hasPosition) {
            result["x"] = move.x;
            result["y"] = move.y;
        }
        return okLine(request.id, std::move(result));
    }

    std::string handleButton(const Request& request, bool down) {
        const std::optional<MouseButton> button = parseMouseButton(*request.button);
        if (!button) {
            return errorLine(request.id, "INVALID_ARGUMENT", "button must be one of: left, right, middle");
        }
        if (down) {
            // 已经按住的按钮不重复发送，也不延长到期时间。
            if (heldButtons.emplace(*request.button, holdDeadline()).second) {
                backend->mouseButton(*button, true);
            }
            return okLine(request.id, json{{"held", true}});
        }
        heldButtons.erase(*request.button);
        backend->mouseButton(*button, false);
        return okLine(request.id, json{{"held", false}});
    }

    std::string handleKey(const Request& request, bool down) {
        const std::optional<KeyDef> def = findKey(*request.key);
        if (!def) {
            return errorLine(request.id, "INVALID_ARGUMENT", "unknown key name");
        }
        const std::string name(def->name);
        if (!down) {
            // 释放操作永远向设备发一份报告：即使记录里没有这个键，也把当前状态整体重发一遍。
            // 调用方在按键状态不确定时，可以对所有键逐一释放来强制设备回到松开状态。
            if (def->kind == KeyKind::Modifier) {
                heldModifiers.erase(name);
            } else {
                heldKeys.erase(def->value);
            }
            sendKeyboardLocked();
            return okLine(request.id, json{{"held", false}});
        }
        // 已经按住的键不重复发送，也不延长到期时间。
        if (def->kind == KeyKind::Modifier) {
            if (heldModifiers.emplace(name, holdDeadline()).second) {
                sendKeyboardLocked();
            }
        } else if (heldKeys.count(def->value) == 0) {
            if (heldKeys.size() >= kKeyboardRollover) {
                return errorLine(request.id, "ROLLOVER_FULL", "at most 6 keys can be held at once");
            }
            heldKeys.emplace(def->value, holdDeadline());
            sendKeyboardLocked();
        }
        return okLine(request.id, json{{"held", true}});
    }

    std::string handleKeyTap(const Request& request, std::unique_lock<std::mutex>& lock) {
        const std::optional<KeyDef> key = findKey(*request.key);
        if (!key) {
            return errorLine(request.id, "INVALID_ARGUMENT", "unknown key name");
        }
        std::vector<KeyDef> mods;
        for (const std::string& name : request.modifiers) {
            const std::optional<KeyDef> def = findKey(name);
            if (!def || def->kind != KeyKind::Modifier) {
                return errorLine(request.id, "INVALID_ARGUMENT", "modifiers must contain modifier key names only");
            }
            if (std::none_of(mods.begin(), mods.end(), [&](const KeyDef& existing) { return existing.name == def->name; })) {
                mods.push_back(*def);
            }
        }
        const bool usageKey = key->kind == KeyKind::Usage;
        const std::string mainName(key->name);
        const bool mainIsNew = usageKey ? heldKeys.count(key->value) == 0 : heldModifiers.count(mainName) == 0;
        if (usageKey && mainIsNew && heldKeys.size() >= kKeyboardRollover) {
            return errorLine(request.id, "ROLLOVER_FULL", "at most 6 keys can be held at once");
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
                heldKeys.emplace(key->value, holdDeadline());
            } else {
                heldModifiers.emplace(mainName, holdDeadline());
            }
        }
        sendKeyboardLocked();
        lock.unlock();
        std::this_thread::sleep_for(std::chrono::milliseconds(config.pressDelayMs));
        lock.lock();
        if (usageKey) {
            heldKeys.erase(key->value);
        } else {
            heldModifiers.erase(mainName);
        }
        sendKeyboardLocked();
        for (auto it = addedMods.rbegin(); it != addedMods.rend(); ++it) {
            heldModifiers.erase(*it);
            sendKeyboardLocked();
        }
        return okLine(request.id, json{{"completed", true}});
    }

    std::string handleTypeText(const Request& request, std::unique_lock<std::mutex>& lock) {
        const std::string& text = *request.text;
        if (static_cast<std::int32_t>(text.size()) > config.maxTextLength) {
            return errorLine(request.id, "INVALID_ARGUMENT",
                             "text is longer than max_text_length (" + std::to_string(config.maxTextLength) + ")");
        }
        std::vector<CharDef> plan;
        plan.reserve(text.size());
        for (const char c : text) {
            const std::optional<CharDef> def = mapAsciiChar(c);
            if (!def) {
                return errorLine(request.id, "UNSUPPORTED_CHARACTER",
                                 "text contains a character that cannot be typed (printable ASCII, \\n and \\t only)");
            }
            plan.push_back(*def);
        }
        // 整段文本都能映射之后才开始发送，保证被拒绝的文本不会打出前半段。
        std::size_t typed = 0;
        try {
            for (std::size_t i = 0; i < plan.size(); ++i) {
                if (abortCheck && abortCheck()) {
                    return errorLine(request.id, "ABORTED", "the client disconnected while text was being typed",
                                     json{{"typed", typed}, {"released", releaseAllLocked()}});
                }
                const bool shiftAdded = plan[i].shift && heldModifiers.emplace(kLeftShiftName, holdDeadline()).second;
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
            // 中途失败：带上已经打出的字符数，再走统一的驱动故障处理。
            return failDriverLocked(request.id, "DRIVER_ERROR",
                                    std::string("driver operation failed while typing: ") + e.what(),
                                    json{{"typed", typed}});
        }
        return okLine(request.id, json{{"completed", true}, {"typed", typed}});
    }

    // 取值校验与 arm 状态无关：非法参数无论桥接处于什么状态都返回同一种错误，且不发送任何输入。
    // 返回完整错误行，合法时返回空串。
    std::string validateInputArgs(const Request& request) {
        const std::string& op = request.op;
        if (op == "move_relative") {
            if (*request.dx < -kMaxRelativeDelta || *request.dx > kMaxRelativeDelta ||
                *request.dy < -kMaxRelativeDelta || *request.dy > kMaxRelativeDelta) {
                return errorLine(request.id, "INVALID_ARGUMENT", "dx and dy must be integers in [-127, 127]");
            }
        }
        if (op == "click" || op == "button_down" || op == "button_up") {
            if (!parseMouseButton(*request.button)) {
                return errorLine(request.id, "INVALID_ARGUMENT", "button must be one of: left, right, middle");
            }
        }
        if (op == "click" && request.x.has_value() != request.y.has_value()) {
            return errorLine(request.id, "INVALID_ARGUMENT", "x and y must be given together");
        }
        if (op == "key_tap" || op == "key_down" || op == "key_up") {
            if (!findKey(*request.key)) {
                return errorLine(request.id, "INVALID_ARGUMENT", "unknown key name");
            }
        }
        if (op == "key_tap") {
            // 已经被 key_down 按住的键无法再敲一次：敲击结束时的释放会连带放掉调用方的长按。
            const KeyDef key = *findKey(*request.key);
            const bool held = key.kind == KeyKind::Usage ? heldKeys.count(key.value) > 0
                                                         : heldModifiers.count(std::string(key.name)) > 0;
            if (held) {
                return errorLine(request.id, "INVALID_STATE", "the key is already held by key_down and cannot be tapped");
            }
            for (const std::string& name : request.modifiers) {
                const std::optional<KeyDef> def = findKey(name);
                if (!def || def->kind != KeyKind::Modifier) {
                    return errorLine(request.id, "INVALID_ARGUMENT", "modifiers must contain modifier key names only");
                }
            }
        }
        if (op == "type_text") {
            const std::string& text = *request.text;
            if (static_cast<std::int32_t>(text.size()) > config.maxTextLength) {
                return errorLine(request.id, "INVALID_ARGUMENT",
                                 "text is longer than max_text_length (" + std::to_string(config.maxTextLength) + ")");
            }
            for (const char c : text) {
                const std::optional<CharDef> def = mapAsciiChar(c);
                if (!def) {
                    return errorLine(request.id, "UNSUPPORTED_CHARACTER",
                                     "text contains a character that cannot be typed (printable ASCII, \\n and \\t only)");
                }
                // 被长按占用的键打不出对应的字符；与其悄悄跳过，不如整段拒绝。
                if (heldKeys.count(def->usage) > 0) {
                    return errorLine(request.id, "INVALID_STATE",
                                     std::string("text needs a key that is already held: ") + std::string(keyName(def->usage)));
                }
            }
        }
        return {};
    }

    std::string handleInputLocked(const Request& request, std::unique_lock<std::mutex>& lock) {
        const std::string problem = validateInputArgs(request);
        if (!problem.empty()) {
            return problem;
        }
        // 默认 DISARMED：驱动连接成功也不自动启用输入，必须由调用方显式 arm。
        if (!armed) {
            return errorLine(request.id, "NOT_ARMED", "input is rejected until the caller arms the bridge");
        }
        if (!backend->connected()) {
            return failDriverLocked(request.id, "DRIVER_UNAVAILABLE", "HIDDriver devices are not connected", json::object());
        }
        if (abortCheck && abortCheck()) {
            return errorLine(request.id, "ABORTED", "the client disconnected before the action started");
        }
        const std::string& op = request.op;
        if (op == "move_relative") {
            return handleMoveRelative(request);
        }
        if (op == "move_to") {
            return handleMoveTo(request, lock);
        }
        if (op == "click") {
            return handleClick(request, lock);
        }
        if (op == "button_down") {
            return handleButton(request, true);
        }
        if (op == "button_up") {
            return handleButton(request, false);
        }
        if (op == "scroll") {
            return errorLine(request.id, "UNSUPPORTED_OPERATION", "scroll is not supported by the active input backend");
        }
        if (op == "key_tap") {
            return handleKeyTap(request, lock);
        }
        if (op == "key_down") {
            return handleKey(request, true);
        }
        if (op == "key_up") {
            return handleKey(request, false);
        }
        if (op == "type_text") {
            return handleTypeText(request, lock);
        }
        return errorLine(request.id, "UNKNOWN_OP", "op is not in the command whitelist");
    }

    std::string handle(const Request& request) {
        try {
            if (request.op == "ping") {
                return okLine(request.id, json{{"pong", true}});
            }
            if (request.op == "status") {
                std::lock_guard<std::mutex> lock(mutex);
                return okLine(request.id, statusLocked());
            }
            if (request.op == "shutdown") {
                return okLine(request.id, json{{"completed", true}, {"released", shutdown()}});
            }
            std::unique_lock<std::mutex> lock(mutex);
            if (shuttingDown) {
                return errorLine(request.id, "SHUTTING_DOWN", "the bridge is shutting down");
            }
            if (request.op == "arm") {
                return handleArmLocked(request);
            }
            if (request.op == "disarm") {
                // disarm 立即拒绝后续动作，并释放全部按键和按钮。
                armed = false;
                armContext.clear();
                return okLine(request.id, json{{"armed", false}, {"released", releaseAllLocked()}});
            }
            if (request.op == "release_all") {
                return okLine(request.id, json{{"released", releaseAllLocked()}});
            }
            return handleInputLocked(request, lock);
        } catch (const BackendError& e) {
            // 协议错误、驱动错误或桥接失联时进入故障处理：解除 arm，不继续执行动作。
            std::lock_guard<std::mutex> lock(mutex);
            return failDriverLocked(request.id, "DRIVER_ERROR", std::string("driver operation failed: ") + e.what(),
                                    json::object());
        } catch (const std::exception& e) {
            return errorLine(request.id, "INTERNAL_ERROR", e.what());
        }
    }

    // 释放到期的长按。没有到期项时返回 null。
    json expireHoldsLocked() {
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
            return json();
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
        if (failed) {
            // 释放失败说明设备已经不可用：解除 arm 并断开，等下一次 arm 重新连接。
            armed = false;
            armContext.clear();
            releaseConfirmed = false;
            lastDriverError = "releasing an expired hold failed";
            backend->disconnect();
        }
        return json{{"event", "hold_expired"}, {"keys", keys}, {"buttons", buttons}};
    }

    void watchdogLoop() {
        std::unique_lock<std::mutex> lock(mutex);
        while (!stopWatchdog) {
            watchdogCv.wait_for(lock, std::chrono::milliseconds(config.watchdogTickMs));
            if (stopWatchdog) {
                break;
            }
            if (!backend->connected() || (heldKeys.empty() && heldModifiers.empty() && heldButtons.empty())) {
                continue;
            }
            const json event = expireHoldsLocked();
            if (event.is_null()) {
                continue;
            }
            lock.unlock();
            if (eventSink) {
                eventSink(event.dump());
            }
            lock.lock();
        }
    }

    bool shutdown() {
        std::lock_guard<std::mutex> shutdownLock(shutdownMutex);
        {
            std::lock_guard<std::mutex> lock(mutex);
            if (shuttingDown) {
                return releaseConfirmed;
            }
            shuttingDown = true;
            armed = false;
            armContext.clear();
            stopWatchdog = true;
        }
        watchdogCv.notify_all();
        if (watchdog.joinable()) {
            watchdog.join();
        }
        std::lock_guard<std::mutex> lock(mutex);
        // 设备调用卡死时不再触碰设备：句柄随进程关闭，状态按未知上报。
        if (!fatal) {
            releaseAllLocked();
            backend->disconnect();
        }
        return releaseConfirmed;
    }
};

BridgeCore::BridgeCore(std::shared_ptr<InputBackend> backend, BridgeConfig config, EventSink eventSink,
                       AbortCheck abortCheck) {
    const std::string problem = validateConfig(config);
    if (!problem.empty()) {
        throw std::invalid_argument("invalid bridge config: " + problem);
    }
    impl_ = std::make_unique<Impl>(std::move(backend), config, std::move(eventSink), std::move(abortCheck));
}

BridgeCore::~BridgeCore() = default;

std::string BridgeCore::handle(const Request& request) {
    return impl_->handle(request);
}

std::string BridgeCore::readyLine() {
    std::lock_guard<std::mutex> lock(impl_->mutex);
    json line{{"event", "ready"},
              {"protocol", HIDBRIDGE_PROTOCOL_VERSION},
              {"bridge_version", HIDBRIDGE_VERSION},
              {"key_table_version", HIDBRIDGE_KEY_TABLE_VERSION},
              {"driver_connected", impl_->backend->connected()},
              {"move_to_enabled", impl_->config.moveToEnabled},
              {"capabilities", impl_->capabilitiesLocked()},
              {"limits", impl_->limitsLocked()}};
    return line.dump();
}

bool BridgeCore::shutdown() {
    return impl_->shutdown();
}

bool BridgeCore::shuttingDown() {
    std::lock_guard<std::mutex> lock(impl_->mutex);
    return impl_->shuttingDown;
}

bool BridgeCore::fatal() {
    std::lock_guard<std::mutex> lock(impl_->mutex);
    return impl_->fatal;
}

}  // namespace hidbridge
