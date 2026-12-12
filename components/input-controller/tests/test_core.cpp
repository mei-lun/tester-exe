#include "../comlib/test_util.h"

#include <chrono>
#include <cstdint>
#include <initializer_list>
#include <memory>
#include <mutex>
#include <stdexcept>
#include <string>
#include <thread>
#include <utility>
#include <vector>

#include "fake_backend.h"
#include "input_core.h"

namespace {

using fake::Call;
using fake::FakeBackend;
using fake::MoveBehaviour;
using testbox::InputCode;
using testbox::InputConfig;
using testbox::InputCore;
using testbox::InputResult;

// 测试用配置：去掉敲击延迟，把看门狗调快。
InputConfig fastConfig() {
    InputConfig config;
    config.pressDelayMs = 0;
    config.typeCharDelayMs = 0;
    config.watchdogTickMs = 1;
    return config;
}

// 把 usage 列表补齐成 6 键数组，方便和假后端记录的报告比较。
std::vector<std::uint8_t> usages(std::initializer_list<std::uint8_t> values) {
    std::vector<std::uint8_t> keys(6, 0);
    std::size_t index = 0;
    for (const std::uint8_t value : values) {
        keys.at(index++) = value;
    }
    return keys;
}

std::vector<Call> ofKind(const std::vector<Call>& calls, const char* kind) {
    std::vector<Call> result;
    for (const Call& item : calls) {
        if (item.kind == kind) {
            result.push_back(item);
        }
    }
    return result;
}

bool hasCall(const std::vector<Call>& calls, const char* kind, int b) {
    for (const Call& item : calls) {
        if (item.kind == kind && item.b == b) {
            return true;
        }
    }
    return false;
}

// 字符串数组与期望内容完全相同（顺序也相同）。
bool is(const std::vector<std::string>& values, std::initializer_list<std::string> expected) {
    return values == std::vector<std::string>(expected);
}

struct Harness {
    std::shared_ptr<FakeBackend> backend = std::make_shared<FakeBackend>();
    // 声明在 backend 之后：先销毁，销毁时的 shutdown 还用得到后端。
    std::unique_ptr<InputCore> core;

    explicit Harness(InputConfig config = fastConfig()) : core(std::make_unique<InputCore>(backend, config)) {}

    // 等到谓词成立或超时；返回最后是否成立。
    bool waitFor(const std::function<bool()>& predicate, int timeoutMs) const {
        for (int i = 0; i < timeoutMs; ++i) {
            if (predicate()) {
                return true;
            }
            std::this_thread::sleep_for(std::chrono::milliseconds(1));
        }
        return predicate();
    }
};

}  // namespace

