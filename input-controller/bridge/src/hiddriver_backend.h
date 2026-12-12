#pragma once

// 上游头文件直接包含 Windows.h；先声明精简模式，避免把整个 Win32 API 拉进每个编译单元。
#ifndef WIN32_LEAN_AND_MEAN
#define WIN32_LEAN_AND_MEAN
#endif

#include <memory>
#include <mutex>

#include "input_backend.h"

#include "keyboard.h"
#include "mouse.h"

namespace hidbridge {

// HIDDriverLib 后端。上游对象不是线程安全的：所有进入上游代码的路径都经过同一把递归锁，
// 因此看门狗线程的释放操作可以和进行中的移动交错执行，而不会并发写同一个设备句柄。
class HidDriverBackend final : public InputBackend {
public:
    HidDriverBackend();
    ~HidDriverBackend() override;

    bool connect(std::string& error) override;
    void disconnect() override;
    bool connected() const override;
    BackendCapabilities capabilities() const override;

    void mouseButton(MouseButton button, bool down) override;
    void mouseRelative(int dx, int dy) override;
    bool mouseMoveTo(long x, long y) override;
    void cancelMouseMove() override;
    void keyboardReport(std::uint8_t modifiers, const std::uint8_t keys[6]) override;
    void getCursorPos(long& x, long& y) override;
    bool getVirtualDesktopRect(long& left, long& top, long& right, long& bottom) override;

private:
    class BridgeMouse;
    class BridgeKeyboard;

    mutable std::recursive_mutex mutex_;
    // 用 shared_ptr 是因为 mouseMoveTo 不持锁执行：期间其他线程可能调用 disconnect()，
    // 对象必须活到移动线程自己放手为止。
    std::shared_ptr<BridgeMouse> mouse_;
    std::shared_ptr<BridgeKeyboard> keyboard_;
};

}  // namespace hidbridge
