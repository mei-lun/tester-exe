#include "sendinput_backend.h"

#include <cstddef>
#include <string>
#include <utility>

#include "key_table.h"

namespace testbox {
namespace {

constexpr char kNotConnected[] = "the SendInput backend is not connected";

struct ScanCodeDef {
    std::uint8_t code;
    bool extended;
};

// HID usage ID 0x04（A）到 0x65（COMPOSE）对应的 PS/2 set 1 扫描码，也就是 SendInput 认的编码。
// tests/test_sendinput_backend.cpp 用系统自带的 US 布局逐项核对了这张表。三处与直觉不同：
// - 导航键和小键盘回车用键盘布局表里的编码：Delete 是 E0 53，不是键盘控制器发出的 E0 D3；
// - HASHTILDE 和 BACKSLASH 在 101 键键盘上是同一个键，102 键键盘多出的那个是 102ND（0x56）；
// - PAUSE 与 NumLock 的扫描码相同（0x45），只能按虚拟键码发送，见 locateKey。
constexpr ScanCodeDef kScanCodes[] = {
    /* 04 A         */ {0x1e, false}, /* 05 B         */ {0x30, false},
    /* 06 C         */ {0x2e, false}, /* 07 D         */ {0x20, false},
    /* 08 E         */ {0x12, false}, /* 09 F         */ {0x21, false},
    /* 0a G         */ {0x22, false}, /* 0b H         */ {0x23, false},
    /* 0c I         */ {0x17, false}, /* 0d J         */ {0x24, false},
    /* 0e K         */ {0x25, false}, /* 0f L         */ {0x26, false},
    /* 10 M         */ {0x32, false}, /* 11 N         */ {0x31, false},
    /* 12 O         */ {0x18, false}, /* 13 P         */ {0x19, false},
    /* 14 Q         */ {0x10, false}, /* 15 R         */ {0x13, false},
    /* 16 S         */ {0x1f, false}, /* 17 T         */ {0x14, false},
    /* 18 U         */ {0x16, false}, /* 19 V         */ {0x2f, false},
    /* 1a W         */ {0x11, false}, /* 1b X         */ {0x2d, false},
    /* 1c Y         */ {0x15, false}, /* 1d Z         */ {0x2c, false},
    /* 1e 1         */ {0x02, false}, /* 1f 2         */ {0x03, false},
    /* 20 3         */ {0x04, false}, /* 21 4         */ {0x05, false},
    /* 22 5         */ {0x06, false}, /* 23 6         */ {0x07, false},
    /* 24 7         */ {0x08, false}, /* 25 8         */ {0x09, false},
    /* 26 9         */ {0x0a, false}, /* 27 0         */ {0x0b, false},
    /* 28 ENTER     */ {0x1c, false}, /* 29 ESC       */ {0x01, false},
    /* 2a BACKSPACE */ {0x0e, false}, /* 2b TAB       */ {0x0f, false},
    /* 2c SPACE     */ {0x39, false}, /* 2d MINUS     */ {0x0c, false},
    /* 2e EQUAL     */ {0x0d, false}, /* 2f LEFTBRACE */ {0x1a, false},
    /* 30 RIGHTBRACE*/ {0x1b, false}, /* 31 BACKSLASH */ {0x2b, false},
    /* 32 HASHTILDE */ {0x2b, false}, /* 33 SEMICOLON */ {0x27, false},
    /* 34 APOSTROPHE*/ {0x28, false}, /* 35 GRAVE     */ {0x29, false},
    /* 36 COMMA     */ {0x33, false}, /* 37 DOT       */ {0x34, false},
    /* 38 SLASH     */ {0x35, false}, /* 39 CAPSLOCK  */ {0x3a, false},
    /* 3a F1        */ {0x3b, false}, /* 3b F2        */ {0x3c, false},
    /* 3c F3        */ {0x3d, false}, /* 3d F4        */ {0x3e, false},
    /* 3e F5        */ {0x3f, false}, /* 3f F6        */ {0x40, false},
    /* 40 F7        */ {0x41, false}, /* 41 F8        */ {0x42, false},
    /* 42 F9        */ {0x43, false}, /* 43 F10       */ {0x44, false},
    /* 44 F11       */ {0x57, false}, /* 45 F12       */ {0x58, false},
    /* 46 SYSRQ     */ {0x37, true},  /* 47 SCROLLLOCK*/ {0x46, false},
    /* 48 PAUSE     */ {0x45, false}, /* 49 INSERT    */ {0x52, true},
    /* 4a HOME      */ {0x47, true},  /* 4b PAGEUP    */ {0x49, true},
    /* 4c DELETE    */ {0x53, true},  /* 4d END       */ {0x4f, true},
    /* 4e PAGEDOWN  */ {0x51, true},  /* 4f RIGHT     */ {0x4d, true},
    /* 50 LEFT      */ {0x4b, true},  /* 51 DOWN      */ {0x50, true},
    /* 52 UP        */ {0x48, true},  /* 53 NUMLOCK   */ {0x45, false},
    /* 54 KPSLASH   */ {0x35, true},  /* 55 KPASTERISK*/ {0x37, false},
    /* 56 KPMINUS   */ {0x4a, false}, /* 57 KPPLUS    */ {0x4e, false},
    /* 58 KPENTER   */ {0x1c, true},  /* 59 KP1       */ {0x4f, false},
    /* 5a KP2       */ {0x50, false}, /* 5b KP3       */ {0x51, false},
    /* 5c KP4       */ {0x4b, false}, /* 5d KP5       */ {0x4c, false},
    /* 5e KP6       */ {0x4d, false}, /* 5f KP7       */ {0x47, false},
    /* 60 KP8       */ {0x48, false}, /* 61 KP9       */ {0x49, false},
    /* 62 KP0       */ {0x52, false}, /* 63 KPDOT     */ {0x53, false},
    /* 64 102ND     */ {0x56, false}, /* 65 COMPOSE   */ {0x5d, true},
};

static_assert(sizeof(kScanCodes) / sizeof(kScanCodes[0]) == 0x65 - 0x04 + 1,
              "kScanCodes must have one row for every key usage in the key table");

constexpr std::uint8_t kFirstUsage = 0x04;
constexpr std::uint8_t kLastUsage = 0x65;
constexpr std::uint8_t kFirstModifier = 0xe0;  // 左 Ctrl；右 Meta 是 0xe7
constexpr std::uint8_t kPauseUsage = 0x48;

// 修饰键字节 0x01（左 Ctrl）到 0x80（右 Meta）的扫描码。
constexpr ScanCodeDef kModifierScanCodes[] = {
    {0x1d, false}, {0x2a, false}, {0x38, false}, {0x5b, true},
    {0x1d, true},  {0x36, false}, {0x38, true},  {0x5c, true},
};

static_assert(sizeof(kModifierScanCodes) / sizeof(kModifierScanCodes[0]) == 8,
              "kModifierScanCodes must have one row per modifier bit");

INPUT mouseEvent(DWORD flags, long dx = 0, long dy = 0) {
    INPUT event{};
    event.type = INPUT_MOUSE;
    event.mi.dx = dx;
    event.mi.dy = dy;
    event.mi.dwFlags = flags;
    return event;
}

DWORD buttonFlags(MouseButton button, bool down) {
    switch (button) {
        case MouseButton::Left:
            return down ? MOUSEEVENTF_LEFTDOWN : MOUSEEVENTF_LEFTUP;
        case MouseButton::Right:
            return down ? MOUSEEVENTF_RIGHTDOWN : MOUSEEVENTF_RIGHTUP;
        case MouseButton::Middle:
            return down ? MOUSEEVENTF_MIDDLEDOWN : MOUSEEVENTF_MIDDLEUP;
    }
    return 0;
}

INPUT buttonEvent(MouseButton button, bool down) {
    return mouseEvent(buttonFlags(button, down));
}

INPUT keyEvent(std::uint8_t usage, bool up) {
    const std::optional<KeyLocation> location = locateKey(usage);
    if (!location) {
        throw BackendError("no scan code for key usage " + std::to_string(usage));
    }
    INPUT event{};
    event.type = INPUT_KEYBOARD;
    event.ki.wVk = location->virtualKey;
    event.ki.wScan = location->scanCode;
    event.ki.dwFlags = (up ? KEYEVENTF_KEYUP : 0ul) | (location->extended ? KEYEVENTF_EXTENDEDKEY : 0ul) |
                       (location->virtualKey != 0 ? 0ul : KEYEVENTF_SCANCODE);
    return event;
}

}  // namespace

std::optional<KeyLocation> locateKey(std::uint8_t usage) {
    if (usage >= kFirstModifier && usage <= kFirstModifier + 7) {
        const ScanCodeDef& def = kModifierScanCodes[usage - kFirstModifier];
        return KeyLocation{def.code, def.extended, 0};
    }
    if (usage < kFirstUsage || usage > kLastUsage) {
        return std::nullopt;
    }
    const ScanCodeDef& def = kScanCodes[usage - kFirstUsage];
    KeyLocation location{def.code, def.extended, 0};
    if (usage == kPauseUsage) {
        // Pause 的 make code 是 E1 1D 45，扫描码本身分不清它和 NumLock；按虚拟键码发，由系统补全序列。
        location.virtualKey = VK_PAUSE;
    }
    return location;
}

INPUT absoluteMoveInput(long x, long y, long left, long top, long right, long bottom) {
    // 归一化坐标 0 和 65535 分别对应虚拟桌面的第一个和最后一个像素。
    INPUT event{};
    event.type = INPUT_MOUSE;
    event.mi.dx = MulDiv(static_cast<int>(x - left), 65535, static_cast<int>(right - left - 1));
    event.mi.dy = MulDiv(static_cast<int>(y - top), 65535, static_cast<int>(bottom - top - 1));
    event.mi.dwFlags = MOUSEEVENTF_MOVE | MOUSEEVENTF_ABSOLUTE | MOUSEEVENTF_VIRTUALDESK;
    return event;
}

SendInputBackend::SendInputBackend(Sender sender) : sender_(sender ? std::move(sender) : Sender(&::SendInput)) {}

bool SendInputBackend::connect(std::string& error) {
    std::lock_guard<std::mutex> lock(mutex_);
    // 没有设备要打开。disconnect() 里没释放掉的按键仍然记着，下一次中性报告会再试。
    connected_ = true;
    error.clear();
    return true;
}

void SendInputBackend::disconnect() {
    std::lock_guard<std::mutex> lock(mutex_);
    if (!connected_) {
        return;
    }
    try {
        releaseEverythingLocked();
    } catch (const BackendError&) {
        // 释放被系统拒绝：记录留着，重新连接后的第一次释放会再试。
    }
    connected_ = false;
}

bool SendInputBackend::connected() const {
    std::lock_guard<std::mutex> lock(mutex_);
    return connected_;
}

BackendCapabilities SendInputBackend::capabilities() const {
    // 接口里没有滚轮，所以不声明这项能力。
    return BackendCapabilities{};
}

void SendInputBackend::mouseButton(MouseButton button, bool down) {
    std::lock_guard<std::mutex> lock(mutex_);
    ensureConnectedLocked();
    if (down) {
        // 已经按着的按钮不重复发送。
        if (pressedButtons_.count(button) != 0) {
            return;
        }
        INPUT event = buttonEvent(button, true);
        sendLocked(&event, 1);
        pressedButtons_.insert(button);
        return;
    }
    // 这个后端没有按下过的按钮不发释放事件。
    if (pressedButtons_.erase(button) == 0) {
        return;
    }
    INPUT event = buttonEvent(button, false);
    sendLocked(&event, 1);
}

void SendInputBackend::mouseRelative(int dx, int dy) {
    std::lock_guard<std::mutex> lock(mutex_);
    ensureConnectedLocked();
    INPUT event = mouseEvent(MOUSEEVENTF_MOVE, dx, dy);
    sendLocked(&event, 1);
}

bool SendInputBackend::mouseMoveTo(long x, long y) {
    std::lock_guard<std::mutex> lock(mutex_);
    ensureConnectedLocked();
    long left = 0;
    long top = 0;
    long right = 0;
    long bottom = 0;
    if (!getVirtualDesktopRect(left, top, right, bottom)) {
        throw BackendError("the virtual desktop rectangle is unavailable");
    }
    INPUT event = absoluteMoveInput(x, y, left, top, right, bottom);
    sendLocked(&event, 1);
    POINT cursor{};
    if (!GetCursorPos(&cursor)) {
        throw BackendError("ERROR_CURSOR_PROCESSING");
    }
    if (cursor.x != x || cursor.y != y) {
        // 归一化坐标换算回像素时可能差一个像素；对齐到目标像素，随后的点击才落在这里。
        // SetCursorPos 只能落在系统允许的范围内：光标被程序限制住时下面的核对会失败。
        SetCursorPos(static_cast<int>(x), static_cast<int>(y));
        if (!GetCursorPos(&cursor)) {
            throw BackendError("ERROR_CURSOR_PROCESSING");
        }
    }
    return cursor.x == x && cursor.y == y;
}

void SendInputBackend::keyboardReport(std::uint8_t modifiers, const std::uint8_t keys[6]) {
    std::lock_guard<std::mutex> lock(mutex_);
    ensureConnectedLocked();
    std::set<std::uint8_t> wantedKeys;
    for (std::size_t i = 0; i < kKeyboardRollover; ++i) {
        if (keys[i] != 0) {
            wantedKeys.insert(keys[i]);
        }
    }
    std::set<std::uint8_t> wantedModifiers;
    for (int bit = 0; bit < 8; ++bit) {
        if ((modifiers & (1u << bit)) != 0) {
            wantedModifiers.insert(static_cast<std::uint8_t>(kFirstModifier + bit));
        }
    }
    std::vector<INPUT> events = transitionEventsLocked(wantedKeys, wantedModifiers, pressedButtons_);
    if (!events.empty()) {
        sendLocked(events.data(), static_cast<UINT>(events.size()));
    }
    pressedKeys_ = std::move(wantedKeys);
    pressedModifiers_ = std::move(wantedModifiers);
}

void SendInputBackend::getCursorPos(long& x, long& y) {
    POINT point{};
    if (!GetCursorPos(&point)) {
        throw BackendError("ERROR_CURSOR_PROCESSING");
    }
    x = point.x;
    y = point.y;
}

bool SendInputBackend::getVirtualDesktopRect(long& left, long& top, long& right, long& bottom) {
    // 组件创建对象时把宿主进程声明成了 Per-Monitor V2 DPI 感知（见 comlib/dpi.cpp），这里拿到的是物理像素；
    // COM 门面的每个动作都在 Per-Monitor V2 的线程上下文里执行（见 controller_object.cpp），SendInput 用的是同一套坐标。
    left = GetSystemMetrics(SM_XVIRTUALSCREEN);
    top = GetSystemMetrics(SM_YVIRTUALSCREEN);
    const long width = GetSystemMetrics(SM_CXVIRTUALSCREEN);
    const long height = GetSystemMetrics(SM_CYVIRTUALSCREEN);
    if (width <= 0 || height <= 0) {
        return false;
    }
    right = left + width;
    bottom = top + height;
    return true;
}

void SendInputBackend::sendLocked(INPUT* inputs, UINT count) {
    const UINT inserted = sender_(count, inputs, static_cast<int>(sizeof(INPUT)));
    if (inserted != count) {
        // 几乎只有一种原因：前台窗口的权限高于本进程，系统按 UIPI 拒绝了注入。锁屏和 UAC 提示同样如此。
        throw BackendError("SendInput inserted " + std::to_string(inserted) + " of " + std::to_string(count) +
                           " events: the foreground window probably runs at a higher integrity level than this process");
    }
}

void SendInputBackend::ensureConnectedLocked() const {
    if (!connected_) {
        throw BackendError(kNotConnected);
    }
}

void SendInputBackend::releaseEverythingLocked() {
    std::vector<INPUT> events = transitionEventsLocked({}, {}, {});
    if (events.empty()) {
        return;
    }
    sendLocked(events.data(), static_cast<UINT>(events.size()));
    pressedKeys_.clear();
    pressedModifiers_.clear();
    pressedButtons_.clear();
}

std::vector<INPUT> SendInputBackend::transitionEventsLocked(const std::set<std::uint8_t>& keys,
                                                            const std::set<std::uint8_t>& modifiers,
                                                            const std::set<MouseButton>& buttons) const {
    std::vector<INPUT> events;
    // 先释放不再按着的，再按下新出现的。键先于修饰键释放、修饰键先于键按下，
    // 与组合键“先按修饰键、逆序释放”的约定一致。
    for (const std::uint8_t usage : pressedKeys_) {
        if (keys.count(usage) == 0) {
            events.push_back(keyEvent(usage, true));
        }
    }
    for (const std::uint8_t usage : pressedModifiers_) {
        if (modifiers.count(usage) == 0) {
            events.push_back(keyEvent(usage, true));
        }
    }
    for (const MouseButton button : pressedButtons_) {
        if (buttons.count(button) == 0) {
            events.push_back(buttonEvent(button, false));
        }
    }
    for (const std::uint8_t usage : modifiers) {
        if (pressedModifiers_.count(usage) == 0) {
            events.push_back(keyEvent(usage, false));
        }
    }
    for (const std::uint8_t usage : keys) {
        if (pressedKeys_.count(usage) == 0) {
            events.push_back(keyEvent(usage, false));
        }
    }
    for (const MouseButton button : buttons) {
        if (pressedButtons_.count(button) == 0) {
            events.push_back(buttonEvent(button, true));
        }
    }
    return events;
}

}  // namespace testbox
