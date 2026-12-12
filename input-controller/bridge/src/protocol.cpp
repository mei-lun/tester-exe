#include "protocol.h"

#include <cstddef>
#include <limits>
#include <set>
#include <string_view>
#include <utility>
#include <vector>

#include <nlohmann/json.hpp>

namespace hidbridge {
namespace {

using json = nlohmann::json;

// 协议只用到顶层对象、args 对象和 modifiers 数组，正常请求的嵌套深度不会超过 3。
constexpr int kMaxDepth = 4;
constexpr std::size_t kMaxNameLength = 32;
constexpr std::size_t kMaxContextLength = 128;
constexpr std::size_t kMaxModifiers = 8;
// type_text 在结构层的字节上限，等于 bridge_core 的硬上限 kHardMaxTextLength。
constexpr std::size_t kMaxTextBytes = 256;

// 解析回调里抛出，用来中止 nlohmann 的解析。
struct RequestFormatError {};

// 解析回调：拒绝重复键并限制嵌套深度。默认的 parse 会悄悄保留重复键的最后一个，
// 这里让同一字节流不可能被两端解析成不同的请求。
bool parseCallback(int depth, json::parse_event_t event, json& parsed,
                   std::vector<std::set<std::string>>& keys) {
    switch (event) {
        case json::parse_event_t::object_start:
            if (depth >= kMaxDepth) {
                throw RequestFormatError{};
            }
            keys.emplace_back();
            break;
        case json::parse_event_t::key:
            if (!keys.back().insert(parsed.get<std::string>()).second) {
                throw RequestFormatError{};
            }
            break;
        case json::parse_event_t::object_end:
            keys.pop_back();
            break;
        case json::parse_event_t::array_start:
            if (depth >= kMaxDepth) {
                throw RequestFormatError{};
            }
            break;
        default:
            break;
    }
    return true;
}

ParseResult rejected(std::int64_t id, const char* code, std::string message) {
    ParseResult result;
    result.hasId = true;
    result.id = id;
    result.code = code;
    result.message = std::move(message);
    return result;
}

ParseResult malformed(std::string message) {
    ParseResult result;
    result.code = "MALFORMED_REQUEST";
    result.message = std::move(message);
    return result;
}

bool getInt64(const json& value, std::int64_t& out) {
    // is_number_integer 对浮点（包括 1.0 和溢出成浮点的大整数）为 false。
    if (!value.is_number_integer()) {
        return false;
    }
    if (value.is_number_unsigned()) {
        const std::uint64_t raw = value.get<std::uint64_t>();
        if (raw > static_cast<std::uint64_t>(std::numeric_limits<std::int64_t>::max())) {
            return false;
        }
        out = static_cast<std::int64_t>(raw);
        return true;
    }
    out = value.get<std::int64_t>();
    return true;
}

bool getInt32(const json& value, std::int32_t& out) {
    std::int64_t raw = 0;
    if (!getInt64(value, raw) || raw < std::numeric_limits<std::int32_t>::min() ||
        raw > std::numeric_limits<std::int32_t>::max()) {
        return false;
    }
    out = static_cast<std::int32_t>(raw);
    return true;
}

bool getString(const json& value, std::size_t maxLength, std::string& out) {
    if (!value.is_string()) {
        return false;
    }
    const std::string& text = value.get_ref<const std::string&>();
    if (text.size() > maxLength || text.find('\0') != std::string::npos) {
        return false;
    }
    out = text;
    return true;
}

enum class ArgType { Integer, String, StringArray };

struct ArgSpec {
    std::string_view name;
    ArgType type;
    bool required;
};

// 命令白名单与各命令允许的字段。协议不接收任意报告字节、设备路径或本表之外的任何参数。
// 所有字段统一放在 args 里；不属于本表的字段一律视为错误，不执行操作。
bool lookupOp(std::string_view op, std::vector<ArgSpec>& specs) {
    const ArgSpec button{"button", ArgType::String, true};
    const ArgSpec key{"key", ArgType::String, true};
    const ArgSpec positionX{"x", ArgType::Integer, false};
    const ArgSpec positionY{"y", ArgType::Integer, false};
    if (op == "ping" || op == "status" || op == "disarm" || op == "release_all" || op == "shutdown") {
        return true;
    }
    if (op == "arm") {
        specs.push_back({"context", ArgType::String, false});
        return true;
    }
    if (op == "move_relative") {
        specs.push_back({"dx", ArgType::Integer, true});
        specs.push_back({"dy", ArgType::Integer, true});
        return true;
    }
    if (op == "move_to") {
        specs.push_back(positionX);
        specs.push_back(positionY);
        return true;
    }
    if (op == "click") {
        specs.push_back(button);
        specs.push_back(positionX);
        specs.push_back(positionY);
        return true;
    }
    if (op == "button_down" || op == "button_up") {
        specs.push_back(button);
        return true;
    }
    if (op == "scroll") {
        specs.push_back({"delta_x", ArgType::Integer, true});
        specs.push_back({"delta_y", ArgType::Integer, true});
        return true;
    }
    if (op == "key_tap") {
        specs.push_back(key);
        specs.push_back({"modifiers", ArgType::StringArray, false});
        return true;
    }
    if (op == "key_down" || op == "key_up") {
        specs.push_back(key);
        return true;
    }
    if (op == "type_text") {
        // 结构层的长度上限只是防线；实际限额由配置决定，且不会高于它。
        specs.push_back({"text", ArgType::String, true});
        return true;
    }
    return false;
}

}  // namespace

ParseResult parseRequestLine(const std::string& line) {
    json root;
    try {
        std::vector<std::set<std::string>> keys;
        root = json::parse(line, [&keys](int depth, json::parse_event_t event, json& parsed) {
            return parseCallback(depth, event, parsed, keys);
        });
    } catch (const RequestFormatError&) {
        return malformed("request has duplicate keys or nests too deeply");
    } catch (const json::exception& e) {
        // nlohmann 的消息末尾会带上最近读到的原始内容；协议错误里不回显请求内容。
        std::string what = e.what();
        const std::size_t lastRead = what.find("; last read");
        if (lastRead != std::string::npos) {
            what.resize(lastRead);
        }
        return malformed("invalid JSON: " + what);
    }

    if (!root.is_object()) {
        return malformed("request must be a JSON object");
    }
    for (auto it = root.begin(); it != root.end(); ++it) {
        if (it.key() != "id" && it.key() != "op" && it.key() != "args") {
            return malformed("unknown top-level field: " + it.key());
        }
    }
    const auto idField = root.find("id");
    const auto opField = root.find("op");
    const auto argsField = root.find("args");
    if (idField == root.end() || opField == root.end() || argsField == root.end()) {
        return malformed("request must contain id, op and args");
    }

    ParseResult result;
    if (!getInt64(*idField, result.id)) {
        return malformed("id must be an integer");
    }
    result.hasId = true;
    if (!opField->is_string() || opField->get_ref<const std::string&>().empty()) {
        return rejected(result.id, "MALFORMED_REQUEST", "op must be a non-empty string");
    }
    if (!argsField->is_object()) {
        return rejected(result.id, "MALFORMED_REQUEST", "args must be a JSON object");
    }
    const std::string op = opField->get<std::string>();
    if (op.size() > kMaxNameLength) {
        return rejected(result.id, "UNKNOWN_OP", "op is not in the command whitelist");
    }

    std::vector<ArgSpec> specs;
    if (!lookupOp(op, specs)) {
        return rejected(result.id, "UNKNOWN_OP", "op is not in the command whitelist");
    }

    Request& request = result.request;
    request.id = result.id;
    request.op = op;
    std::set<std::string_view> seen;
    for (auto it = argsField->begin(); it != argsField->end(); ++it) {
        const std::string& name = it.key();
        std::string_view fieldName;
        ArgType type = ArgType::Integer;
        bool found = false;
        for (const ArgSpec& spec : specs) {
            if (spec.name == name) {
                fieldName = spec.name;
                type = spec.type;
                found = true;
                break;
            }
        }
        if (!found) {
            return rejected(result.id, "INVALID_ARGUMENT", "unknown field in args: " + name);
        }
        seen.insert(fieldName);
        if (type == ArgType::StringArray) {
            if (!it->is_array() || it->size() > kMaxModifiers) {
                return rejected(result.id, "INVALID_ARGUMENT", "args." + name + " must be an array of at most 8 strings");
            }
            for (const json& item : *it) {
                std::string modifier;
                if (!getString(item, kMaxNameLength, modifier)) {
                    return rejected(result.id, "INVALID_ARGUMENT", "args." + name + " must contain key names");
                }
                request.modifiers.push_back(std::move(modifier));
            }
            continue;
        }
        if (type == ArgType::Integer) {
            std::int32_t number = 0;
            if (!getInt32(*it, number)) {
                return rejected(result.id, "INVALID_ARGUMENT", "args." + name + " must be a 32-bit integer");
            }
            if (fieldName == "dx") {
                request.dx = number;
            } else if (fieldName == "dy") {
                request.dy = number;
            } else if (fieldName == "x") {
                request.x = number;
            } else if (fieldName == "y") {
                request.y = number;
            } else if (fieldName == "delta_x") {
                request.deltaX = number;
            } else {
                request.deltaY = number;
            }
            continue;
        }
        std::string text;
        std::size_t maxLength = kMaxNameLength;
        if (fieldName == "text") {
            maxLength = kMaxTextBytes;
        } else if (fieldName == "context") {
            maxLength = kMaxContextLength;
        }
        if (!getString(*it, maxLength, text)) {
            return rejected(result.id, "INVALID_ARGUMENT",
                            "args." + name + " must be a string of at most " + std::to_string(maxLength) + " bytes");
        }
        if (fieldName == "button") {
            request.button = std::move(text);
        } else if (fieldName == "key") {
            request.key = std::move(text);
        } else if (fieldName == "context") {
            request.context = std::move(text);
        } else {
            request.text = std::move(text);
        }
    }
    for (const ArgSpec& spec : specs) {
        if (spec.required && seen.count(spec.name) == 0) {
            return rejected(result.id, "INVALID_ARGUMENT", "missing field in args: " + std::string(spec.name));
        }
    }
    result.ok = true;
    return result;
}

std::string formatErrorLine(const std::optional<std::int64_t>& id, const std::string& code,
                            const std::string& message) {
    json line{{"ok", false}, {"error", {{"code", code}, {"message", message}}}};
    line["id"] = id.has_value() ? json(*id) : json();
    return line.dump();
}

}  // namespace hidbridge
