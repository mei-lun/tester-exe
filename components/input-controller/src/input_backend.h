#pragma once

#include <cstdint>
#include <stdexcept>
#include <string>

namespace testbox {

enum class MouseButton : std::uint8_t { Left = 0x01, Right = 0x02, Middle = 0x04 };

// 输入后端的操作失败：系统拒绝了这次输入、读不到光标位置等。
struct BackendError : std::runtime_error {
    using std::runtime_error::runtime_error;
};

struct BackendCapabilities {
    bool relativeMove = true;  // 相对移动
    bool absoluteMove = true;  // 绝对移动后核对光标位置
    bool scroll = false;       // 没有滚轮
    bool keyHold = true;       // 按下与释放分开控制
    bool modifiers = true;     // 修饰键与组合键
};

// 输入核心依赖的唯一后端接口。真实实现是 SendInputBackend；单元测试用记录调用的假后端替换。
// 要换一种产生输入的方式时只需要实现这个接口，核心的状态机和安全约束不变。
class InputBackend {
public:
    InputBackend() = default;
    virtual ~InputBackend() = default;
    InputBackend(const InputBackend&) = delete;
    InputBackend& operator=(const InputBackend&) = delete;

    // 打开后端。成功返回 true；失败返回 false，并在 error 里给出诊断信息。可以重复调用。
    virtual bool connect(std::string& error) = 0;
    // 关闭后端，并释放它自己按下过的键和按钮。之后除 connect、disconnect、connected、capabilities 之外的调用都抛 BackendError。
    virtual void disconnect() = 0;
    virtual bool connected() const = 0;
    virtual BackendCapabilities capabilities() const = 0;

    virtual void mouseButton(MouseButton button, bool down) = 0;
    // 移动一次相对位移，dx、dy 各自限定在 [-127, 127]。
    virtual void mouseRelative(int dx, int dy) = 0;
    // 把光标移到目标位置；到不了目标时返回 false，操作失败抛 BackendError。
    virtual bool mouseMoveTo(long x, long y) = 0;
    // 发送一份完整的键盘状态：修饰键位图加 6 键数组，0 表示空位。
    virtual void keyboardReport(std::uint8_t modifiers, const std::uint8_t keys[6]) = 0;
    virtual void getCursorPos(long& x, long& y) = 0;
    // 虚拟桌面的像素范围，右下角是开区间。
    virtual bool getVirtualDesktopRect(long& left, long& top, long& right, long& bottom) = 0;
};

}  // namespace testbox
