#pragma once

#include <cstdint>
#include <optional>
#include <string>
#include <vector>

namespace hidbridge {

// 一行请求的字节上限（JSON 转义之后，不含换行符）。
constexpr std::size_t kMaxLineBytes = 4096;
// 鼠标相对位移的单报告上限，来自上游 Mouse::MAX_ABSOLUTE_SPEED 和描述符的取值范围。
constexpr int kMaxRelativeDelta = 127;

// 协议层完成结构校验后的请求。每个 op 只使用自己声明的字段，字段表见 protocol.cpp。
struct Request {
    std::int64_t id = 0;
    std::string op;
    std::optional<std::int32_t> dx, dy, x, y, deltaX, deltaY;
    std::optional<std::string> button, key, text, context;
    std::vector<std::string> modifiers;
};

struct ParseResult {
    bool ok = false;
    // 请求里读不出合法 id 时为 false，此时响应里的 id 写 null。
    bool hasId = false;
    std::int64_t id = 0;
    Request request;
    std::string code;  // MALFORMED_REQUEST / INVALID_ARGUMENT / UNKNOWN_OP
    std::string message;
};

// 解析一行请求：JSON 语法、顶层结构、op 是否存在、args 的字段名与类型。不检查取值范围，
// 取值范围由 bridge_core 按配置校验。
ParseResult parseRequestLine(const std::string& line);

// 协议层错误的完整响应行（不含换行）。id 为 nullopt 时写出 "id": null。
std::string formatErrorLine(const std::optional<std::int64_t>& id, const std::string& code,
                            const std::string& message);

}  // namespace hidbridge
