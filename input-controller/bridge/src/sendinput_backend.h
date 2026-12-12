#pragma once

#ifndef WIN32_LEAN_AND_MEAN
#define WIN32_LEAN_AND_MEAN
#endif

#include <windows.h>

#include <cstdint>
#include <functional>
#include <mutex>
#include <optional>
#include <set>
#include <string>
#include <vector>

#include "input_backend.h"

namespace hidbridge {

// 一个键在 SendInput 里的定位方式。
struct KeyLocation {
    std::uint8_t scanCode = 0;     // PS/2 set 1 的 make code；扩展键这里不含 E0 前缀
    bool extended = false;         // 扩展键要带 KEYEVENTF_EXTENDEDKEY
    std::uint16_t virtualKey = 0;  // 非 0 时不按扫描码、按虚拟键码发送
};

// HID usage ID（普通键）或 0xE0 起的修饰键编号（修饰键字节 0x01 对应 0xE0，依次到 0xE7）的定位方式。
// 键表之外的值返回 nullopt。
std::optional<KeyLocation> locateKey(std::uint8_t usage);

// 一次绝对移动：把虚拟桌面内的像素坐标换算成 SendInput 的 0..65535 归一化坐标。
INPUT absoluteMoveInput(long x, long y, long left, long top, long right, long bottom);

// SendInput 后端：不依赖任何驱动，用 Windows 自带的 SendInput 把输入插进系统输入队列。
//
// 输入进入当前的前台窗口。前台窗口的权限高于本进程时 SendInput 会被系统拒绝（UIPI），此时抛 BackendError。
// 注入的输入带标记：低级钩子里是 LLMHF_INJECTED，Raw Input 里的设备句柄为空，程序能把它和物理键鼠区分开。
//
// 这里只释放自己按下过的键和按钮：多发的释放事件会连带放掉使用者手里正按着的键。
// 每次调用 SendInput 要么全部插入、要么全部没有插入，后端记录的状态就是系统的实际状态，
// 不存在设备后端那种“报告可能丢了、需要整体重发一遍”的情况。
class SendInputBackend final : public InputBackend {
public:
    // sender 默认是 ::SendInput；单元测试传入记录调用的替身，不向系统发送任何输入。
    using Sender = std::function<UINT(UINT count, LPINPUT inputs, int size)>;

    explicit SendInputBackend(Sender sender = Sender(&::SendInput));

    // 没有设备要打开，所以构造后就是已连接状态：握手直接报告 driver_connected=true。
    bool connect(std::string& error) override;
    void disconnect() override;
    bool connected() const override;
    BackendCapabilities capabilities() const override;

    void mouseButton(MouseButton button, bool down) override;
    // dx、dy 的单位是像素，和物理鼠标一样受指针速度和加速设置影响。
    void mouseRelative(int dx, int dy) override;
    // 一次绝对移动到位后核对光标位置；光标到不了目标（例如被程序限制在某个范围内）时返回 false。
    bool mouseMoveTo(long x, long y) override;
    // SendInput 的移动是同步的，没有可以打断的循环。
    void cancelMouseMove() override;
    void keyboardReport(std::uint8_t modifiers, const std::uint8_t keys[6]) override;
    void getCursorPos(long& x, long& y) override;
    bool getVirtualDesktopRect(long& left, long& top, long& right, long& bottom) override;

private:
    // 调用 sender_ 并核对插入数量。失败时抛 BackendError，调用方记录的状态保持不变。
    void sendLocked(INPUT* inputs, UINT count);
    void ensureConnectedLocked() const;
    // 尽力释放后端自己还按着的键和按钮；释放被拒绝时保留记录，下次释放会再试。
    void releaseEverythingLocked();
    // 从当前按下的状态变到目标状态要发送的事件。
    std::vector<INPUT> transitionEventsLocked(const std::set<std::uint8_t>& keys,
                                              const std::set<std::uint8_t>& modifiers,
                                              const std::set<MouseButton>& buttons) const;

    const Sender sender_;
    mutable std::mutex mutex_;  // 保护下面的全部状态；调用 SendInput 时也持有它
    bool connected_ = true;
    std::set<std::uint8_t> pressedKeys_;       // usage ID
    std::set<std::uint8_t> pressedModifiers_;  // 0xE0 起的修饰键编号
    std::set<MouseButton> pressedButtons_;
};

}  // namespace hidbridge
