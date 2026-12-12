#include "test_util.h"

#include <cstddef>
#include <cstdint>
#include <cstdio>
#include <optional>
#include <string>
#include <utility>
#include <vector>

#include <windows.h>

#include "key_table.h"
#include "sendinput_backend.h"

namespace testsuite {
namespace {

using hidbridge::BackendError;
using hidbridge::MouseButton;
using hidbridge::SendInputBackend;

// 记录调用方交给 SendInput 的事件，不向系统发送任何输入；rejectNext 置位时下一次调用模拟被系统拒绝。
struct Recorder {
    std::vector<INPUT> events;
    bool rejectNext = false;

    UINT operator()(UINT count, LPINPUT inputs, int size) {
        if (size != static_cast<int>(sizeof(INPUT))) {
            return 0;  // 与真实的 SendInput 一致：结构大小不对时一个事件都不插入
        }
        if (rejectNext) {
            rejectNext = false;
            return 0;
        }
        events.insert(events.end(), inputs, inputs + count);
        return count;
    }
};

std::vector<INPUT> take(Recorder& recorder) {
    std::vector<INPUT> events;
    events.swap(recorder.events);
    return events;
}

// 一次按扫描码发送的按键事件。
bool isKey(const INPUT& event, WORD scanCode, bool up, bool extended) {
    return event.type == INPUT_KEYBOARD && event.ki.wVk == 0 && event.ki.wScan == scanCode &&
           ((event.ki.dwFlags & KEYEVENTF_KEYUP) != 0) == up &&
           ((event.ki.dwFlags & KEYEVENTF_EXTENDEDKEY) != 0) == extended &&
           (event.ki.dwFlags & KEYEVENTF_SCANCODE) != 0;
}

bool isButton(const INPUT& event, DWORD flag) {
    return event.type == INPUT_MOUSE && event.mi.dwFlags == flag && event.mi.dx == 0 && event.mi.dy == 0;
}

// 键名对应的 Windows 虚拟键码（US 布局）；没有对应关系的返回 nullopt。
std::optional<UINT> expectedVirtualKey(const std::string& name) {
    if (name.size() == 1) {
        const char c = name[0];
        if ((c >= 'A' && c <= 'Z') || (c >= '0' && c <= '9')) {
            return static_cast<UINT>(c);
        }
    }
    if (name.size() <= 3 && name[0] == 'F') {
        int number = 0;
        bool digits = name.size() > 1;
        for (std::size_t i = 1; i < name.size(); ++i) {
            if (name[i] < '0' || name[i] > '9') {
                digits = false;
            } else {
                number = number * 10 + (name[i] - '0');
            }
        }
        if (digits && number >= 1 && number <= 12) {
            return VK_F1 + static_cast<UINT>(number) - 1;
        }
    }
    // 小键盘的键在 NumLock 关闭时就是方向键：Windows 把它们的扫描码一律换算成对应的导航键。
    if (name.size() == 3 && name[0] == 'K' && name[1] == 'P' && name[2] >= '0' && name[2] <= '9') {
        static const UINT navigation[10] = {VK_INSERT, VK_END, VK_DOWN, VK_NEXT, VK_LEFT,
                                            VK_CLEAR,  VK_RIGHT, VK_HOME, VK_UP, VK_PRIOR};
        return navigation[name[2] - '0'];
    }
    static const std::pair<const char*, UINT> table[] = {
        {"ENTER", VK_RETURN},          {"ESC", VK_ESCAPE},          {"BACKSPACE", VK_BACK},
        {"TAB", VK_TAB},               {"SPACE", VK_SPACE},         {"MINUS", VK_OEM_MINUS},
        {"EQUAL", VK_OEM_PLUS},        {"LEFTBRACE", VK_OEM_4},     {"RIGHTBRACE", VK_OEM_6},
        {"BACKSLASH", VK_OEM_5},       {"HASHTILDE", VK_OEM_5},     {"SEMICOLON", VK_OEM_1},
        {"APOSTROPHE", VK_OEM_7},      {"GRAVE", VK_OEM_3},         {"COMMA", VK_OEM_COMMA},
        {"DOT", VK_OEM_PERIOD},        {"SLASH", VK_OEM_2},         {"CAPSLOCK", VK_CAPITAL},
        {"SYSRQ", VK_SNAPSHOT},        {"SCROLLLOCK", VK_SCROLL},   {"INSERT", VK_INSERT},
        {"HOME", VK_HOME},             {"PAGEUP", VK_PRIOR},        {"DELETE", VK_DELETE},
        {"END", VK_END},               {"PAGEDOWN", VK_NEXT},       {"RIGHT", VK_RIGHT},
        {"LEFT", VK_LEFT},             {"DOWN", VK_DOWN},           {"UP", VK_UP},
        {"NUMLOCK", VK_NUMLOCK},       {"KPSLASH", VK_DIVIDE},      {"KPASTERISK", VK_MULTIPLY},
        {"KPMINUS", VK_SUBTRACT},      {"KPPLUS", VK_ADD},          {"KPENTER", VK_RETURN},
        {"KPDOT", VK_DELETE},          {"102ND", VK_OEM_102},       {"COMPOSE", VK_APPS},        {"LEFTCTRL", VK_LCONTROL},
        {"LEFTSHIFT", VK_LSHIFT},      {"LEFTALT", VK_LMENU},       {"LEFTMETA", VK_LWIN},
        {"RIGHTCTRL", VK_RCONTROL},    {"RIGHTSHIFT", VK_RSHIFT},   {"RIGHTALT", VK_RMENU},
        {"RIGHTMETA", VK_RWIN},
    };
    for (const auto& entry : table) {
        if (name == entry.first) {
            return entry.second;
        }
    }
    return std::nullopt;
}

// 用系统自带的 US 布局核对扫描码表：把表里的扫描码交给 Windows 换算成虚拟键码，应当等于键名对应的键。
// 布局按标识符加载、不激活，不影响当前使用的键盘布局。
void checkScanCodesAgainstTheUsLayout() {
    const HKL layout = LoadKeyboardLayoutW(L"00000409", 0);
    CHECK(layout != nullptr);
    if (layout == nullptr) {
        return;
    }
    std::string problems;
    auto check = [&](const std::string& name, std::uint8_t usage) {
        const std::optional<hidbridge::KeyLocation> location = hidbridge::locateKey(usage);
        CHECK(location.has_value());
        if (!location) {
            problems += " " + name + ": no scan code";
            return;
        }
        if (name == "PAUSE") {
            // Pause 与 NumLock 的扫描码相同，按虚拟键码发送；换算虚拟键码对它没有意义。
            CHECK(location->scanCode == 0x45 && location->virtualKey == VK_PAUSE);
            return;
        }
        const UINT expected = expectedVirtualKey(name).value_or(0);
        CHECK(expectedVirtualKey(name).has_value());
        // 扩展键的扫描码带 E0 前缀（放在高字节）。用带 EX 的换算，左右 Ctrl、Shift、Alt 才分得开。
        const UINT code = location->extended ? (0xe0u << 8) | location->scanCode : location->scanCode;
        const UINT actual = MapVirtualKeyExW(code, MAPVK_VSC_TO_VK_EX, layout);
        if (actual != expected) {
            problems += " " + name + ": scan code gives virtual key " + std::to_string(actual) + ", expected " +
                        std::to_string(expected);
        }
    };
    for (int usage = 0x00; usage <= 0xff; ++usage) {
        const std::string name(hidbridge::keyName(static_cast<std::uint8_t>(usage)));
        if (!name.empty()) {
            check(name, static_cast<std::uint8_t>(usage));
        }
    }
    const char* modifiers[] = {"LEFTCTRL", "LEFTSHIFT", "LEFTALT", "LEFTMETA", "RIGHTCTRL", "RIGHTSHIFT", "RIGHTALT", "RIGHTMETA"};
    for (int bit = 0; bit < 8; ++bit) {
        check(modifiers[bit], static_cast<std::uint8_t>(0xe0 + bit));
    }
    UnloadKeyboardLayout(layout);
    CHECK(problems.empty());
    if (!problems.empty()) {
        std::fprintf(stderr, "scan code table does not match the US keyboard layout:%s\n", problems.c_str());
    }
}

void checkKeysThatAreOnlyDistinguishedByFlags(Recorder& recorder, SendInputBackend& backend) {
    // 键盘报告是完整状态：每份报告都带上到目前为止按下的所有键。
    std::vector<std::uint8_t> held;
    auto keyDown = [&](std::uint8_t usage) {
        held.push_back(usage);
        std::uint8_t keys[6] = {};
        for (std::size_t i = 0; i < held.size() && i < 6; ++i) {
            keys[i] = held[i];
        }
        backend.keyboardReport(0, keys);
    };
    auto releaseAll = [&] {
        held.clear();
        const std::uint8_t keys[6] = {};
        backend.keyboardReport(0, keys);
    };

    // 扫描码相同、靠扩展位区分的键。
    keyDown(0x28);  // ENTER
    keyDown(0x58);  // KPENTER
    releaseAll();
    std::vector<INPUT> events = take(recorder);
    CHECK(events.size() == 4);
    if (events.size() == 4) {
        CHECK(isKey(events[0], 0x1c, false, false));
        CHECK(isKey(events[1], 0x1c, false, true));
        CHECK(isKey(events[2], 0x1c, true, false));
        CHECK(isKey(events[3], 0x1c, true, true));
    }

    // Pause 与 NumLock 的扫描码相同：Pause 按虚拟键码发，NumLock 仍按扫描码发。
    keyDown(0x53);  // NUMLOCK
    keyDown(0x48);  // PAUSE
    releaseAll();
    events = take(recorder);
    CHECK(events.size() == 4);
    if (events.size() == 4) {
        CHECK(isKey(events[0], 0x45, false, false));
        CHECK(events[1].type == INPUT_KEYBOARD && events[1].ki.wVk == VK_PAUSE && events[1].ki.wScan == 0x45 &&
              events[1].ki.dwFlags == 0);
        CHECK(events[2].type == INPUT_KEYBOARD && events[2].ki.wVk == VK_PAUSE && events[2].ki.wScan == 0x45 &&
              events[2].ki.dwFlags == KEYEVENTF_KEYUP);
        CHECK(isKey(events[3], 0x45, true, false));
    }
}

}  // namespace

// SendInput 后端。sender 换成了记录调用的替身，所以整组测试不向系统发送任何输入；
// 真正移动光标的 mouseMoveTo 不在这里调用，它由 tools/acceptance_driver.py 在有人盯着桌面时验证。
void testSendInputBackend() {
    Recorder recorder;
    SendInputBackend backend([&recorder](UINT count, LPINPUT inputs, int size) { return recorder(count, inputs, size); });

    // 没有设备要打开：构造后就是已连接，connect 和 disconnect 不碰任何键。
    CHECK(backend.connected());
    std::string error;
    CHECK(backend.connect(error) && error.empty());
    CHECK(backend.connected());
    backend.disconnect();
    CHECK(backend.connected() == false);
    backend.disconnect();  // 幂等
    CHECK(backend.connect(error));
    CHECK(backend.connected());
    CHECK(take(recorder).empty());

    const hidbridge::BackendCapabilities caps = backend.capabilities();
    CHECK(caps.relativeMove && caps.absoluteMove && caps.keyHold && caps.modifiers);
    CHECK(caps.scroll == false);

    // 只读的桌面信息。
    long left = 0;
    long top = 0;
    long right = 0;
    long bottom = 0;
    CHECK(backend.getVirtualDesktopRect(left, top, right, bottom));
    CHECK(right > left && bottom > top);
    long cursorX = -1;
    long cursorY = -1;
    backend.getCursorPos(cursorX, cursorY);
    CHECK(cursorX >= left && cursorX < right && cursorY >= top && cursorY < bottom);
    backend.cancelMouseMove();  // 空操作

    // 中性报告不发任何事件：没有按下过的键和按钮不需要释放。
    const std::uint8_t empty[6] = {};
    backend.keyboardReport(0, empty);
    backend.mouseButton(MouseButton::Left, false);
    backend.mouseButton(MouseButton::Right, false);
    backend.mouseButton(MouseButton::Middle, false);
    CHECK(take(recorder).empty());

    // 单键：一次按下、一次释放，都是不带扩展位的扫描码。
    const std::uint8_t a[6] = {0x04, 0, 0, 0, 0, 0};
    backend.keyboardReport(0, a);
    std::vector<INPUT> events = take(recorder);
    CHECK(events.size() == 1);
    if (events.size() == 1) {
        CHECK(isKey(events[0], 0x1e, false, false));
    }
    backend.keyboardReport(0, empty);
    events = take(recorder);
    CHECK(events.size() == 1);
    if (events.size() == 1) {
        CHECK(isKey(events[0], 0x1e, true, false));
    }

    // 组合键 Ctrl+S：修饰键先按、后放；两次报告之间的状态不变时不重发。
    const std::uint8_t s[6] = {0x16, 0, 0, 0, 0, 0};
    backend.keyboardReport(0x01, s);  // 从空直接变到 Ctrl+S：先修饰键，再主键
    events = take(recorder);
    CHECK(events.size() == 2);
    if (events.size() == 2) {
        CHECK(isKey(events[0], 0x1d, false, false));  // 左 Ctrl
        CHECK(isKey(events[1], 0x1f, false, false));  // S
    }
    backend.keyboardReport(0x01, s);  // 同一份报告：没有变化
    CHECK(take(recorder).empty());
    backend.keyboardReport(0x01, empty);  // 松开 S，Ctrl 仍按着
    events = take(recorder);
    CHECK(events.size() == 1);
    if (events.size() == 1) {
        CHECK(isKey(events[0], 0x1f, true, false));
    }
    backend.keyboardReport(0, empty);
    events = take(recorder);
    CHECK(events.size() == 1);
    if (events.size() == 1) {
        CHECK(isKey(events[0], 0x1d, true, false));
    }

    // 左右修饰键靠扩展位区分。
    backend.keyboardReport(0x11, empty);  // 左 Ctrl + 右 Ctrl
    events = take(recorder);
    CHECK(events.size() == 2);
    if (events.size() == 2) {
        CHECK(isKey(events[0], 0x1d, false, false));
        CHECK(isKey(events[1], 0x1d, false, true));
    }
    backend.keyboardReport(0, empty);
    events = take(recorder);
    CHECK(events.size() == 2);
    if (events.size() == 2) {
        CHECK(isKey(events[0], 0x1d, true, false));
        CHECK(isKey(events[1], 0x1d, true, true));
    }

    // 换键：先释放不再按着的，再按下新出现的。
    const std::uint8_t b[6] = {0x05, 0, 0, 0, 0, 0};
    backend.keyboardReport(0, a);
    take(recorder);
    backend.keyboardReport(0, b);
    events = take(recorder);
    CHECK(events.size() == 2);
    if (events.size() == 2) {
        CHECK(isKey(events[0], 0x1e, true, false));  // A 释放
        CHECK(isKey(events[1], 0x30, false, false));  // B 按下
    }
    backend.keyboardReport(0, empty);
    take(recorder);

    checkKeysThatAreOnlyDistinguishedByFlags(recorder, backend);

    // 鼠标键：只释放自己按下过的；已经按着的不重复发送。
    backend.mouseButton(MouseButton::Left, true);
    events = take(recorder);
    CHECK(events.size() == 1 && isButton(events[0], MOUSEEVENTF_LEFTDOWN));
    backend.mouseButton(MouseButton::Left, true);
    CHECK(take(recorder).empty());
    backend.mouseButton(MouseButton::Left, false);
    events = take(recorder);
    CHECK(events.size() == 1 && isButton(events[0], MOUSEEVENTF_LEFTUP));
    backend.mouseButton(MouseButton::Left, false);
    backend.mouseButton(MouseButton::Right, false);
    backend.mouseButton(MouseButton::Middle, false);
    CHECK(take(recorder).empty());
    backend.mouseButton(MouseButton::Middle, true);
    events = take(recorder);
    CHECK(events.size() == 1 && isButton(events[0], MOUSEEVENTF_MIDDLEDOWN));

    // 键盘报告不影响鼠标键：鼠标键只由 mouseButton 释放。
    backend.keyboardReport(0, empty);
    CHECK(take(recorder).empty());
    backend.mouseButton(MouseButton::Middle, false);
    events = take(recorder);
    CHECK(events.size() == 1 && isButton(events[0], MOUSEEVENTF_MIDDLEUP));

    // 相对移动：位移原样交给系统，单位是像素。
    backend.mouseRelative(3, -5);
    events = take(recorder);
    CHECK(events.size() == 1);
    if (events.size() == 1) {
        CHECK(events[0].type == INPUT_MOUSE && events[0].mi.dx == 3 && events[0].mi.dy == -5);
        CHECK(events[0].mi.dwFlags == MOUSEEVENTF_MOVE);
    }

    // SendInput 被系统拒绝：抛 BackendError，并且不把它记成已按下。
    recorder.rejectNext = true;
    bool threw = false;
    try {
        backend.mouseButton(MouseButton::Right, true);
    } catch (const BackendError& e) {
        threw = std::string(e.what()).find("SendInput inserted") != std::string::npos;
    }
    CHECK(threw);
    CHECK(take(recorder).empty());
    backend.mouseButton(MouseButton::Right, false);  // 没有按下过，所以不发释放事件
    CHECK(take(recorder).empty());

    // 断开后除连接管理外的调用都被拒绝。
    backend.disconnect();
    auto rejected = [&](auto operation) {
        bool failed = false;
        try {
            operation();
        } catch (const BackendError&) {
            failed = true;
        }
        CHECK(failed);
    };
    rejected([&] { backend.mouseButton(MouseButton::Left, true); });
    rejected([&] { backend.mouseRelative(1, 0); });
    rejected([&] { backend.mouseMoveTo(10, 10); });
    rejected([&] { backend.keyboardReport(0, a); });
    CHECK(take(recorder).empty());

    // 断开时释放自己还按着的键；释放被拒绝时保留记录，重新连接后的中性报告会再试。
    CHECK(backend.connect(error));
    const std::uint8_t f9[6] = {0x42, 0, 0, 0, 0, 0};
    backend.keyboardReport(0, f9);
    take(recorder);
    recorder.rejectNext = true;
    backend.disconnect();
    CHECK(take(recorder).empty());
    CHECK(backend.connect(error));
    backend.keyboardReport(0, empty);
    events = take(recorder);
    CHECK(events.size() == 1);
    if (events.size() == 1) {
        CHECK(isKey(events[0], 0x43, true, false));  // F9 释放
    }
    backend.disconnect();
    CHECK(take(recorder).empty());

    // 绝对移动的坐标换算：虚拟桌面的第一个和最后一个像素对应 0 和 65535。
    const INPUT corner = hidbridge::absoluteMoveInput(0, 0, 0, 0, 1920, 1080);
    CHECK(corner.type == INPUT_MOUSE && corner.mi.dx == 0 && corner.mi.dy == 0);
    CHECK(corner.mi.dwFlags == (MOUSEEVENTF_MOVE | MOUSEEVENTF_ABSOLUTE | MOUSEEVENTF_VIRTUALDESK));
    // 变量名避开 windows.h 里的宏：far、near、rightEdge 之类都会被展开。
    const INPUT lastPixel = hidbridge::absoluteMoveInput(1919, 1079, 0, 0, 1920, 1080);
    CHECK(lastPixel.mi.dx == 65535 && lastPixel.mi.dy == 65535);
    const INPUT middle = hidbridge::absoluteMoveInput(960, 540, 0, 0, 1920, 1080);
    CHECK(middle.mi.dx > 32000 && middle.mi.dx < 33500 && middle.mi.dy > 32000 && middle.mi.dy < 33500);
    // 第二台显示器在主屏左边时，虚拟桌面的原点是负坐标。
    const INPUT negative = hidbridge::absoluteMoveInput(-1920, 0, -1920, 0, 1920, 1080);
    CHECK(negative.mi.dx == 0 && negative.mi.dy == 0);
    // 最后一个像素对应 65535，与虚拟桌面的原点是不是负数无关。
    const INPUT lastOnWideDesktop = hidbridge::absoluteMoveInput(1919, 1079, -1920, 0, 1920, 1080);
    CHECK(lastOnWideDesktop.mi.dx == 65535 && lastOnWideDesktop.mi.dy == 65535);

    checkScanCodesAgainstTheUsLayout();
}

}  // namespace testsuite
