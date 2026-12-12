#pragma once

#include <cstdint>
#include <cstdio>
#include <functional>
#include <string>

#include <nlohmann/json.hpp>

#include "bridge_core.h"
#include "protocol.h"

// 极简测试工具：CHECK 统计失败数，任何一个失败都会让测试进程以非零码退出。
namespace testutil {

struct Totals {
    int checks = 0;
    int failures = 0;
};

inline Totals& totals() {
    static Totals value;
    return value;
}

// 断言表达式在 lambda 里求值：里面的 .at() 之类抛异常时记为一次失败，而不是让整个测试进程终止。
inline void check(const std::function<bool()>& expression, const char* text, const char* file, int line) {
    ++totals().checks;
    try {
        if (!expression()) {
            ++totals().failures;
            std::fprintf(stderr, "FAIL %s:%d: %s\n", file, line, text);
        }
    } catch (const std::exception& e) {
        ++totals().failures;
        std::fprintf(stderr, "FAIL %s:%d: %s (threw: %s)\n", file, line, text, e.what());
    }
}

}  // namespace testutil

#define CHECK(condition) ::testutil::check([&] { return static_cast<bool>(condition); }, #condition, __FILE__, __LINE__)

namespace testsuite {
void testProtocol();
void testCore();
void testSession();
void testSendInputBackend();
void testHidDriverBackend();
}

namespace testutil {

using json = nlohmann::json;

// 组一行请求并交给核心处理，返回响应行。
inline std::string call(hidbridge::BridgeCore& core, std::int64_t id, const std::string& op,
                        const std::string& args = "{}") {
    const hidbridge::ParseResult parsed =
        hidbridge::parseRequestLine("{\"id\":" + std::to_string(id) + ",\"op\":\"" + op + "\",\"args\":" + args + "}");
    if (!parsed.ok) {
        return "request rejected by the protocol layer: " + parsed.code;
    }
    return core.handle(parsed.request);
}

inline json parseLine(const std::string& line) {
    return json::parse(line);
}

// 响应行里 error.code 的值；成功响应返回空串。
inline std::string errorCode(const std::string& responseLine) {
    const json response = parseLine(responseLine);
    return response.value("ok", false) ? std::string() : response.at("error").at("code").get<std::string>();
}

}  // namespace testutil
