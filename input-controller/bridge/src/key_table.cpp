#include "key_table.h"

#include <utility>

namespace hidbridge {
namespace {

// 键表行格式是固定的：Python 测试按正则解析这些行，并与 input_controller.keys 逐一比对。
// 名称即上游 keys.h 的常量名去掉 KEY_ 前缀。
constexpr KeyDef kKeys[] = {
    {"A", KeyKind::Usage, 0x04},         {"B", KeyKind::Usage, 0x05},
    {"C", KeyKind::Usage, 0x06},         {"D", KeyKind::Usage, 0x07},
    {"E", KeyKind::Usage, 0x08},         {"F", KeyKind::Usage, 0x09},
    {"G", KeyKind::Usage, 0x0a},         {"H", KeyKind::Usage, 0x0b},
    {"I", KeyKind::Usage, 0x0c},         {"J", KeyKind::Usage, 0x0d},
    {"K", KeyKind::Usage, 0x0e},         {"L", KeyKind::Usage, 0x0f},
    {"M", KeyKind::Usage, 0x10},         {"N", KeyKind::Usage, 0x11},
    {"O", KeyKind::Usage, 0x12},         {"P", KeyKind::Usage, 0x13},
    {"Q", KeyKind::Usage, 0x14},         {"R", KeyKind::Usage, 0x15},
    {"S", KeyKind::Usage, 0x16},         {"T", KeyKind::Usage, 0x17},
    {"U", KeyKind::Usage, 0x18},         {"V", KeyKind::Usage, 0x19},
    {"W", KeyKind::Usage, 0x1a},         {"X", KeyKind::Usage, 0x1b},
    {"Y", KeyKind::Usage, 0x1c},         {"Z", KeyKind::Usage, 0x1d},
    {"1", KeyKind::Usage, 0x1e},         {"2", KeyKind::Usage, 0x1f},
    {"3", KeyKind::Usage, 0x20},         {"4", KeyKind::Usage, 0x21},
    {"5", KeyKind::Usage, 0x22},         {"6", KeyKind::Usage, 0x23},
    {"7", KeyKind::Usage, 0x24},         {"8", KeyKind::Usage, 0x25},
    {"9", KeyKind::Usage, 0x26},         {"0", KeyKind::Usage, 0x27},
    {"ENTER", KeyKind::Usage, 0x28},     {"ESC", KeyKind::Usage, 0x29},
    {"BACKSPACE", KeyKind::Usage, 0x2a}, {"TAB", KeyKind::Usage, 0x2b},
    {"SPACE", KeyKind::Usage, 0x2c},     {"MINUS", KeyKind::Usage, 0x2d},
    {"EQUAL", KeyKind::Usage, 0x2e},     {"LEFTBRACE", KeyKind::Usage, 0x2f},
    {"RIGHTBRACE", KeyKind::Usage, 0x30}, {"BACKSLASH", KeyKind::Usage, 0x31},
    {"HASHTILDE", KeyKind::Usage, 0x32}, {"SEMICOLON", KeyKind::Usage, 0x33},
    {"APOSTROPHE", KeyKind::Usage, 0x34}, {"GRAVE", KeyKind::Usage, 0x35},
    {"COMMA", KeyKind::Usage, 0x36},     {"DOT", KeyKind::Usage, 0x37},
    {"SLASH", KeyKind::Usage, 0x38},     {"CAPSLOCK", KeyKind::Usage, 0x39},
    {"F1", KeyKind::Usage, 0x3a},        {"F2", KeyKind::Usage, 0x3b},
    {"F3", KeyKind::Usage, 0x3c},        {"F4", KeyKind::Usage, 0x3d},
    {"F5", KeyKind::Usage, 0x3e},        {"F6", KeyKind::Usage, 0x3f},
    {"F7", KeyKind::Usage, 0x40},        {"F8", KeyKind::Usage, 0x41},
    {"F9", KeyKind::Usage, 0x42},        {"F10", KeyKind::Usage, 0x43},
    {"F11", KeyKind::Usage, 0x44},       {"F12", KeyKind::Usage, 0x45},
    {"SYSRQ", KeyKind::Usage, 0x46},     {"SCROLLLOCK", KeyKind::Usage, 0x47},
    {"PAUSE", KeyKind::Usage, 0x48},     {"INSERT", KeyKind::Usage, 0x49},
    {"HOME", KeyKind::Usage, 0x4a},      {"PAGEUP", KeyKind::Usage, 0x4b},
    {"DELETE", KeyKind::Usage, 0x4c},    {"END", KeyKind::Usage, 0x4d},
    {"PAGEDOWN", KeyKind::Usage, 0x4e},  {"RIGHT", KeyKind::Usage, 0x4f},
    {"LEFT", KeyKind::Usage, 0x50},      {"DOWN", KeyKind::Usage, 0x51},
    {"UP", KeyKind::Usage, 0x52},        {"NUMLOCK", KeyKind::Usage, 0x53},
    {"KPSLASH", KeyKind::Usage, 0x54},   {"KPASTERISK", KeyKind::Usage, 0x55},
    {"KPMINUS", KeyKind::Usage, 0x56},   {"KPPLUS", KeyKind::Usage, 0x57},
    {"KPENTER", KeyKind::Usage, 0x58},   {"KP1", KeyKind::Usage, 0x59},
    {"KP2", KeyKind::Usage, 0x5a},       {"KP3", KeyKind::Usage, 0x5b},
    {"KP4", KeyKind::Usage, 0x5c},       {"KP5", KeyKind::Usage, 0x5d},
    {"KP6", KeyKind::Usage, 0x5e},       {"KP7", KeyKind::Usage, 0x5f},
    {"KP8", KeyKind::Usage, 0x60},       {"KP9", KeyKind::Usage, 0x61},
    {"KP0", KeyKind::Usage, 0x62},       {"KPDOT", KeyKind::Usage, 0x63},
    {"102ND", KeyKind::Usage, 0x64},     {"COMPOSE", KeyKind::Usage, 0x65},
    {"LEFTCTRL", KeyKind::Modifier, 0x01},   {"LEFTSHIFT", KeyKind::Modifier, 0x02},
    {"LEFTALT", KeyKind::Modifier, 0x04},    {"LEFTMETA", KeyKind::Modifier, 0x08},
    {"RIGHTCTRL", KeyKind::Modifier, 0x10},  {"RIGHTSHIFT", KeyKind::Modifier, 0x20},
    {"RIGHTALT", KeyKind::Modifier, 0x40},   {"RIGHTMETA", KeyKind::Modifier, 0x80},
};

// 方案文档里的示例写法：不带左右的修饰键名一律指左侧键。
constexpr std::pair<std::string_view, std::string_view> kAliases[] = {
    {"CTRL", "LEFTCTRL"},
    {"SHIFT", "LEFTSHIFT"},
    {"ALT", "LEFTALT"},
    {"META", "LEFTMETA"},
};

char asciiUpper(char c) {
    return (c >= 'a' && c <= 'z') ? static_cast<char>(c - 'a' + 'A') : c;
}

bool iequals(std::string_view a, std::string_view b) {
    if (a.size() != b.size()) {
        return false;
    }
    for (std::size_t i = 0; i < a.size(); ++i) {
        if (asciiUpper(a[i]) != asciiUpper(b[i])) {
            return false;
        }
    }
    return true;
}

}  // namespace

std::optional<KeyDef> findKey(std::string_view name) {
    for (const KeyDef& def : kKeys) {
        if (iequals(name, def.name)) {
            return def;
        }
    }
    for (const auto& alias : kAliases) {
        if (iequals(name, alias.first)) {
            return findKey(alias.second);
        }
    }
    return std::nullopt;
}

std::string_view keyName(std::uint8_t usage) {
    for (const KeyDef& def : kKeys) {
        if (def.kind == KeyKind::Usage && def.value == usage) {
            return def.name;
        }
    }
    return {};
}

std::optional<CharDef> mapAsciiChar(char c) {
    if (c >= 'a' && c <= 'z') {
        return CharDef{static_cast<std::uint8_t>(0x04 + (c - 'a')), false};
    }
    if (c >= 'A' && c <= 'Z') {
        return CharDef{static_cast<std::uint8_t>(0x04 + (c - 'A')), true};
    }
    if (c >= '1' && c <= '9') {
        return CharDef{static_cast<std::uint8_t>(0x1e + (c - '1')), false};
    }
    switch (c) {
        case '0': return CharDef{0x27, false};
        case '\n': return CharDef{0x28, false};
        case '\t': return CharDef{0x2b, false};
        case ' ': return CharDef{0x2c, false};
        case '-': return CharDef{0x2d, false};
        case '_': return CharDef{0x2d, true};
        case '=': return CharDef{0x2e, false};
        case '+': return CharDef{0x2e, true};
        case '[': return CharDef{0x2f, false};
        case '{': return CharDef{0x2f, true};
        case ']': return CharDef{0x30, false};
        case '}': return CharDef{0x30, true};
        case '\\': return CharDef{0x31, false};
        case '|': return CharDef{0x31, true};
        case ';': return CharDef{0x33, false};
        case ':': return CharDef{0x33, true};
        case '\'': return CharDef{0x34, false};
        case '"': return CharDef{0x34, true};
        case '`': return CharDef{0x35, false};
        case '~': return CharDef{0x35, true};
        case ',': return CharDef{0x36, false};
        case '<': return CharDef{0x36, true};
        case '.': return CharDef{0x37, false};
        case '>': return CharDef{0x37, true};
        case '/': return CharDef{0x38, false};
        case '?': return CharDef{0x38, true};
        case '!': return CharDef{0x1e, true};
        case '@': return CharDef{0x1f, true};
        case '#': return CharDef{0x20, true};
        case '$': return CharDef{0x21, true};
        case '%': return CharDef{0x22, true};
        case '^': return CharDef{0x23, true};
        case '&': return CharDef{0x24, true};
        case '*': return CharDef{0x25, true};
        case '(': return CharDef{0x26, true};
        case ')': return CharDef{0x27, true};
        default: return std::nullopt;
    }
}

}  // namespace hidbridge
