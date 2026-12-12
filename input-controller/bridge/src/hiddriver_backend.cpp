#include "hiddriver_backend.h"

#include <cstddef>
#include <exception>
#include <string>

namespace hidbridge {
namespace {

#pragma pack(push, 1)
// 与上游驱动头文件 HIDDriver/hid.h 里的 HID_KEYBOARD_OUTPUT_REPORT 布局相同。
// 驱动源码依赖 WDK 头文件，用户态拿不到，这里手工镜像并用 static_assert 固定大小。
struct KeyboardOutputReport {
    std::uint8_t reportId;
    std::uint8_t modifiers;
    std::uint8_t reserved;
    std::uint8_t keys[6];
};
#pragma pack(pop)

static_assert(sizeof(KeyboardOutputReport) == 9, "keyboard output report must stay 9 bytes");

constexpr std::uint8_t kKeyboardOutputReportId = 0x04;
constexpr char kNotConnected[] = "HIDDriver devices are not connected";

// 上游用 std::runtime_error 报告设备失败；这里统一换成 BackendError，并保留原始错误码文本。
template <typename Fn>
void runDeviceCall(Fn&& fn) {
    try {
        fn();
    } catch (const std::exception& e) {
        throw BackendError(e.what());
    }
}

}  // namespace

// 上游 Mouse::moveCursor 在循环里直接调用 sendMouseReport。在这里加锁之后，
// 看门狗线程的释放报告就能和进行中的移动交错执行，而不会并发写同一个句柄。
class HidDriverBackend::BridgeMouse final : public Mouse {
public:
    explicit BridgeMouse(std::recursive_mutex& mutex) : mutex_(mutex) {}

    void sendMouseReport(CHAR xSpeed, CHAR ySpeed) override {
        std::lock_guard<std::recursive_mutex> lock(mutex_);
        runDeviceCall([&] { Mouse::sendMouseReport(xSpeed, ySpeed); });
    }

private:
    std::recursive_mutex& mutex_;
};

// 上游 Keyboard 只公开 type()：单键按下即释放，修饰键恒为 0。描述符本身支持 6 键加修饰键，
// 所以这里经由受保护的 setOutputReport 发送同一布局的完整键盘报告，用来支持组合键、长按和释放。
class HidDriverBackend::BridgeKeyboard final : public Keyboard {
public:
    void send(std::recursive_mutex& mutex, std::uint8_t modifiers, const std::uint8_t keys[6]) {
        KeyboardOutputReport report{};
        report.reportId = kKeyboardOutputReportId;
        report.modifiers = modifiers;
        for (std::size_t i = 0; i < 6; ++i) {
            report.keys[i] = keys[i];
        }
        std::lock_guard<std::recursive_mutex> lock(mutex);
        runDeviceCall([&] { setOutputReport(&report, static_cast<DWORD>(sizeof(report))); });
    }
};

HidDriverBackend::HidDriverBackend() = default;

HidDriverBackend::~HidDriverBackend() {
    disconnect();
}

bool HidDriverBackend::connect(std::string& error) {
    std::lock_guard<std::recursive_mutex> lock(mutex_);
    mouse_.reset();
    keyboard_.reset();

    // 上游对象在 abort() 之后不能复用，所以每次连接都创建新对象。
    auto mouse = std::make_shared<BridgeMouse>(mutex_);
    try {
        mouse->initialize();
    } catch (const std::exception& e) {
        error = "mouse: " + std::string(e.what());
        return false;
    }
    auto keyboard = std::make_shared<BridgeKeyboard>();
    try {
        keyboard->initialize();
    } catch (const std::exception& e) {
        error = "keyboard: " + std::string(e.what());
        mouse->abort();
        return false;
    }
    mouse_ = std::move(mouse);
    keyboard_ = std::move(keyboard);
    return true;
}

void HidDriverBackend::disconnect() {
    std::lock_guard<std::recursive_mutex> lock(mutex_);
    // abort() 只关闭句柄并置位 aborted；对象由 shared_ptr 等最后一个使用者放手后再销毁。
    if (mouse_) {
        mouse_->abort();
    }
    if (keyboard_) {
        keyboard_->abort();
    }
    mouse_.reset();
    keyboard_.reset();
}

bool HidDriverBackend::connected() const {
    std::lock_guard<std::recursive_mutex> lock(mutex_);
    return mouse_ != nullptr && keyboard_ != nullptr;
}

BackendCapabilities HidDriverBackend::capabilities() const {
    return BackendCapabilities{};
}

void HidDriverBackend::mouseButton(MouseButton button, bool down) {
    std::lock_guard<std::recursive_mutex> lock(mutex_);
    if (!mouse_) {
        throw BackendError(kNotConnected);
    }
    Mouse& mouse = *mouse_;
    runDeviceCall([&] {
        switch (button) {
            case MouseButton::Left:
                if (down) {
                    mouse.leftButtonDown();
                } else {
                    mouse.leftButtonUp();
                }
                break;
            case MouseButton::Right:
                if (down) {
                    mouse.rightButtonDown();
                } else {
                    mouse.rightButtonUp();
                }
                break;
            case MouseButton::Middle:
                if (down) {
                    mouse.middleButtonDown();
                } else {
                    mouse.middleButtonUp();
                }
                break;
        }
    });
}

void HidDriverBackend::mouseRelative(int dx, int dy) {
    std::lock_guard<std::recursive_mutex> lock(mutex_);
    if (!mouse_) {
        throw BackendError(kNotConnected);
    }
    mouse_->sendMouseReport(static_cast<CHAR>(dx), static_cast<CHAR>(dy));
}

bool HidDriverBackend::mouseMoveTo(long x, long y) {
    std::shared_ptr<BridgeMouse> mouse;
    {
        std::lock_guard<std::recursive_mutex> lock(mutex_);
        mouse = mouse_;
    }
    if (!mouse) {
        throw BackendError(kNotConnected);
    }
    // 不持锁执行：上游循环可能持续数秒，期间看门狗线程还要能发出释放报告。
    try {
        mouse->moveCursor(static_cast<LONG>(x), static_cast<LONG>(y));
    } catch (const std::exception& e) {
        throw BackendError(e.what());
    }
    // 上游循环在 abort() 时也会正常返回，所以用 aborted 标志而不是返回值判断是否真的到达。
    return !mouse->isAborted();
}

void HidDriverBackend::cancelMouseMove() {
    std::lock_guard<std::recursive_mutex> lock(mutex_);
    if (mouse_) {
        mouse_->abort();
    }
}

void HidDriverBackend::keyboardReport(std::uint8_t modifiers, const std::uint8_t keys[6]) {
    std::lock_guard<std::recursive_mutex> lock(mutex_);
    if (!keyboard_) {
        throw BackendError(kNotConnected);
    }
    keyboard_->send(mutex_, modifiers, keys);
}

void HidDriverBackend::getCursorPos(long& x, long& y) {
    POINT point{};
    if (!GetCursorPos(&point)) {
        throw BackendError("ERROR_CURSOR_PROCESSING");
    }
    x = point.x;
    y = point.y;
}

bool HidDriverBackend::getVirtualDesktopRect(long& left, long& top, long& right, long& bottom) {
    // 本进程按 Per-Monitor V2 声明了 DPI 感知（见 main.cpp），这里拿到的是物理像素。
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

}  // namespace hidbridge
