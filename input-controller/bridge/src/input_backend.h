#pragma once

#include <cstdint>
#include <stdexcept>
#include <string>

namespace hidbridge {

enum class MouseButton : std::uint8_t { Left = 0x01, Right = 0x02, Middle = 0x04 };

// 设备操作失败：句柄失效、报告被驱动拒绝等。
struct BackendError : std::runtime_error {
    using std::runtime_error::runtime_error;
};

struct BackendCapabilities {
    bool relativeMove = true;  // 单份报告的相对位移
    bool absoluteMove = true;  // 基于 GetCursorPos 反馈的闭环移动
    bool scroll = false;       // 上游鼠标报告没有滚轮
    bool keyHold = true;       // 按下与释放分开控制
    bool modifiers = true;     // 修饰键与组合键
};

// 桥接核心依赖的唯一设备接口。真实实现是 HIDDriverLib；单元测试用记录调用的假后端替换。
class InputBackend {
public:
    InputBackend() = default;
    virtual ~InputBackend() = default;
    InputBackend(const InputBackend&) = delete;
    InputBackend& operator=(const InputBackend&) = delete;

    // 打开设备。成功返回 true；失败返回 false，并在 error 里给出诊断信息。可以重复调用。
    virtual bool connect(std::string& error) = 0;
    // 关闭设备。之后除 connect、disconnect、connected、capabilities 之外的调用都抛 BackendError。
    virtual void disconnect() = 0;
    virtual bool connected() const = 0;
    virtual BackendCapabilities capabilities() const = 0;

    virtual void mouseButton(MouseButton button, bool down) = 0;
    // 发送一份相对位移报告，dx、dy 各自限定在 [-127, 127]。
    virtual void mouseRelative(int dx, int dy) = 0;
    // 阻塞直到光标进入目标附近；被 cancelMouseMove() 打断时返回 false，设备失败抛 BackendError。
    virtual bool mouseMoveTo(long x, long y) = 0;
    // 可从任意线程调用，用来打断进行中的 mouseMoveTo。
    virtual void cancelMouseMove() = 0;
    // 发送一份完整的键盘报告：修饰键位图加 6 键数组，0 表示空位。
    virtual void keyboardReport(std::uint8_t modifiers, const std::uint8_t keys[6]) = 0;
    virtual void getCursorPos(long& x, long& y) = 0;
    // 虚拟桌面的像素范围，右下角是开区间。
    virtual bool getVirtualDesktopRect(long& left, long& top, long& right, long& bottom) = 0;
};

}  // namespace hidbridge
