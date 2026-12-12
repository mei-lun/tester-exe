#pragma once

#include <cstddef>
#include <cstdint>
#include <optional>
#include <string_view>

namespace hidbridge {

// 键名在 HID 键盘报告里的两种落点：普通键占用 6 键数组的一个位置，修饰键占用修饰键字节的一位。
// 数值与上游 keys.h 的 KEY_* 常量一致：普通键就是 HID usage ID，修饰键是位掩码。
enum class KeyKind : std::uint8_t { Usage, Modifier };

struct KeyDef {
    std::string_view name;
    KeyKind kind;
    std::uint8_t value;
};

// 按规范化键名查键表，不区分大小写；别名（CTRL 等）解析成规范名。找不到返回 nullopt。
std::optional<KeyDef> findKey(std::string_view name);

// 按 usage ID 反查键名，status 输出用；找不到返回空串。
std::string_view keyName(std::uint8_t usage);

// type_text 可键入的 ASCII 字符：主键 usage 以及是否需要按住左 Shift。
struct CharDef {
    std::uint8_t usage;
    bool shift;
};

// 按 US 键盘布局映射一个可打印 ASCII 字符或 \n、\t；其余字符返回 nullopt。
std::optional<CharDef> mapAsciiChar(char c);

// 键盘报告的键数上限：上游描述符是 6 键无冲加 8 个修饰键。
constexpr std::size_t kKeyboardRollover = 6;

}  // namespace hidbridge