namespace testsuite {

// 输入核心：动作分发、arm 状态、长按记录、看门狗和故障处理。假后端不向系统发送任何输入。
void testCore() {
    // ---- 初始状态：DISARMED、未连接、绝对移动关闭 ----
    {
        Harness h;
        const testbox::InputStatus status = h.core->status();
        CHECK(status.armed == false);
        CHECK(status.connected == false);
        CHECK(status.shuttingDown == false);
        CHECK(status.releaseConfirmed == true);
        CHECK(status.heldKeys.empty());
        CHECK(status.heldButtons.empty());
        CHECK(status.config.moveToEnabled == false);
        CHECK(status.capabilities.relativeMove && status.capabilities.absoluteMove);
        CHECK(status.capabilities.keyHold && status.capabilities.modifiers);
        CHECK(status.capabilities.scroll == false);  // 没有滚轮
        CHECK(testbox::kMaxRelativeDelta == 127);
    }

    // ---- 默认 DISARMED：输入一律拒绝，不发任何报告 ----
    {
        Harness h;
        CHECK(h.core->moveRelative(1, 2).code == InputCode::NotArmed);
        CHECK(h.core->moveTo(1, 2).code == InputCode::NotArmed);
        CHECK(h.core->click("left").code == InputCode::NotArmed);
        CHECK(h.core->clickAt("left", 1, 2).code == InputCode::NotArmed);
        CHECK(h.core->buttonDown("left").code == InputCode::NotArmed);
        CHECK(h.core->buttonUp("left").code == InputCode::NotArmed);
        CHECK(h.core->keyTap("A", {}).code == InputCode::NotArmed);
        CHECK(h.core->keyDown("A").code == InputCode::NotArmed);
        CHECK(h.core->keyUp("A").code == InputCode::NotArmed);
        CHECK(h.core->typeText("hi").code == InputCode::NotArmed);
        CHECK(h.backend->inputCallCount() == 0);
        CHECK(h.core->status().armed == false);
        CHECK(h.core->status().connected == false);
    }

    // ---- 非法参数与 arm 状态无关：未 arm 时同样返回同一种错误 ----
    {
        Harness h;
        CHECK(h.core->click("thumb").code == InputCode::InvalidArgument);
        CHECK(h.core->keyDown("a b").code == InputCode::InvalidArgument);
        CHECK(h.core->typeText("caf\xc3\xa9").code == InputCode::UnsupportedCharacter);
        CHECK(h.core->moveRelative(128, 0).code == InputCode::InvalidArgument);
        CHECK(h.backend->inputCallCount() == 0);
    }

    // ---- 后端不存在：不能 arm；后端出现后下一次 arm 成功 ----
    {
        Harness h;
        h.backend->available = false;
        const InputResult result = h.core->arm("");
        CHECK(result.code == InputCode::DriverUnavailable);
        CHECK(result.message.find("fake: device missing") != std::string::npos);
        CHECK(h.core->click("left").code == InputCode::NotArmed);
        CHECK(h.backend->inputCallCount() == 0);
        h.backend->available = true;
        CHECK(h.core->arm("").code == InputCode::Ok);
        CHECK(h.core->status().armed == true);
    }

    // ---- arm 时建立连接，并先发一轮中性报告 ----
    {
        Harness h;
        CHECK(h.core->arm("ctx-1").code == InputCode::Ok);
        const std::vector<Call> calls = h.backend->calls();
        CHECK(calls.size() == 5);
        if (calls.size() == 5) {
            CHECK(calls[0].kind == "connect");
            CHECK(calls[1].kind == "key" && calls[1].a == 0 && calls[1].keys == usages({}));
            CHECK(calls[2].kind == "button" && calls[2].b == 0);
            CHECK(calls[3].kind == "button" && calls[3].b == 0);
            CHECK(calls[4].kind == "button" && calls[4].b == 0);
        }
        const testbox::InputStatus status = h.core->status();
        CHECK(status.armed && status.connected);
        CHECK(status.armContext == "ctx-1");
        // 重复 arm 不会再次连接或重复发中性报告
        CHECK(h.core->arm("ctx-2").code == InputCode::Ok);
        CHECK(h.backend->calls().size() == 5);
        CHECK(h.core->status().armContext == "ctx-2");
    }

    // ---- 单击：恰好一次按下和一次释放 ----
    {
        Harness h;
        h.core->arm("");
        h.backend->clearCalls();
        CHECK(h.core->click("left").code == InputCode::Ok);
        std::vector<Call> buttons = ofKind(h.backend->calls(), "button");
        CHECK(buttons.size() == 2);
        if (buttons.size() == 2) {
            CHECK(buttons[0].a == 1 && buttons[0].b == 1);
            CHECK(buttons[1].a == 1 && buttons[1].b == 0);
        }
        CHECK(ofKind(h.backend->calls(), "key").empty());
        h.backend->clearCalls();
        CHECK(h.core->click("middle").code == InputCode::Ok);
        buttons = ofKind(h.backend->calls(), "button");
        CHECK(buttons.size() == 2);
        if (buttons.size() == 2) {
            CHECK(buttons[0].a == 4 && buttons[1].a == 4);
        }
    }

    // ---- 非法参数：返回同一种错误，不发输入，不影响 arm 状态 ----
    {
        Harness h;
        h.core->arm("");
        h.backend->clearCalls();
        struct Bad {
            std::function<InputResult()> action;
            InputCode code;
        };
        const Bad bad[] = {
            {[&] { return h.core->moveRelative(128, 0); }, InputCode::InvalidArgument},
            {[&] { return h.core->moveRelative(-128, 0); }, InputCode::InvalidArgument},
            {[&] { return h.core->moveRelative(0, 128); }, InputCode::InvalidArgument},
            {[&] { return h.core->click("thumb"); }, InputCode::InvalidArgument},
            {[&] { return h.core->click("LEFT"); }, InputCode::InvalidArgument},  // 按钮名区分大小写
            {[&] { return h.core->buttonDown("back"); }, InputCode::InvalidArgument},
            {[&] { return h.core->clickAt("thumb", 1, 2); }, InputCode::InvalidArgument},
            {[&] { return h.core->keyTap("FOO", {}); }, InputCode::InvalidArgument},
            {[&] { return h.core->keyTap("A", {"A"}); }, InputCode::InvalidArgument},  // 只能放修饰键
            {[&] { return h.core->keyTap("A", {"CTRL", "enter"}); }, InputCode::InvalidArgument},
            {[&] { return h.core->keyDown("a b"); }, InputCode::InvalidArgument},
            {[&] { return h.core->keyUp("a b"); }, InputCode::InvalidArgument},
            {[&] { return h.core->typeText("caf\xc3\xa9"); }, InputCode::UnsupportedCharacter},
            {[&] { return h.core->typeText("line1\r"); }, InputCode::UnsupportedCharacter},  // \r 明确不支持
            {[&] { return h.core->typeText("\xe4\xb8\xad\xe6\x96\x87"); }, InputCode::UnsupportedCharacter},
            {[&] { return h.core->typeText("\x01"); }, InputCode::UnsupportedCharacter},
            {[&] { return h.core->typeText("a\x7f"); }, InputCode::UnsupportedCharacter},
        };
        for (const Bad& item : bad) {
            CHECK(item.action().code == item.code);
        }
        CHECK(h.core->typeText(std::string(129, 'a')).code == InputCode::InvalidArgument);
        CHECK(h.core->typeText(std::string(128, 'a')).code == InputCode::Ok);
        // 长度按字符数算：多字节字符不被当成好几个字符。
        CHECK(h.core->typeText(std::string("\xc3\xa9")).code == InputCode::UnsupportedCharacter);
        CHECK(h.backend->inputCallCount() == 128 * 2);  // 只有那一次 128 字符的 TypeText 发了报告
        CHECK(h.core->status().armed == true);
    }

    // ---- 相对移动：一份报告，范围 [-127, 127] ----
    {
        Harness h;
        h.core->arm("");
        h.backend->clearCalls();
        CHECK(h.core->moveRelative(-127, 127).code == InputCode::Ok);
        const std::vector<Call> moves = ofKind(h.backend->calls(), "relative");
        CHECK(moves.size() == 1);
        if (moves.size() == 1) {
            CHECK(moves[0].a == -127 && moves[0].b == 127);
        }
    }

    // ---- 绝对移动：默认关闭 ----
    {
        Harness h;
        h.core->arm("");
        h.backend->clearCalls();  // arm 自身会发一轮中性报告
        CHECK(h.core->moveTo(100, 200).code == InputCode::UnsupportedOperation);
        CHECK(h.core->clickAt("left", 100, 200).code == InputCode::UnsupportedOperation);
        CHECK(h.backend->inputCallCount() == 0);
        // ClickAt 自身的位置先移动；不带位置的 Click 不受影响。
        CHECK(h.core->click("left").code == InputCode::Ok);
        CHECK(ofKind(h.backend->calls(), "move").empty());
    }

    // ---- 绝对移动：打开后校验桌面范围，带坐标的点击先移动 ----
    {
        InputConfig config = fastConfig();
        config.moveToEnabled = true;
        Harness h(config);
        CHECK(h.core->config().moveToEnabled == true);
        h.core->arm("");
        h.backend->clearCalls();
        const InputResult moved = h.core->moveTo(300, 400);
        CHECK(moved.code == InputCode::Ok);
        CHECK(moved.x == 300 && moved.y == 400);
        CHECK(ofKind(h.backend->calls(), "move").size() == 1);
        h.backend->clearCalls();
        CHECK(h.core->moveTo(1920, 0).code == InputCode::InvalidArgument);
        CHECK(h.core->moveTo(0, -1).code == InputCode::InvalidArgument);
        CHECK(h.backend->inputCallCount() == 0);
        h.backend->clearCalls();
        const InputResult clicked = h.core->clickAt("right", 10, 20);
        CHECK(clicked.code == InputCode::Ok && clicked.x == 10 && clicked.y == 20);
        const std::vector<Call> all = h.backend->calls();
        CHECK(all.size() == 3);
        if (all.size() == 3) {
            CHECK(all[0].kind == "move" && all[0].x == 10 && all[0].y == 20);
            CHECK(all[1].kind == "button" && all[1].a == 2 && all[1].b == 1);
            CHECK(all[2].kind == "button" && all[2].b == 0);
        }
    }

    // ---- 鼠标键长按 ----
    {
        Harness h;
        h.core->arm("");
        CHECK(h.core->buttonDown("left").code == InputCode::Ok);
        CHECK(is(h.core->status().heldButtons, {"left"}));
        // 重复按下不重复发报告
        h.backend->clearCalls();
        h.core->buttonDown("left");
        CHECK(h.backend->inputCallCount() == 0);
        // 按住期间相对移动照常发出
        h.core->moveRelative(3, 4);
        CHECK(ofKind(h.backend->calls(), "relative").size() == 1);
        CHECK(h.core->buttonUp("left").code == InputCode::Ok);
        CHECK(h.core->status().heldButtons.empty());
        // 释放一个没按下的按钮仍然向后端发一份释放，且返回成功
        h.backend->clearCalls();
        CHECK(h.core->buttonUp("left").code == InputCode::Ok);
        CHECK(h.backend->inputCallCount() == 1);
    }

    // ---- 键盘长按：报告由当前状态整体渲染 ----
    {
        Harness h;
        h.core->arm("");
        h.backend->clearCalls();
        h.core->keyDown("A");
        h.core->keyDown("b");  // 键名不区分大小写
        h.core->keyDown("A");  // 重复按下不重复发报告
        std::vector<Call> keys = ofKind(h.backend->calls(), "key");
        CHECK(keys.size() == 2);
        if (keys.size() == 2) {
            CHECK(keys[0].a == 0 && keys[0].keys == usages({0x04}));
            CHECK(keys[1].a == 0 && keys[1].keys == usages({0x04, 0x05}));
        }
        CHECK(is(h.core->status().heldKeys, {"A", "B"}));
        h.core->keyUp("A");
        keys = ofKind(h.backend->calls(), "key");
        CHECK(keys.size() == 3);
        if (keys.size() == 3) {
            CHECK(keys[2].keys == usages({0x05}));
        }
        // 修饰键占用修饰键字节，别名解析成规范名
        h.core->keyDown("ctrl");
        h.core->keyDown("RIGHTSHIFT");
        keys = ofKind(h.backend->calls(), "key");
        CHECK(keys.size() == 5);
        if (keys.size() == 5) {
            CHECK(keys[3].a == 0x01 && keys[4].a == 0x21);
        }
        CHECK(is(h.core->status().heldKeys, {"B", "LEFTCTRL", "RIGHTSHIFT"}));
        h.core->keyUp("CTRL");
        keys = ofKind(h.backend->calls(), "key");
        CHECK(keys.size() == 6);
        if (keys.size() == 6) {
            CHECK(keys[5].a == 0x20);
        }
        // 释放没按下的键也会把当前状态整体重发一遍，内容与上一份报告相同
        h.backend->clearCalls();
        CHECK(h.core->keyUp("F5").code == InputCode::Ok);
        CHECK(h.backend->inputCallCount() == 1);
    }

    // ---- 6 键上限 ----
    {
        Harness h;
        h.core->arm("");
        const char* const names[] = {"A", "B", "C", "D", "E", "F"};
        for (int i = 0; i < 6; ++i) {
            CHECK(h.core->keyDown(names[i]).code == InputCode::Ok);
        }
        h.backend->clearCalls();
        CHECK(h.core->keyDown("G").code == InputCode::RolloverFull);
        CHECK(h.core->keyTap("G", {}).code == InputCode::RolloverFull);
        // 已经按住的键不能再敲
        CHECK(h.core->keyTap("A", {}).code == InputCode::InvalidState);
        CHECK(h.core->typeText("abc").code == InputCode::InvalidState);
        CHECK(h.backend->inputCallCount() == 0);
        // 修饰键不占 6 键数组
        CHECK(h.core->keyDown("ALT").code == InputCode::Ok);
    }

    // ---- 单键与组合键：先按修饰键、再按主键，逆序释放 ----
    {
        Harness h;
        h.core->arm("");
        h.backend->clearCalls();
        CHECK(h.core->keyTap("enter", {}).code == InputCode::Ok);
        std::vector<Call> keys = ofKind(h.backend->calls(), "key");
        CHECK(keys.size() == 2);
        if (keys.size() == 2) {
            CHECK(keys[0].a == 0 && keys[0].keys == usages({0x28}));
            CHECK(keys[1].a == 0 && keys[1].keys == usages({}));
        }

        h.backend->clearCalls();
        CHECK(h.core->keyTap("S", {"CTRL", "SHIFT"}).code == InputCode::Ok);
        keys = ofKind(h.backend->calls(), "key");
        CHECK(keys.size() == 6);
        if (keys.size() == 6) {
            CHECK(keys[0].a == 0x01 && keys[0].keys == usages({}));       // CTRL
            CHECK(keys[1].a == 0x03 && keys[1].keys == usages({}));       // CTRL+SHIFT
            CHECK(keys[2].a == 0x03 && keys[2].keys == usages({0x16}));   // + S
            CHECK(keys[3].a == 0x03 && keys[3].keys == usages({}));       // S 释放
            CHECK(keys[4].a == 0x01 && keys[4].keys == usages({}));       // SHIFT 释放
            CHECK(keys[5].a == 0 && keys[5].keys == usages({}));          // CTRL 释放
        }
        CHECK(h.core->status().heldKeys.empty());

        // 调用方已经按住的修饰键不会被组合键释放
        h.core->keyDown("CTRL");
        h.backend->clearCalls();
        CHECK(h.core->keyTap("S", {"ctrl"}).code == InputCode::Ok);
        keys = ofKind(h.backend->calls(), "key");
        CHECK(keys.size() == 2);
        if (keys.size() == 2) {
            CHECK(keys[0].a == 0x01 && keys[0].keys == usages({0x16}));
            CHECK(keys[1].a == 0x01 && keys[1].keys == usages({}));
        }
        CHECK(is(h.core->status().heldKeys, {"LEFTCTRL"}));
        h.core->keyUp("CTRL");

        // 重复的修饰键只按一次
        h.backend->clearCalls();
        CHECK(h.core->keyTap("S", {"SHIFT", "shift", "LEFTSHIFT"}).code == InputCode::Ok);
        keys = ofKind(h.backend->calls(), "key");
        CHECK(keys.size() == 4);

        // 主键本身是修饰键时只按修饰键
        h.backend->clearCalls();
        CHECK(h.core->keyTap("ctrl", {}).code == InputCode::Ok);
        keys = ofKind(h.backend->calls(), "key");
        CHECK(keys.size() == 2);
        if (keys.size() == 2) {
            CHECK(keys[0].a == 0x01 && keys[0].keys == usages({}));
            CHECK(keys[1].a == 0 && keys[1].keys == usages({}));
        }
    }

    // ---- TypeText ----
    {
        Harness h;
        h.core->arm("");
        h.backend->clearCalls();
        const InputResult typed = h.core->typeText("Hi!");
        CHECK(typed.code == InputCode::Ok && typed.typed == 3);
        std::vector<Call> keys = ofKind(h.backend->calls(), "key");
        // H: Shift+h，i，!: Shift+1；每个字符一份按下报告、一份释放报告
        CHECK(keys.size() == 6);
        if (keys.size() == 6) {
            CHECK(keys[0].a == 0x02 && keys[0].keys == usages({0x0b}));
            CHECK(keys[1].a == 0 && keys[1].keys == usages({}));
            CHECK(keys[2].a == 0 && keys[2].keys == usages({0x0c}));
            CHECK(keys[3].a == 0 && keys[3].keys == usages({}));
            CHECK(keys[4].a == 0x02 && keys[4].keys == usages({0x1e}));
            CHECK(keys[5].a == 0 && keys[5].keys == usages({}));
        }
        CHECK(h.core->status().heldKeys.empty());

        // 空文本：成功，打出的字符数是 0，不发报告。
        h.backend->clearCalls();
        const InputResult empty = h.core->typeText("");
        CHECK(empty.code == InputCode::Ok && empty.typed == 0);
        CHECK(h.backend->inputCallCount() == 0);

        // 全部可打印 ASCII 加 \n、\t 都能映射
        h.backend->clearCalls();
        std::string ascii;
        for (int c = 0x20; c < 0x7f; ++c) {
            ascii.push_back(static_cast<char>(c));
        }
        const InputResult all = h.core->typeText(ascii);
        CHECK(all.code == InputCode::Ok && all.typed == 95);
        CHECK(ofKind(h.backend->calls(), "key").size() == 190);
        const InputResult newline = h.core->typeText("a\nb\tc");
        CHECK(newline.code == InputCode::Ok && newline.typed == 5);

        // 被长按占用的键打不出对应的字符：整段拒绝，一个报告都不发
        h.core->keyDown("E");
        h.backend->clearCalls();
        CHECK(h.core->typeText("abc").code == InputCode::Ok);
        CHECK(h.core->typeText("fed").code == InputCode::InvalidState);
        CHECK(h.backend->inputCallCount() == 6);
    }

    // ---- releaseAll 与 disarm ----
    {
        Harness h;
        h.core->arm("");
        h.core->keyDown("A");
        h.core->keyDown("CTRL");
        h.core->buttonDown("middle");
        h.backend->clearCalls();
        const InputResult released = h.core->releaseAll();
        CHECK(released.code == InputCode::Ok && released.released);
        const std::vector<Call> calls = h.backend->calls();
        CHECK(calls.size() == 4);
        if (calls.size() == 4) {
            CHECK(calls[0].kind == "key" && calls[0].a == 0 && calls[0].keys == usages({}));
            CHECK(calls[1].kind == "button" && calls[1].b == 0);
            CHECK(calls[2].kind == "button" && calls[2].b == 0);
            CHECK(calls[3].kind == "button" && calls[3].b == 0);
        }
        CHECK(h.core->status().heldKeys.empty());
        CHECK(h.core->status().armed == true);  // releaseAll 不改变 arm 状态

        h.core->buttonDown("left");
        h.backend->clearCalls();
        const InputResult disarm = h.core->disarm();
        CHECK(disarm.code == InputCode::Ok && disarm.released);
        CHECK(ofKind(h.backend->calls(), "button").size() == 3);
        CHECK(h.core->status().armed == false);
        CHECK(h.core->click("left").code == InputCode::NotArmed);
        // 重新 arm 后恢复
        CHECK(h.core->arm("").code == InputCode::Ok);
        CHECK(h.core->click("left").code == InputCode::Ok);
    }

    // ---- abort：解除 arm 并释放；之后必须重新 arm ----
    {
        Harness h;
        h.core->arm("");
        h.core->keyDown("A");
        h.core->buttonDown("right");
        h.backend->clearCalls();
        h.core->abort();
        const testbox::InputStatus status = h.core->status();
        CHECK(status.armed == false);
        CHECK(status.heldKeys.empty() && status.heldButtons.empty());
        CHECK(status.armContext.empty());
        const std::vector<Call> calls = h.backend->calls();
        CHECK(calls.size() == 4);  // 空键盘状态 + 三个鼠标键释放
        if (calls.size() == 4) {
            CHECK(calls[0].kind == "key" && calls[0].keys == usages({}));
        }
        CHECK(h.core->click("left").code == InputCode::NotArmed);
        CHECK(h.core->keyTap("A", {}).code == InputCode::NotArmed);
        // abort 可以重复调用，也可以在没有 arm 时调用
        h.core->abort();
        CHECK(h.core->status().armed == false);
        CHECK(h.core->arm("").code == InputCode::Ok);
        CHECK(h.core->keyTap("A", {}).code == InputCode::Ok);
    }

    // ---- abort 中断正在执行的 TypeText，带上已打出的字符数并释放 ----
    {
        InputConfig config = fastConfig();
        config.typeCharDelayMs = 40;
        Harness h(config);
        h.core->arm("");
        std::thread aborter([&h] {
            std::this_thread::sleep_for(std::chrono::milliseconds(10));
            h.core->abort();
        });
        const InputResult result = h.core->typeText("abcdef");
        aborter.join();
        CHECK(result.code == InputCode::Aborted);
        CHECK(result.typed >= 1 && result.typed < 6);
        CHECK(result.released);
        const testbox::InputStatus status = h.core->status();
        CHECK(status.armed == false);
        CHECK(status.heldKeys.empty());
        CHECK(h.core->typeText("ab").code == InputCode::NotArmed);
        CHECK(h.core->arm("").code == InputCode::Ok);
        const InputResult again = h.core->typeText("ab");
        CHECK(again.code == InputCode::Ok && again.typed == 2);
    }

    // ---- 看门狗：长按到期自动释放并留下记录 ----
    {
        InputConfig config = fastConfig();
        config.maxHoldMs = 20;
        Harness h(config);
        h.core->arm("");
        h.core->keyDown("A");
        CHECK(h.waitFor([&] { return h.core->status().heldKeys.empty(); }, 1000));
        testbox::InputStatus status = h.core->status();
        CHECK(status.heldKeys.empty());
        CHECK(status.expiredHoldCount == 1);
        CHECK(is(status.lastExpiredKeys, {"A"}));
        CHECK(status.lastExpiredButtons.empty());
        // 修饰键到期后留下的是规范名。
        h.core->keyDown("shift");
        CHECK(h.waitFor([&] { return h.core->status().heldKeys.empty(); }, 1000));
        status = h.core->status();
        CHECK(status.expiredHoldCount == 2);
        CHECK(is(status.lastExpiredKeys, {"LEFTSHIFT"}));
        CHECK(status.armed == true);  // 到期释放不改变 arm 状态
        CHECK(status.releaseConfirmed == true);
        std::vector<Call> keys = ofKind(h.backend->calls(), "key");
        CHECK(!keys.empty() && keys.back().a == 0 && keys.back().keys == usages({}));

        h.backend->clearCalls();
        h.core->buttonDown("left");
        CHECK(h.waitFor([&] { return h.core->status().heldButtons.empty(); }, 1000));
        status = h.core->status();
        CHECK(status.heldButtons.empty());
        CHECK(status.expiredHoldCount == 3);
        CHECK(is(status.lastExpiredButtons, {"left"}));
        CHECK(status.lastExpiredKeys.empty());
        const std::vector<Call> buttons = ofKind(h.backend->calls(), "button");
        CHECK(buttons.size() == 2);  // 按下 + 到期释放
        if (buttons.size() == 2) {
            CHECK(buttons[0].a == 1 && buttons[0].b == 1);
            CHECK(buttons[1].a == 1 && buttons[1].b == 0);
        }

        // 释放之后再按住的键会得到新的到期时间。
        h.core->keyDown("B");
        CHECK(is(h.core->status().heldKeys, {"B"}));
        CHECK(h.waitFor([&] { return h.core->status().heldKeys.empty(); }, 1000));
        CHECK(h.core->status().expiredHoldCount == 4);
    }

    // ---- 后端错误：解除 arm、释放并立即重连 ----
    {
        Harness h;
        h.core->arm("");
        h.backend->failOnCall = h.backend->inputCallCount() + 2;  // 点击的“释放”那一次失败
        const InputResult body = h.core->click("left");
        CHECK(body.code == InputCode::DriverError);
        CHECK(body.released);
        CHECK(body.message.find("driver operation failed") != std::string::npos);
        const testbox::InputStatus status = h.core->status();
        CHECK(status.armed == false);
        CHECK(status.connected == true);
        CHECK(status.heldKeys.empty());
        CHECK(status.lastError == body.message);
    }

    // ---- 后端消失：arm 状态下的输入返回 DRIVER_UNAVAILABLE 并重连 ----
    {
        Harness h;
        h.core->arm("");
        h.backend->dropDevice();
        CHECK(h.core->moveRelative(1, 1).code == InputCode::DriverUnavailable);
        const testbox::InputStatus status = h.core->status();
        CHECK(status.armed == false);
        CHECK(status.connected == true);
        CHECK(status.releaseConfirmed == true);
    }

    // ---- 打字中途失败：带上已打出的字符数，之后没有遗留的按下状态 ----
    {
        Harness h;
        h.core->arm("");
        h.backend->failOnCall = h.backend->inputCallCount() + 3;  // 第 2 个字符按下时失败
        const InputResult body = h.core->typeText("abcd");
        CHECK(body.code == InputCode::DriverError);
        CHECK(body.typed == 1);
        CHECK(body.released);
        CHECK(h.core->status().heldKeys.empty());
        CHECK(h.core->status().armed == false);
    }

    // ---- 移动不到位：解除 arm 并释放，不点击 ----
    {
        InputConfig config = fastConfig();
        config.moveToEnabled = true;
        Harness h(config);
        h.backend->moveBehaviour = MoveBehaviour::NeverReach;
        h.backend->setCursor(7, 9);
        h.core->arm("");
        const InputResult body = h.core->moveTo(500, 500);
        CHECK(body.code == InputCode::MoveFailed);
        CHECK(body.released);
        CHECK(body.x == 7 && body.y == 9);  // 报告光标实际所在的位置
        const testbox::InputStatus status = h.core->status();
        CHECK(status.armed == false && status.connected == true);
        CHECK(h.core->moveTo(5, 5).code == InputCode::NotArmed);
        CHECK(h.core->arm("").code == InputCode::Ok);
        h.backend->clearCalls();
        CHECK(h.core->clickAt("left", 500, 500).code == InputCode::MoveFailed);
        CHECK(!hasCall(h.backend->calls(), "button", 1));
        CHECK(ofKind(h.backend->calls(), "move").size() == 1);
        CHECK(h.core->status().armed == false);
    }

    // ---- shutdown ----
    {
        Harness h;
        h.core->arm("");
        h.core->keyDown("A");
        h.backend->clearCalls();
        const InputResult body = h.core->shutdown();
        CHECK(body.code == InputCode::Ok && body.released);
        CHECK(h.core->status().shuttingDown == true);
        CHECK(h.core->status().armed == false);
        const std::vector<Call> calls = h.backend->calls();
        CHECK(calls.size() == 5);  // 空键盘状态 + 三个鼠标键释放 + disconnect
        if (calls.size() == 5) {
            CHECK(calls.front().kind == "key" && calls.front().keys == usages({}));
            CHECK(calls.back().kind == "disconnect");
        }
        CHECK(h.core->arm("").code == InputCode::ShuttingDown);
        CHECK(h.core->click("left").code == InputCode::ShuttingDown);
        CHECK(h.core->moveRelative(1, 1).code == InputCode::ShuttingDown);
        CHECK(h.core->disarm().code == InputCode::ShuttingDown);
        CHECK(h.core->releaseAll().code == InputCode::ShuttingDown);
        CHECK(h.core->shutdown().released);  // 幂等
        CHECK(h.backend->calls().size() == 5);
    }

    // ---- shutdown 等进行中的 TypeText 停下，再释放和断开 ----
    {
        InputConfig config = fastConfig();
        config.typeCharDelayMs = 40;
        Harness h(config);
        h.core->arm("");
        std::thread closer([&h] {
            std::this_thread::sleep_for(std::chrono::milliseconds(10));
            h.core->shutdown();
        });
        const InputResult result = h.core->typeText("abcdef");
        closer.join();
        CHECK(result.code == InputCode::Aborted);
        CHECK(result.typed >= 1 && result.typed < 6);
        const testbox::InputStatus status = h.core->status();
        CHECK(status.shuttingDown == true);
        CHECK(status.heldKeys.empty());
        CHECK(ofKind(h.backend->calls(), "disconnect").size() == 1);  // 动作停下之后才断开
    }

    // ---- 配置硬上限与修改时机 ----
    {
        InputConfig config;
        CHECK(testbox::validateConfig(config).empty());
        config.maxTextLength = testbox::kHardMaxTextLength + 1;
        CHECK(!testbox::validateConfig(config).empty());
        config = InputConfig{};
        config.maxHoldMs = 0;
        CHECK(!testbox::validateConfig(config).empty());
        config = InputConfig{};
        config.pressDelayMs = testbox::kHardMaxPressDelayMs + 1;
        CHECK(!testbox::validateConfig(config).empty());
        config = InputConfig{};
        config.pressDelayMs = config.maxHoldMs;  // 按下时长必须短于最长保持时间
        CHECK(!testbox::validateConfig(config).empty());
        config = InputConfig{};
        config.typeCharDelayMs = -1;
        CHECK(!testbox::validateConfig(config).empty());
        config = InputConfig{};
        config.watchdogTickMs = 0;
        CHECK(!testbox::validateConfig(config).empty());
        bool threw = false;
        try {
            InputConfig invalid;
            invalid.maxTextLength = 0;
            InputCore core(std::make_shared<FakeBackend>(), invalid);
        } catch (const std::invalid_argument&) {
            threw = true;
        }
        CHECK(threw);
    }
    {
        Harness h;
        CHECK(h.core->config().maxTextLength == 128);
        InputConfig config = fastConfig();
        config.maxTextLength = 64;
        config.moveToEnabled = true;
        CHECK(h.core->setConfig(config).code == InputCode::Ok);
        CHECK(h.core->config().maxTextLength == 64);
        CHECK(h.core->config().moveToEnabled == true);
        config.maxTextLength = 999;
        const InputResult invalid = h.core->setConfig(config);
        CHECK(invalid.code == InputCode::InvalidArgument);
        CHECK(h.core->config().maxTextLength == 64);  // 没有被写进去
        h.core->arm("");
        config.maxTextLength = 65;
        CHECK(h.core->setConfig(config).code == InputCode::InvalidState);  // arm 之后不能改
        CHECK(h.core->config().maxTextLength == 64);
        h.core->disarm();
        CHECK(h.core->setConfig(config).code == InputCode::Ok);
        CHECK(h.core->config().maxTextLength == 65);
        // 新上限立即生效
        h.core->arm("");
        CHECK(h.core->typeText(std::string(66, 'a')).code == InputCode::InvalidArgument);
        CHECK(h.core->typeText(std::string(65, 'a')).code == InputCode::Ok);
    }

    // ---- 错误码名称：与原桥接协议的错误码一致 ----
    {
        using testbox::inputCodeName;
        CHECK(std::string(inputCodeName(InputCode::InvalidArgument)) == "INVALID_ARGUMENT");
        CHECK(std::string(inputCodeName(InputCode::NotArmed)) == "NOT_ARMED");
        CHECK(std::string(inputCodeName(InputCode::DriverUnavailable)) == "DRIVER_UNAVAILABLE");
        CHECK(std::string(inputCodeName(InputCode::DriverError)) == "DRIVER_ERROR");
        CHECK(std::string(inputCodeName(InputCode::UnsupportedOperation)) == "UNSUPPORTED_OPERATION");
        CHECK(std::string(inputCodeName(InputCode::RolloverFull)) == "ROLLOVER_FULL");
        CHECK(std::string(inputCodeName(InputCode::InvalidState)) == "INVALID_STATE");
        CHECK(std::string(inputCodeName(InputCode::UnsupportedCharacter)) == "UNSUPPORTED_CHARACTER");
        CHECK(std::string(inputCodeName(InputCode::ShuttingDown)) == "SHUTTING_DOWN");
        CHECK(std::string(inputCodeName(InputCode::Aborted)) == "ABORTED");
        CHECK(std::string(inputCodeName(InputCode::InternalError)) == "INTERNAL_ERROR");
    }
}

}  // namespace testsuite
