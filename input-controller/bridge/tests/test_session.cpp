#include "test_util.h"

#include <chrono>
#include <cstddef>
#include <functional>
#include <memory>
#include <string>
#include <thread>
#include <vector>

#include "fake_backend.h"
#include "session.h"

namespace {

using fake::Call;
using fake::FakeBackend;
using fake::MoveBehaviour;
using hidbridge::BridgeConfig;
using hidbridge::BridgeSession;
using hidbridge::LineIo;
using hidbridge::LineStatus;
using testutil::json;
using testutil::parseLine;

BridgeConfig fastConfig() {
    BridgeConfig config;
    config.pressDelayMs = 0;
    config.typeCharDelayMs = 0;
    config.watchdogTickMs = 1;
    config.moveTimeoutMs = 30;
    return config;
}

// 内存里的行读写：输入是一段预先写好的字节流，输出按行收集。
class MemoryIo final : public LineIo {
public:
    explicit MemoryIo(std::string input) : input_(std::move(input)) {}

    LineStatus readLine(std::string& line, std::size_t maxBytes) override {
        // 每次读之前给测试一个等待的机会，例如等看门狗触发。
        if (onRead) {
            onRead(readIndex_++);
        }
        line.clear();
        bool overLimit = false;
        while (position_ < input_.size()) {
            const char ch = input_[position_++];
            if (ch == '\n') {
                return overLimit ? LineStatus::TooLong : LineStatus::Ok;
            }
            if (line.size() < maxBytes) {
                line.push_back(ch);
            } else {
                overLimit = true;
            }
        }
        return LineStatus::Eof;
    }

    void writeLine(const std::string& line) override { output.push_back(line); }

    std::function<void(std::size_t)> onRead;
    std::vector<std::string> output;

private:
    std::string input_;
    std::size_t position_ = 0;
    std::size_t readIndex_ = 0;
};

struct Run {
    MemoryIo io;
    std::shared_ptr<FakeBackend> backend = std::make_shared<FakeBackend>();
    std::unique_ptr<BridgeSession> session;
    int exitCode = -1;

    explicit Run(const std::string& input, BridgeConfig config = fastConfig()) : io(input) {
        session = std::make_unique<BridgeSession>(io, backend, config, nullptr);
    }

