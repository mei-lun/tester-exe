#include "test_util.h"

#include <string>

#include "protocol.h"

namespace {

using hidbridge::ParseResult;
using hidbridge::parseRequestLine;

// 协议层拒绝：ok 为 false 且 code 等于预期值。
bool rejected(const std::string& line, const char* code) {
    const ParseResult result = parseRequestLine(line);
    return !result.ok && result.code == code;
}

}  // namespace

namespace testsuite {

void testProtocol() {
    using hidbridge::formatErrorLine;

    // ---- 合法请求 ----
    const ParseResult ok = parseRequestLine(
        R"({"id":42,"op":"click","args":{"button":"left","x":10,"y":20}})");
    CHECK(ok.ok);
    CHECK(ok.hasId);
    CHECK(ok.id == 42);
    CHECK(ok.request.op == "click");
    CHECK(ok.request.button && *ok.request.button == "left");
    CHECK(ok.request.x && *ok.request.x == 10);
    CHECK(ok.request.y && *ok.request.y == 20);

    // 键序无关，负数和 0 都是合法 id
    const ParseResult reordered = parseRequestLine(R"({"args":{},"op":"ping","id":0})");
    CHECK(reordered.ok && reordered.id == 0);
    const ParseResult negative = parseRequestLine(R"({"id":-7,"op":"ping","args":{}})");
    CHECK(negative.ok && negative.id == -7);

    // 全部白名单命令都在协议层登记
    const char* const ops[] = {"ping",    "status",   "arm",         "disarm",     "release_all", "shutdown",
                               "move_relative",     "move_to",     "click",      "button_down", "button_up",
                               "scroll",  "key_tap",  "key_down",    "key_up",     "type_text"};
    for (const char* op : ops) {
        const std::string args = std::string("move_relative") == op      ? R"({"dx":1,"dy":2})"
                                 : std::string("move_to") == op          ? R"({"x":1,"y":2})"
                                 : std::string("click") == op           ? R"({"button":"left"})"
                                 : std::string("button_down") == op     ? R"({"button":"left"})"
                                 : std::string("button_up") == op       ? R"({"button":"left"})"
                                 : std::string("scroll") == op          ? R"({"delta_x":0,"delta_y":1})"
                                 : std::string("key_tap") == op         ? R"({"key":"A","modifiers":["CTRL"]})"
                                 : std::string("key_down") == op        ? R"({"key":"A"})"
                                 : std::string("key_up") == op          ? R"({"key":"A"})"
                                 : std::string("type_text") == op       ? R"({"text":"hi"})"
                                                                      : "{}";
        const ParseResult result =
            parseRequestLine(std::string("{\"id\":1,\"op\":\"") + op + "\",\"args\":" + args + "}");
        CHECK(result.ok);
    }
    const ParseResult tap = parseRequestLine(R"({"id":1,"op":"key_tap","args":{"key":"A","modifiers":["CTRL","SHIFT"]}})");
    CHECK(tap.ok && tap.request.modifiers.size() == 2 && tap.request.modifiers[1] == "SHIFT");
    const ParseResult arm = parseRequestLine(R"({"id":1,"op":"arm","args":{"context":"run-17"}})");
    CHECK(arm.ok && arm.request.context && *arm.request.context == "run-17");

    // ---- 顶层结构：读不出 id 时 hasId 为 false ----
    struct Case {
        const char* line;
        const char* code;
        bool hasId;
    };
    const Case cases[] = {
        {R"({"op":"ping","args":{}})", "MALFORMED_REQUEST", false},                 // 缺 id
        {R"({"id":1,"args":{}})", "MALFORMED_REQUEST", false},                       // 缺 op
        {R"({"id":1,"op":"ping"})", "MALFORMED_REQUEST", false},                     // 缺 args
        {R"({"id":1,"op":"ping","args":{},"extra":1})", "MALFORMED_REQUEST", false}, // 顶层未知字段
        {R"({"id":1.5,"op":"ping","args":{}})", "MALFORMED_REQUEST", false},         // id 必须是整数
        {R"({"id":"1","op":"ping","args":{}})", "MALFORMED_REQUEST", false},
        {R"({"id":true,"op":"ping","args":{}})", "MALFORMED_REQUEST", false},
        {R"({"id":null,"op":"ping","args":{}})", "MALFORMED_REQUEST", false},
        {R"({"id":1.0,"op":"ping","args":{}})", "MALFORMED_REQUEST", false},
        {R"({"id":9223372036854775808,"op":"ping","args":{}})", "MALFORMED_REQUEST", false}, // 溢出
        {R"({"id":1,"op":"","args":{}})", "MALFORMED_REQUEST", true},                 // op 不能为空
        {R"({"id":1,"op":5,"args":{}})", "MALFORMED_REQUEST", true},
        {R"({"id":1,"op":"ping","args":[]})", "MALFORMED_REQUEST", true},             // args 必须是对象
        {R"({"id":1,"op":"ping","args":null})", "MALFORMED_REQUEST", true},
        {R"([1,2])", "MALFORMED_REQUEST", false},                                    // 顶层必须是对象
        {R"("ping")", "MALFORMED_REQUEST", false},
        {R"(null)", "MALFORMED_REQUEST", false},
        {"", "MALFORMED_REQUEST", false},
        {R"({"id":1,"op":"ping","args":{}} trailing)", "MALFORMED_REQUEST", false},  // 尾随内容
        {"{not json", "MALFORMED_REQUEST", false},
        {R"({"id":1,"id":2,"op":"ping","args":{}})", "MALFORMED_REQUEST", false},     // 顶层重复键
        {R"({"id":1,"op":"click","args":{"button":"left","button":"right"}})", "MALFORMED_REQUEST", false},
        {R"({"id":1,"op":"ping","args":{"a":{"b":{"c":{"d":{"e":1}}}}}})", "MALFORMED_REQUEST", false}, // 嵌套过深
        {"{\"id\":1,\"op\":\"type_text\",\"args\":{\"text\":\"\xff\"}}", "MALFORMED_REQUEST", false},      // 非法 UTF-8
        {R"({"id":1,"op":"ping","args":{"x":1}})", "INVALID_ARGUMENT", true},          // 字段不属于本命令
        {R"({"id":1,"op":"click","args":{}})", "INVALID_ARGUMENT", true},              // 缺必填字段
        {R"({"id":1,"op":"move_relative","args":{"dx":1}})", "INVALID_ARGUMENT", true},
        {R"({"id":1,"op":"move_relative","args":{"dx":"1","dy":2}})", "INVALID_ARGUMENT", true},
        {R"({"id":1,"op":"move_relative","args":{"dx":1.5,"dy":2}})", "INVALID_ARGUMENT", true},
        {R"({"id":1,"op":"move_relative","args":{"dx":2147483648,"dy":2}})", "INVALID_ARGUMENT", true},
        {R"({"id":1,"op":"click","args":{"button":7}})", "INVALID_ARGUMENT", true},
        {R"({"id":1,"op":"key_tap","args":{"key":"A","modifiers":"CTRL"}})", "INVALID_ARGUMENT", true},
        {R"({"id":1,"op":"key_tap","args":{"key":"A","modifiers":[1]}})", "INVALID_ARGUMENT", true},
        {R"({"id":1,"op":"type_text","args":{"text":"abc","extra":1}})", "INVALID_ARGUMENT", true},
        {R"({"id":1,"op":"PING","args":{}})", "UNKNOWN_OP", true},                    // op 区分大小写
        {R"({"id":1,"op":"send_report","args":{}})", "UNKNOWN_OP", true},
        {R"({"id":1,"op":"exec","args":{"cmd":"calc"}})", "UNKNOWN_OP", true},         // 任意命令都不在白名单
    };
    for (const Case& item : cases) {
        const ParseResult result = parseRequestLine(item.line);
        CHECK(!result.ok);
        CHECK(result.code == item.code);
        CHECK(result.hasId == item.hasId);
        if (item.hasId) {
            CHECK(result.id == 1);
        }
    }

    // ---- 错误响应的序列化 ----
    const std::string withId = formatErrorLine(std::optional<std::int64_t>(42), "INVALID_ARGUMENT", "bad");
    const testutil::json idBody = testutil::parseLine(withId);
    CHECK(idBody.at("id") == 42);
    CHECK(idBody.at("ok") == false);
    CHECK(idBody.at("error").at("code") == "INVALID_ARGUMENT");
    const testutil::json nullBody = testutil::parseLine(formatErrorLine(std::nullopt, "MALFORMED_REQUEST", "bad"));
    CHECK(nullBody.at("id").is_null());
    CHECK(nullBody.at("error").at("code") == "MALFORMED_REQUEST");
}

}  // namespace testsuite
