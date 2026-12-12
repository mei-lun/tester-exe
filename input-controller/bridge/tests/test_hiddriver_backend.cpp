#include "test_util.h"

#include <string>

#include "hiddriver_backend.h"

namespace testsuite {

// 真实的 HIDDriverLib 后端。这组测试不发送任何输入：没有驱动时验证连接失败和未连接时的拒绝；
// 装了驱动时只验证可以连接和断开——无人看管的测试不能去动真实的鼠标键盘。
void testHidDriverBackend() {
    using hidbridge::BackendError;
    using hidbridge::HidDriverBackend;
    using hidbridge::MouseButton;

    HidDriverBackend backend;
    CHECK(backend.connected() == false);
    const hidbridge::BackendCapabilities caps = backend.capabilities();
    CHECK(caps.relativeMove && caps.absoluteMove && caps.keyHold && caps.modifiers);
    CHECK(caps.scroll == false);

    // 只读的桌面信息不依赖驱动。
    long left = 0;
    long top = 0;
    long right = 0;
    long bottom = 0;
    CHECK(backend.getVirtualDesktopRect(left, top, right, bottom));
    CHECK(right > left && bottom > top);
    long cursorX = -1;
    long cursorY = -1;
    bool cursorRead = true;
    try {
        backend.getCursorPos(cursorX, cursorY);
    } catch (const BackendError&) {
        cursorRead = false;
    }
    CHECK(cursorRead);

    std::string error;
    if (backend.connect(error)) {
        CHECK(backend.connected());
        backend.disconnect();
        CHECK(backend.connected() == false);
        backend.disconnect();  // 幂等
        return;
    }

    // 没有驱动：连接失败并给出诊断，且不会留下半打开的状态。
    CHECK(error.compare(0, 6, "mouse:") == 0 || error.compare(0, 9, "keyboard:") == 0);
    CHECK(backend.connected() == false);

    auto rejected = [&](const char* name, auto operation) {
        bool threw = false;
        try {
            operation();
        } catch (const BackendError&) {
            threw = true;
        }
        CHECK(threw);
        (void)name;
    };
    rejected("mouseButton", [&] { backend.mouseButton(MouseButton::Left, true); });
    rejected("mouseRelative", [&] { backend.mouseRelative(1, 0); });
    rejected("mouseMoveTo", [&] { backend.mouseMoveTo(10, 10); });
    rejected("keyboardReport", [&] {
        const std::uint8_t keys[6] = {0x04, 0, 0, 0, 0, 0};
        backend.keyboardReport(0, keys);
    });
    backend.cancelMouseMove();  // 未连接时是空操作
    backend.disconnect();       // 未连接时是空操作

    // 失败之后可以再次尝试连接（驱动可能稍后才出现）。
    error.clear();
    CHECK(backend.connect(error) == false);
    CHECK(backend.connected() == false);
}

}  // namespace testsuite