    ~Run() { session.reset(); }
};

// 去掉 output 里的 ready 事件和 hold_expired 事件，只留响应。
std::vector<json> responses(const Run& run) {
    std::vector<json> result;
    for (const std::string& line : run.io.output) {
        const json value = parseLine(line);
        if (!value.contains("event")) {
            result.push_back(value);
        }
    }
    return result;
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

}  // namespace

namespace testsuite {

void testSession() {
    // ---- 先发 ready，再逐行响应，id 一一对应 ----
    {
        Run run("{\"id\":1,\"op\":\"ping\",\"args\":{}}\n"
                "{\"id\":2,\"op\":\"status\",\"args\":{}}\r\n"  // 容忍 CRLF
                "{\"id\":3,\"op\":\"shutdown\",\"args\":{}}\n"
                "{\"id\":4,\"op\":\"ping\",\"args\":{}}\n");     // shutdown 之后不再处理
        run.exitCode = run.session->run();
        CHECK(run.exitCode == 0);
        CHECK(!run.io.output.empty());
        const json ready = parseLine(run.io.output.front());
        CHECK(ready.at("event") == "ready");
        CHECK(ready.at("driver_connected") == false);
        const std::vector<json> replies = responses(run);
        CHECK(replies.size() == 3);
        CHECK(replies[0].at("id") == 1 && replies[0].at("ok") == true);
        CHECK(replies[1].at("id") == 2 && replies[1].at("ok") == true);
        CHECK(replies[2].at("id") == 3 && replies[2].at("ok") == true);
        CHECK(ofKind(run.backend->calls(), "disconnect").size() == 1);
    }

    // ---- 协议层错误：能读出 id 就回显，读不出就写 null；会话继续 ----
    {
        Run run("{\"id\":7,\"op\":\"nope\",\"args\":{}}\n"
                "{not json\n"
                "\n"
                "{\"id\":8,\"op\":\"ping\",\"args\":{}}\n");
        run.exitCode = run.session->run();
        CHECK(run.exitCode == 0);
        const std::vector<json> replies = responses(run);
        CHECK(replies.size() == 4);
        CHECK(replies[0].at("id") == 7 && replies[0].at("error").at("code") == "UNKNOWN_OP");
        CHECK(replies[1].at("id").is_null() && replies[1].at("error").at("code") == "MALFORMED_REQUEST");
        CHECK(replies[2].at("id").is_null() && replies[2].at("error").at("code") == "MALFORMED_REQUEST");
        CHECK(replies[3].at("id") == 8 && replies[3].at("ok") == true);
    }

    // ---- 超长行被拒绝，后续请求照常处理 ----
    {
        Run run("{\"id\":1,\"op\":\"type_text\",\"args\":{\"text\":\"" + std::string(5000, 'a') + "\"}}\n"
                "{\"id\":2,\"op\":\"ping\",\"args\":{}}\n");
        run.exitCode = run.session->run();
        CHECK(run.exitCode == 0);
        const std::vector<json> replies = responses(run);
        CHECK(replies.size() == 2);
        CHECK(replies[0].at("id").is_null() && replies[0].at("error").at("code") == "LINE_TOO_LONG");
        CHECK(replies[1].at("id") == 2 && replies[1].at("ok") == true);
    }

    // ---- stdin 关闭：释放全部输入后退出 ----
    {
        Run run("{\"id\":1,\"op\":\"arm\",\"args\":{}}\n"
                "{\"id\":2,\"op\":\"key_down\",\"args\":{\"key\":\"A\"}}\n"
                "{\"id\":3,\"op\":\"button_down\",\"args\":{\"button\":\"left\"}}\n");
        run.exitCode = run.session->run();
        CHECK(run.exitCode == 0);
        const std::vector<Call> keys = ofKind(run.backend->calls(), "key");
        // 连接时的中性报告、A 按下、EOF 后的空报告
        CHECK(keys.size() == 3);
        CHECK(keys[2].a == 0 && keys[2].keys == std::vector<std::uint8_t>(6, 0));
        const std::vector<Call> buttons = ofKind(run.backend->calls(), "button");
        // 连接时的 3 个中性释放、按下，然后 EOF 后 release_all 的 3 个释放
        CHECK(buttons.size() == 7);
        CHECK(buttons[3].b == 1);
        CHECK(buttons[4].a == 1 && buttons[4].b == 0);
        CHECK(buttons[5].b == 0 && buttons[6].b == 0);
        CHECK(run.backend->connected() == false);
        const std::vector<json> replies = responses(run);
        CHECK(replies.size() == 3 && replies[2].at("id") == 3 && replies[2].at("ok") == true);
    }

    // ---- 空输入：只有 ready，然后正常退出 ----
    {
        Run run("");
        run.exitCode = run.session->run();
        CHECK(run.exitCode == 0);
        CHECK(run.io.output.size() == 1);
        CHECK(parseLine(run.io.output.front()).at("event") == "ready");
    }

    // ---- 看门狗事件通过同一个写出口输出 ----
    {
        BridgeConfig config = fastConfig();
        config.maxHoldMs = 20;
        Run run("{\"id\":1,\"op\":\"arm\",\"args\":{}}\n"
                "{\"id\":2,\"op\":\"key_down\",\"args\":{\"key\":\"A\"}}\n"
                "{\"id\":3,\"op\":\"status\",\"args\":{}}\n",
               config);
        run.io.onRead = [](std::size_t index) {
            if (index == std::size_t{3}) {  // 读到末尾、遇到 EOF 之前等一会儿
                std::this_thread::sleep_for(std::chrono::milliseconds(150));
            }
        };
        run.exitCode = run.session->run();
        CHECK(run.exitCode == 0);
        bool sawEvent = false;
        for (const std::string& line : run.io.output) {
            const json value = parseLine(line);
            if (value.value("event", "") == "hold_expired") {
                sawEvent = true;
                CHECK(value.at("keys") == json({"A"}));
            }
        }
        CHECK(sawEvent);
    }

    // ---- 设备调用卡死：写出响应后以 fatal 退出码结束 ----
    {
        BridgeConfig config = fastConfig();
        config.moveToEnabled = true;
        config.moveTimeoutMs = 20;
        Run run("{\"id\":1,\"op\":\"arm\",\"args\":{}}\n"
                "{\"id\":2,\"op\":\"move_to\",\"args\":{\"x\":500,\"y\":500}}\n"
                "{\"id\":3,\"op\":\"ping\",\"args\":{}}\n",
               config);
        run.backend->moveBehaviour = MoveBehaviour::Hang;
        run.exitCode = run.session->run();
        CHECK(run.exitCode == BridgeSession::kExitFatal);
        const std::vector<json> replies = responses(run);
        CHECK(replies.size() == 2);
        CHECK(replies[1].at("error").at("data").at("stuck") == true);
        run.backend->releaseHang();
    }
}

}  // namespace testsuite
