#pragma once

#include <atomic>
#include <chrono>
#include <condition_variable>
#include <cstdint>
#include <functional>
#include <mutex>
#include <string>
#include <thread>
#include <vector>

#include "input_backend.h"

// 记录调用的假后端：让桥接核心可以在没有驱动的机器上被完整测试。
namespace fake {

struct Call {
    std::string kind;  // connect / disconnect / button / relative / key / move
    int a = 0;         // button: 按键位；relative: dx；key: 修饰键位图
    int b = 0;         // button: 1 按下 0 释放；relative: dy
    std::vector<std::uint8_t> keys;  // key 报告的 6 键数组
    long x = 0;
    long y = 0;
};

enum class MoveBehaviour { Reach, NeverReach, Hang };

class FakeBackend final : public hidbridge::InputBackend {
public:
    bool available = true;
    MoveBehaviour moveBehaviour = MoveBehaviour::Reach;
    long cursorX = 0;
    long cursorY = 0;
    long left = 0;
    long top = 0;
    long right = 1920;
    long bottom = 1080;
    // 从第 failOnCall 次输入调用（1 起算）开始，连续 failCount 次抛 BackendError。0 表示不失败。
    int failOnCall = 0;
    int failCount = 1;
    // 每次输入调用之后的回调，参数是累计输入调用次数；测试用它在中途改变外部条件。
    std::function<void(int)> onInputCall;

    bool connect(std::string& error) override {
        std::lock_guard<std::mutex> lock(mutex_);
        log.push_back(Call{"connect"});
        if (!available) {
            isConnected = false;
            error = "fake: device missing";
            return false;
        }
        isConnected = true;
        cancelRequested = false;
        return true;
    }

    void disconnect() override {
        std::lock_guard<std::mutex> lock(mutex_);
        log.push_back(Call{"disconnect"});
        isConnected = false;
    }

    bool connected() const override {
        std::lock_guard<std::mutex> lock(mutex_);
        return isConnected;
    }

    hidbridge::BackendCapabilities capabilities() const override { return hidbridge::BackendCapabilities{}; }

    void mouseButton(hidbridge::MouseButton button, bool down) override {
        note(Call{"button", static_cast<int>(button), down ? 1 : 0});
    }

    void mouseRelative(int dx, int dy) override { note(Call{"relative", dx, dy}); }

    bool mouseMoveTo(long x, long y) override {
        note(Call{"move", 0, 0, {}, x, y});
        switch (moveBehaviour) {
            case MoveBehaviour::Reach:
                setCursor(x, y);
                return true;
            case MoveBehaviour::NeverReach:
                while (!cancelRequested) {
                    std::this_thread::sleep_for(std::chrono::milliseconds(1));
                }
                return false;
            case MoveBehaviour::Hang: {
                std::unique_lock<std::mutex> lock(hangMutex);
                hangCv.wait(lock, [this] { return hangFinished; });
                return false;
            }
        }
        return false;
    }

    // 取消只对 NeverReach 生效；Hang 模拟的是“取消之后设备调用依然不返回”。
    void cancelMouseMove() override { cancelRequested = true; }

    // 测试结束前放开模拟卡死的移动，让线程退出。
    void releaseHang() { finishHang(); }

    void keyboardReport(std::uint8_t modifiers, const std::uint8_t keys[6]) override {
        Call call{"key", modifiers, 0, std::vector<std::uint8_t>(keys, keys + 6)};
        note(call);
    }

    void getCursorPos(long& x, long& y) override {
        std::lock_guard<std::mutex> lock(mutex_);
        x = cursorX;
        y = cursorY;
    }

    bool getVirtualDesktopRect(long& l, long& t, long& r, long& b) override {
        l = left;
        t = top;
        r = right;
        b = bottom;
        return right > left && bottom > top;
    }

    std::vector<Call> calls() const {
        std::lock_guard<std::mutex> lock(mutex_);
        return log;
    }

    // 清空记录，并把输入调用计数归零，让 failOnCall 可以按相对次数设置。
    void clearCalls() {
        std::lock_guard<std::mutex> lock(mutex_);
        log.clear();
        inputCount = 0;
    }

    int inputCallCount() const {
        std::lock_guard<std::mutex> lock(mutex_);
        return inputCount;
    }

    // 模拟驱动在运行中消失：之后 connected() 为 false，输入调用抛 BackendError。
    void dropDevice() {
        std::lock_guard<std::mutex> lock(mutex_);
        isConnected = false;
    }

    void setCursor(long x, long y) {
        std::lock_guard<std::mutex> lock(mutex_);
        cursorX = x;
        cursorY = y;
    }

private:
    void note(const Call& call) {
        std::lock_guard<std::mutex> lock(mutex_);
        log.push_back(call);
        ++inputCount;
        if (onInputCall) {
            onInputCall(inputCount);
        }
        if (failOnCall > 0 && inputCount >= failOnCall && inputCount < failOnCall + failCount) {
            throw hidbridge::BackendError("fake: report rejected");
        }
    }

    void finishHang() {
        std::lock_guard<std::mutex> lock(hangMutex);
        hangFinished = true;
        hangCv.notify_all();
    }

    mutable std::mutex mutex_;
    bool isConnected = false;
    std::vector<Call> log;
    int inputCount = 0;
    std::atomic<bool> cancelRequested{false};
    std::mutex hangMutex;
    std::condition_variable hangCv;
    bool hangFinished = false;
};

}  // namespace fake
