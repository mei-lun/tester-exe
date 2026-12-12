#include "test_util.h"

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
#include "version.h"

namespace {

using fake::Call;
using fake::FakeBackend;
using fake::MoveBehaviour;
using hidbridge::AbortCheck;
using hidbridge::BridgeConfig;
using hidbridge::BridgeCore;
using testutil::call;
using testutil::errorCode;
using testutil::json;
using testutil::parseLine;

// 测试用配置：去掉敲击延迟，把看门狗和移动超时都调快。
BridgeConfig fastConfig() {
    BridgeConfig config;
    config.pressDelayMs = 0;
    config.typeCharDelayMs = 0;
    config.watchdogTickMs = 1;
    config.moveTimeoutMs = 30;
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

struct Harness {
    std::shared_ptr<FakeBackend> backend = std::make_shared<FakeBackend>();
    std::mutex eventsMutex;
    std::vector<std::string> events;
    std::unique_ptr<BridgeCore> core;

    explicit Harness(BridgeConfig config = fastConfig(), AbortCheck abortCheck = nullptr) {
        core = std::make_unique<BridgeCore>(
            backend, config,
            [this](const std::string& line) {
                std::lock_guard<std::mutex> lock(eventsMutex);
                events.push_back(line);
            },
            std::move(abortCheck));
    }

    std::vector<std::string> collectedEvents() {
        std::lock_guard<std::mutex> lock(eventsMutex);
        return events;
    }
};

}  // namespace

namespace testsuite {

void testCore() {
    // ---- 握手 ----
    {
        Harness h;
        const json ready = parseLine(h.core->readyLine());
        CHECK(ready.at("event") == "ready");
        CHECK(ready.at("protocol") == HIDBRIDGE_PROTOCOL_VERSION);
        CHECK(ready.at("key_table_version") == HIDBRIDGE_KEY_TABLE_VERSION);
        CHECK(ready.at("driver_connected") == false);
        CHECK(ready.at("move_to_enabled") == false);
        CHECK(ready.at("capabilities").at("scroll") == false);
        CHECK(ready.at("capabilities").at("modifiers") == true);
        CHECK(ready.at("limits").at("max_mouse_delta") == 127);
    }

    // ---- 默认 DISARMED：输入一律拒绝，不发任何报告 ----
    {
        Harness h;
        const char* const ops[] = {"move_relative", "move_to",    "click",      "button_down", "button_up",
                                   "key_tap",        "key_down",   "key_up",     "type_text",   "scroll"};
        const char* const args[] = {R"({"dx":1,"dy":2})", R"({"x":1,"y":2})", R"({"button":"left"})",
                                    R"({"button":"left"})", R"({"button":"left"})", R"({"key":"A"})",
                                    R"({"key":"A"})", R"({"key":"A"})", R"({"text":"hi"})",
                                    R"({"delta_x":0,"delta_y":1})"};
        for (std::size_t i = 0; i < sizeof(ops) / sizeof(ops[0]); ++i) {
            CHECK(errorCode(call(*h.core, static_cast<std::int64_t>(i), ops[i], args[i])) == "NOT_ARMED");
        }
        CHECK(h.backend->inputCallCount() == 0);
        const json status = parseLine(call(*h.core, 50, "status")).at("result");
        CHECK(status.at("armed") == false);
        CHECK(status.at("connected") == false);
    }

    // ---- 驱动不存在：不能 arm；驱动出现后下一次 arm 成功 ----
    {
        Harness h;
        h.backend->available = false;
        const std::string response = call(*h.core, 1, "arm");
        CHECK(errorCode(response) == "DRIVER_UNAVAILABLE");
        CHECK(parseLine(response).at("error").at("message").get<std::string>().find("fake: device missing") !=
              std::string::npos);
        CHECK(errorCode(call(*h.core, 2, "click", R"({"button":"left"})")) == "NOT_ARMED");
        CHECK(h.backend->inputCallCount() == 0);
        h.backend->available = true;
        CHECK(parseLine(call(*h.core, 3, "arm")).at("result").at("armed") == true);
    }

    // ---- arm 时建立连接，并先发一轮中性报告 ----
    {
        Harness h;
        CHECK(parseLine(call(*h.core, 1, "arm")).at("result").at("armed") == true);
        const std::vector<Call> calls = h.backend->calls();
        CHECK(calls.size() == 5);
        CHECK(calls[0].kind == "connect");
        CHECK(calls[1].kind == "key" && calls[1].a == 0 && calls[1].keys == usages({}));
        CHECK(calls[2].kind == "button" && calls[2].b == 0);
        CHECK(calls[3].kind == "button" && calls[3].b == 0);
        CHECK(calls[4].kind == "button" && calls[4].b == 0);
        const json status = parseLine(call(*h.core, 2, "status")).at("result");
        CHECK(status.at("armed") == true);
        CHECK(status.at("connected") == true);
        CHECK(parseLine(call(*h.core, 3, "ping")).at("result").at("pong") == true);
        // 重复 arm 不会再次连接或重复发中性报告
        call(*h.core, 4, "arm");
        CHECK(h.backend->calls().size() == 5);
    }

    // ---- 单击：恰好一次按下和一次释放 ----
    {
        Harness h;
        call(*h.core, 1, "arm");
        h.backend->clearCalls();
        CHECK(parseLine(call(*h.core, 2, "click", R"({"button":"left"})")).at("ok") == true);
        std::vector<Call> buttons = ofKind(h.backend->calls(), "button");
        CHECK(buttons.size() == 2);
        CHECK(buttons[0].a == 1 && buttons[0].b == 1);
        CHECK(buttons[1].a == 1 && buttons[1].b == 0);
        CHECK(ofKind(h.backend->calls(), "key").empty());
        h.backend->clearCalls();
        CHECK(parseLine(call(*h.core, 3, "click", R"({"button":"middle"})")).at("ok") == true);
        buttons = ofKind(h.backend->calls(), "button");
        CHECK(buttons.size() == 2 && buttons[0].a == 4 && buttons[1].a == 4);
    }

    // ---- 非法参数：返回同一种错误，不发输入，不影响 arm 状态 ----
    {
        Harness h;
        call(*h.core, 1, "arm");
        h.backend->clearCalls();
        struct Bad {
            const char* op;
            const char* args;
            const char* code;
        };
        const Bad bad[] = {
            {"move_relative", R"({"dx":128,"dy":0})", "INVALID_ARGUMENT"},
            {"move_relative", R"({"dx":-128,"dy":0})", "INVALID_ARGUMENT"},
            {"move_relative", R"({"dx":0,"dy":128})", "INVALID_ARGUMENT"},
            {"click", R"({"button":"thumb"})", "INVALID_ARGUMENT"},
            {"click", R"({"button":"LEFT"})", "INVALID_ARGUMENT"},  // 按钮名区分大小写
            {"click", R"({"button":"left","x":10})", "INVALID_ARGUMENT"},
            {"click", R"({"button":"left","y":10})", "INVALID_ARGUMENT"},
            {"button_down", R"({"button":"back"})", "INVALID_ARGUMENT"},
            {"key_tap", R"({"key":"FOO"})", "INVALID_ARGUMENT"},
            {"key_tap", R"({"key":"A","modifiers":["A"]})", "INVALID_ARGUMENT"},  // 只能放修饰键
            {"key_down", R"({"key":"a b"})", "INVALID_ARGUMENT"},
            {"type_text", R"({"text":"caf\u00e9"})", "UNSUPPORTED_CHARACTER"},
            {"type_text", R"({"text":"line1\r"})", "UNSUPPORTED_CHARACTER"},  // \r 明确不支持
            {"type_text", "{\"text\":\"\xe4\xb8\xad\xe6\x96\x87\"}", "UNSUPPORTED_CHARACTER"},
            {"type_text", R"({"text":"\u0001"})", "UNSUPPORTED_CHARACTER"},
        };
        std::int64_t id = 10;
        for (const Bad& item : bad) {
            const std::string code = errorCode(call(*h.core, id++, item.op, item.args));
            CHECK(code == item.code);
        }
        const std::string longText(129, 'a');
        CHECK(errorCode(call(*h.core, id++, "type_text", "{\"text\":\"" + longText + "\"}")) == "INVALID_ARGUMENT");
        CHECK(h.backend->inputCallCount() == 0);
        CHECK(parseLine(call(*h.core, id, "status")).at("result").at("armed") == true);
    }

    // ---- 滚轮：上游鼠标报告没有滚轮 ----
    {
        Harness h;
        call(*h.core, 1, "arm");
        h.backend->clearCalls();
        CHECK(errorCode(call(*h.core, 2, "scroll", R"({"delta_x":0,"delta_y":3})")) == "UNSUPPORTED_OPERATION");
        CHECK(h.backend->inputCallCount() == 0);
    }

    // ---- 相对移动：一份报告，范围 [-127, 127] ----
    {
        Harness h;
        call(*h.core, 1, "arm");
        h.backend->clearCalls();
        CHECK(parseLine(call(*h.core, 2, "move_relative", R"({"dx":-127,"dy":127})")).at("ok") == true);
        const std::vector<Call> moves = ofKind(h.backend->calls(), "relative");
        CHECK(moves.size() == 1 && moves[0].a == -127 && moves[0].b == 127);
    }

    // ---- 绝对移动：默认关闭 ----
    {
        Harness h;
        call(*h.core, 1, "arm");
        h.backend->clearCalls();  // arm 自身会发一轮中性报告
        CHECK(errorCode(call(*h.core, 2, "move_to", R"({"x":100,"y":200})")) == "UNSUPPORTED_OPERATION");
        CHECK(errorCode(call(*h.core, 3, "click", R"({"button":"left","x":100,"y":200})")) == "UNSUPPORTED_OPERATION");
        CHECK(h.backend->inputCallCount() == 0);
    }

    // ---- 绝对移动：打开后校验桌面范围，带坐标的点击先移动 ----
    {
        BridgeConfig config = fastConfig();
        config.moveToEnabled = true;
        Harness h(config);
        CHECK(parseLine(h.core->readyLine()).at("move_to_enabled") == true);
        call(*h.core, 1, "arm");
        h.backend->clearCalls();
        const json moved = parseLine(call(*h.core, 2, "move_to", R"({"x":300,"y":400})"));
        CHECK(moved.at("ok") == true);
        CHECK(moved.at("result").at("x") == 300 && moved.at("result").at("y") == 400);
        CHECK(ofKind(h.backend->calls(), "move").size() == 1);
        h.backend->clearCalls();
        CHECK(errorCode(call(*h.core, 3, "move_to", R"({"x":1920,"y":0})")) == "INVALID_ARGUMENT");
        CHECK(errorCode(call(*h.core, 4, "move_to", R"({"x":0,"y":-1})")) == "INVALID_ARGUMENT");
        CHECK(h.backend->inputCallCount() == 0);
        h.backend->clearCalls();
        const json click = parseLine(call(*h.core, 5, "click", R"({"button":"right","x":10,"y":20})"));
        CHECK(click.at("ok") == true && click.at("result").at("x") == 10);
        const std::vector<Call> all = h.backend->calls();
        CHECK(all.size() == 3);
        CHECK(all[0].kind == "move" && all[0].x == 10 && all[0].y == 20);
        CHECK(all[1].kind == "button" && all[1].a == 2 && all[1].b == 1);
        CHECK(all[2].kind == "button" && all[2].b == 0);
    }

    // ---- 鼠标键长按 ----
    {
        Harness h;
        call(*h.core, 1, "arm");
        CHECK(parseLine(call(*h.core, 2, "button_down", R"({"button":"left"})")).at("result").at("held") == true);
        CHECK(parseLine(call(*h.core, 3, "status")).at("result").at("held_buttons") == json({"left"}));
        // 重复按下不重复发报告
        h.backend->clearCalls();
        call(*h.core, 4, "button_down", R"({"button":"left"})");
        CHECK(h.backend->inputCallCount() == 0);
        // 按住期间相对移动照常发出
        call(*h.core, 5, "move_relative", R"({"dx":3,"dy":4})");
        CHECK(ofKind(h.backend->calls(), "relative").size() == 1);
        CHECK(parseLine(call(*h.core, 6, "button_up", R"({"button":"left"})")).at("result").at("held") == false);
        CHECK(parseLine(call(*h.core, 7, "status")).at("result").at("held_buttons") == json::array());
        // 释放一个没按下的按钮仍然向设备发一份释放报告，且返回成功
        h.backend->clearCalls();
        CHECK(parseLine(call(*h.core, 8, "button_up", R"({"button":"left"})")).at("ok") == true);
        CHECK(h.backend->inputCallCount() == 1);
    }

    // ---- 键盘长按：报告由当前状态整体渲染 ----
    {
        Harness h;
        call(*h.core, 1, "arm");
        h.backend->clearCalls();
        call(*h.core, 2, "key_down", R"({"key":"A"})");
        call(*h.core, 3, "key_down", R"({"key":"b"})");  // 键名不区分大小写
        call(*h.core, 4, "key_down", R"({"key":"A"})");  // 重复按下不重复发报告
        std::vector<Call> keys = ofKind(h.backend->calls(), "key");
        CHECK(keys.size() == 2);
        CHECK(keys[0].a == 0 && keys[0].keys == usages({0x04}));
        CHECK(keys[1].a == 0 && keys[1].keys == usages({0x04, 0x05}));
        CHECK(parseLine(call(*h.core, 5, "status")).at("result").at("held_keys") == json({"A", "B"}));
        call(*h.core, 6, "key_up", R"({"key":"A"})");
        keys = ofKind(h.backend->calls(), "key");
        CHECK(keys.size() == 3 && keys[2].keys == usages({0x05}));
        // 修饰键占用修饰键字节，别名解析成规范名
        call(*h.core, 7, "key_down", R"({"key":"ctrl"})");
        call(*h.core, 8, "key_down", R"({"key":"RIGHTSHIFT"})");
        keys = ofKind(h.backend->calls(), "key");
        CHECK(keys.size() == 5);
        CHECK(keys[3].a == 0x01 && keys[4].a == 0x21);
        CHECK(parseLine(call(*h.core, 9, "status")).at("result").at("held_keys") ==
              json({"B", "LEFTCTRL", "RIGHTSHIFT"}));
        call(*h.core, 10, "key_up", R"({"key":"CTRL"})");
        keys = ofKind(h.backend->calls(), "key");
        CHECK(keys.size() == 6 && keys[5].a == 0x20);
        // 释放没按下的键也会把当前状态整体重发一遍，内容与上一份报告相同
        h.backend->clearCalls();
        CHECK(parseLine(call(*h.core, 11, "key_up", R"({"key":"F5"})")).at("ok") == true);
        CHECK(h.backend->inputCallCount() == 1);
    }

    // ---- 6 键上限 ----
    {
        Harness h;
        call(*h.core, 1, "arm");
        const char* const names[] = {"A", "B", "C", "D", "E", "F"};
        for (int i = 0; i < 6; ++i) {
            const std::string args = std::string(R"({"key":")") + names[i] + "\"}";
            CHECK(parseLine(call(*h.core, 10 + i, "key_down", args)).at("ok") == true);
        }
        h.backend->clearCalls();
        CHECK(errorCode(call(*h.core, 20, "key_down", R"({"key":"G"})")) == "ROLLOVER_FULL");
        CHECK(errorCode(call(*h.core, 21, "key_tap", R"({"key":"G"})")) == "ROLLOVER_FULL");
        // 已经按住的键不能再敲
        CHECK(errorCode(call(*h.core, 22, "key_tap", R"({"key":"A"})")) == "INVALID_STATE");
        CHECK(errorCode(call(*h.core, 23, "type_text", R"({"text":"abc"})")) == "INVALID_STATE");
        CHECK(h.backend->inputCallCount() == 0);
        // 修饰键不占 6 键数组
        CHECK(parseLine(call(*h.core, 24, "key_down", R"({"key":"ALT"})")).at("ok") == true);
    }

    // ---- 单键与组合键：先按修饰键、再按主键，逆序释放 ----
    {
        Harness h;
        call(*h.core, 1, "arm");
        h.backend->clearCalls();
        CHECK(parseLine(call(*h.core, 2, "key_tap", R"({"key":"enter"})")).at("ok") == true);
        std::vector<Call> keys = ofKind(h.backend->calls(), "key");
        CHECK(keys.size() == 2);
        CHECK(keys[0].a == 0 && keys[0].keys == usages({0x28}));
        CHECK(keys[1].a == 0 && keys[1].keys == usages({}));

        h.backend->clearCalls();
        CHECK(parseLine(call(*h.core, 3, "key_tap", R"({"key":"S","modifiers":["CTRL","SHIFT"]})")).at("ok") == true);
        keys = ofKind(h.backend->calls(), "key");
        CHECK(keys.size() == 6);
        CHECK(keys[0].a == 0x01 && keys[0].keys == usages({}));          // CTRL
        CHECK(keys[1].a == 0x03 && keys[1].keys == usages({}));          // CTRL+SHIFT
        CHECK(keys[2].a == 0x03 && keys[2].keys == usages({0x16}));      // + S
        CHECK(keys[3].a == 0x03 && keys[3].keys == usages({}));          // S 释放
        CHECK(keys[4].a == 0x01 && keys[4].keys == usages({}));          // SHIFT 释放
        CHECK(keys[5].a == 0 && keys[5].keys == usages({}));             // CTRL 释放
        CHECK(parseLine(call(*h.core, 4, "status")).at("result").at("held_keys") == json::array());

        // 调用方已经按住的修饰键不会被组合键释放
        call(*h.core, 5, "key_down", R"({"key":"CTRL"})");
        h.backend->clearCalls();
        CHECK(parseLine(call(*h.core, 6, "key_tap", R"({"key":"S","modifiers":["ctrl"]})")).at("ok") == true);
        keys = ofKind(h.backend->calls(), "key");
        CHECK(keys.size() == 2);
        CHECK(keys[0].a == 0x01 && keys[0].keys == usages({0x16}));
        CHECK(keys[1].a == 0x01 && keys[1].keys == usages({}));
        CHECK(parseLine(call(*h.core, 7, "status")).at("result").at("held_keys") == json({"LEFTCTRL"}));
        call(*h.core, 8, "key_up", R"({"key":"CTRL"})");

        // 重复的修饰键只按一次
        h.backend->clearCalls();
        CHECK(parseLine(call(*h.core, 9, "key_tap", R"({"key":"S","modifiers":["SHIFT","shift","LEFTSHIFT"]})"))
                  .at("ok") == true);
        keys = ofKind(h.backend->calls(), "key");
        CHECK(keys.size() == 4);
    }

    // ---- type_text ----
    {
        Harness h;
        call(*h.core, 1, "arm");
        h.backend->clearCalls();
        const json typed = parseLine(call(*h.core, 2, "type_text", R"({"text":"Hi!"})"));
        CHECK(typed.at("ok") == true && typed.at("result").at("typed") == 3);
        std::vector<Call> keys = ofKind(h.backend->calls(), "key");
        // H: Shift+h，i，!: Shift+1；每个字符一份按下报告、一份释放报告
        CHECK(keys.size() == 6);
        CHECK(keys[0].a == 0x02 && keys[0].keys == usages({0x0b}));
        CHECK(keys[1].a == 0 && keys[1].keys == usages({}));
        CHECK(keys[2].a == 0 && keys[2].keys == usages({0x0c}));
        CHECK(keys[3].a == 0 && keys[3].keys == usages({}));
        CHECK(keys[4].a == 0x02 && keys[4].keys == usages({0x1e}));
        CHECK(keys[5].a == 0 && keys[5].keys == usages({}));

        // 全部可打印 ASCII 加 \n、\t 都能映射
        h.backend->clearCalls();
        std::string ascii;
        for (int c = 0x20; c < 0x7f; ++c) {
            ascii.push_back(static_cast<char>(c));
        }
        const json all = parseLine(call(*h.core, 3, "type_text", "{\"text\":" + json(ascii).dump() + "}"));
        CHECK(all.at("ok") == true && all.at("result").at("typed") == 95);
        CHECK(ofKind(h.backend->calls(), "key").size() == 190);
        const json newline = parseLine(call(*h.core, 4, "type_text", R"({"text":"a\nb\tc"})"));
        CHECK(newline.at("ok") == true && newline.at("result").at("typed") == 5);

        // 被长按占用的键打不出对应的字符：整段拒绝，一个报告都不发
        call(*h.core, 5, "key_down", R"({"key":"E"})");
        h.backend->clearCalls();
        CHECK(parseLine(call(*h.core, 6, "type_text", R"({"text":"abc"})")).at("ok") == true);
        CHECK(errorCode(call(*h.core, 7, "type_text", R"({"text":"fed"})")) == "INVALID_STATE");
        CHECK(h.backend->inputCallCount() == 6);
    }

    // ---- release_all 与 disarm ----
    {
        Harness h;
        call(*h.core, 1, "arm");
        call(*h.core, 2, "key_down", R"({"key":"A"})");
        call(*h.core, 3, "key_down", R"({"key":"CTRL"})");
        call(*h.core, 4, "button_down", R"({"button":"middle"})");
        h.backend->clearCalls();
        CHECK(parseLine(call(*h.core, 5, "release_all")).at("result").at("released") == true);
        const std::vector<Call> calls = h.backend->calls();
        CHECK(calls.size() == 4);
        CHECK(calls[0].kind == "key" && calls[0].a == 0 && calls[0].keys == usages({}));
        CHECK(calls[1].kind == "button" && calls[1].b == 0);
        CHECK(calls[2].kind == "button" && calls[2].b == 0);
        CHECK(calls[3].kind == "button" && calls[3].b == 0);
        CHECK(parseLine(call(*h.core, 6, "status")).at("result").at("held_keys") == json::array());

        call(*h.core, 7, "button_down", R"({"button":"left"})");
        h.backend->clearCalls();
        const json disarm = parseLine(call(*h.core, 8, "disarm"));
        CHECK(disarm.at("result").at("armed") == false && disarm.at("result").at("released") == true);
        CHECK(ofKind(h.backend->calls(), "button").size() == 3);
        CHECK(errorCode(call(*h.core, 9, "click", R"({"button":"left"})")) == "NOT_ARMED");
        // 重新 arm 后恢复
        call(*h.core, 10, "arm");
        CHECK(parseLine(call(*h.core, 11, "click", R"({"button":"left"})")).at("ok") == true);
    }

    // ---- 看门狗：长按到期自动释放并发出事件 ----
    {
        BridgeConfig config = fastConfig();
        config.maxHoldMs = 20;
        Harness h(config);
        call(*h.core, 1, "arm");
        call(*h.core, 2, "key_down", R"({"key":"A"})");
        call(*h.core, 3, "key_down", R"({"key":"SHIFT"})");
        call(*h.core, 4, "button_down", R"({"button":"left"})");
        bool released = false;
        for (int i = 0; i < 100 && !released; ++i) {
            std::this_thread::sleep_for(std::chrono::milliseconds(10));
            released = parseLine(call(*h.core, 100 + i, "status")).at("result").at("held_keys") == json::array();
        }
        CHECK(released);
        const json status = parseLine(call(*h.core, 300, "status")).at("result");
        CHECK(status.at("held_keys") == json::array());
        CHECK(status.at("held_buttons") == json::array());
        CHECK(status.at("armed") == true);  // 到期释放不改变 arm 状态
        const std::vector<Call> keys = ofKind(h.backend->calls(), "key");
        CHECK(!keys.empty() && keys.back().a == 0 && keys.back().keys == usages({}));
        const std::vector<Call> buttons = ofKind(h.backend->calls(), "button");
        CHECK(buttons.size() == 5);  // 连接时的 3 个中性释放 + 按下 + 到期释放
        CHECK(buttons[3].a == 1 && buttons[3].b == 1);
        CHECK(buttons[4].a == 1 && buttons[4].b == 0);
        std::vector<std::string> events;
        for (int i = 0; i < 50 && events.empty(); ++i) {
            std::this_thread::sleep_for(std::chrono::milliseconds(10));
            events = h.collectedEvents();
        }
        CHECK(!events.empty());
        bool sawKey = false;
        bool sawButton = false;
        for (const std::string& line : events) {
            const json event = parseLine(line);
            CHECK(event.at("event") == "hold_expired");
            for (const json& key : event.at("keys")) {
                sawKey = sawKey || key == "A";
            }
            for (const json& button : event.at("buttons")) {
                sawButton = sawButton || button == "left";
            }
        }
        CHECK(sawKey);
        CHECK(sawButton);
    }

    // ---- 驱动错误：解除 arm、释放并立即重连 ----
    {
        Harness h;
        call(*h.core, 1, "arm");
        h.backend->failOnCall = h.backend->inputCallCount() + 2;  // 点击的“释放”那一次失败
        const json body = parseLine(call(*h.core, 2, "click", R"({"button":"left"})"));
        CHECK(body.at("ok") == false && body.at("error").at("code") == "DRIVER_ERROR");
        CHECK(body.at("error").at("data").at("released") == true);
        const json status = parseLine(call(*h.core, 3, "status")).at("result");
        CHECK(status.at("armed") == false);
        CHECK(status.at("connected") == true);
        CHECK(status.at("held_keys") == json::array());
    }

    // ---- 驱动消失：arm 状态下的输入返回 DRIVER_UNAVAILABLE 并重连 ----
    {
        Harness h;
        call(*h.core, 1, "arm");
        h.backend->dropDevice();
        CHECK(errorCode(call(*h.core, 2, "move_relative", R"({"dx":1,"dy":1})")) == "DRIVER_UNAVAILABLE");
        const json status = parseLine(call(*h.core, 3, "status")).at("result");
        CHECK(status.at("armed") == false);
        CHECK(status.at("connected") == true);
    }

    // ---- 打字中途失败：带上已打出的字符数，之后没有遗留的按下状态 ----
    {
        Harness h;
        call(*h.core, 1, "arm");
        h.backend->failOnCall = h.backend->inputCallCount() + 3;  // 第 2 个字符按下时失败
        const json body = parseLine(call(*h.core, 2, "type_text", R"({"text":"abcd"})"));
        CHECK(body.at("error").at("code") == "DRIVER_ERROR");
        CHECK(body.at("error").at("data").at("typed") == 1);
        CHECK(body.at("error").at("data").at("released") == true);
        CHECK(parseLine(call(*h.core, 3, "status")).at("result").at("held_keys") == json::array());
    }

    // ---- 对端断开：不开始新动作；打字中途停止并释放 ----
    {
        bool gone = false;
        Harness h(fastConfig(), [&gone] { return gone; });
        call(*h.core, 1, "arm");
        h.backend->clearCalls();
        gone = true;
        CHECK(errorCode(call(*h.core, 2, "click", R"({"button":"left"})")) == "ABORTED");
        CHECK(h.backend->inputCallCount() == 0);
    }
    {
        bool gone = false;
        Harness h(fastConfig(), [&gone] { return gone; });
        call(*h.core, 1, "arm");
        const int before = h.backend->inputCallCount();
        h.backend->onInputCall = [&](int count) {
            if (count == before + 2) {
                gone = true;  // 第 1 个字符释放之后断开
            }
        };
        const json body = parseLine(call(*h.core, 2, "type_text", R"({"text":"abcd"})"));
        CHECK(body.at("error").at("code") == "ABORTED");
        CHECK(body.at("error").at("data").at("typed") == 1);
        CHECK(body.at("error").at("data").at("released") == true);
    }

    // ---- 闭环移动超时：解除 arm 并重连，不点击 ----
    {
        BridgeConfig config = fastConfig();
        config.moveToEnabled = true;
        config.moveTimeoutMs = 30;
        Harness h(config);
        h.backend->moveBehaviour = MoveBehaviour::NeverReach;
        call(*h.core, 1, "arm");
        const auto start = std::chrono::steady_clock::now();
        const json body = parseLine(call(*h.core, 2, "move_to", R"({"x":500,"y":500})"));
        const auto elapsed = std::chrono::steady_clock::now() - start;
        CHECK(body.at("error").at("code") == "ACTION_TIMEOUT");
        CHECK(elapsed < std::chrono::seconds(2));
        CHECK(body.at("error").at("data").at("released") == true);
        const json status = parseLine(call(*h.core, 3, "status")).at("result");
        CHECK(status.at("armed") == false && status.at("connected") == true);
        CHECK(errorCode(call(*h.core, 4, "move_to", R"({"x":5,"y":5})")) == "NOT_ARMED");
        call(*h.core, 5, "arm");
        h.backend->clearCalls();
        CHECK(errorCode(call(*h.core, 6, "click", R"({"button":"left","x":500,"y":500})")) == "ACTION_TIMEOUT");
        CHECK(!hasCall(h.backend->calls(), "button", 1));
    }

    // ---- 设备调用卡死：标记 fatal，由进程退出收尾 ----
    {
        BridgeConfig config = fastConfig();
        config.moveToEnabled = true;
        config.moveTimeoutMs = 20;
        Harness h(config);
        h.backend->moveBehaviour = MoveBehaviour::Hang;
        call(*h.core, 1, "arm");
        const json body = parseLine(call(*h.core, 2, "move_to", R"({"x":500,"y":500})"));
        CHECK(body.at("error").at("code") == "ACTION_TIMEOUT");
        CHECK(body.at("error").at("data").at("stuck") == true);
        CHECK(body.at("error").at("data").at("released") == false);
        CHECK(h.core->fatal() == true);
        CHECK(h.core->shutdown() == false);
        h.backend->releaseHang();  // 放开卡住的线程，让测试进程可以干净结束
    }

    // ---- shutdown ----
    {
        Harness h;
        call(*h.core, 1, "arm");
        call(*h.core, 2, "key_down", R"({"key":"A"})");
        h.backend->clearCalls();
        const json body = parseLine(call(*h.core, 3, "shutdown"));
        CHECK(body.at("ok") == true && body.at("result").at("released") == true);
        CHECK(h.core->shuttingDown() == true);
        const std::vector<Call> calls = h.backend->calls();
        CHECK(calls.size() == 5);  // 空键盘报告 + 三个鼠标键释放 + disconnect
        CHECK(calls.front().kind == "key" && calls.front().keys == usages({}));
        CHECK(calls.back().kind == "disconnect");
        CHECK(errorCode(call(*h.core, 4, "arm")) == "SHUTTING_DOWN");
        CHECK(errorCode(call(*h.core, 5, "click", R"({"button":"left"})")) == "SHUTTING_DOWN");
        CHECK(parseLine(call(*h.core, 6, "ping")).at("ok") == true);
        CHECK(h.core->shutdown() == true);  // 幂等
    }

    // ---- 配置硬上限 ----
    {
        using hidbridge::BridgeConfig;
        using hidbridge::validateConfig;
        BridgeConfig config;
        CHECK(validateConfig(config).empty());
        config.maxTextLength = hidbridge::kHardMaxTextLength + 1;
        CHECK(!validateConfig(config).empty());
        config = BridgeConfig{};
        config.maxHoldMs = 0;
        CHECK(!validateConfig(config).empty());
        config = BridgeConfig{};
        config.pressDelayMs = 5000;
        CHECK(!validateConfig(config).empty());
        config = BridgeConfig{};
        config.pressDelayMs = config.maxHoldMs;  // 按下时长必须短于最长保持时间
        CHECK(!validateConfig(config).empty());
        config = BridgeConfig{};
        config.moveTimeoutMs = 5;
        CHECK(!validateConfig(config).empty());
        bool threw = false;
        try {
            BridgeCore core(std::make_shared<FakeBackend>(), config, nullptr, nullptr);
        } catch (const std::invalid_argument&) {
            threw = true;
        }
        CHECK(threw);
    }
}

}  // namespace testsuite
