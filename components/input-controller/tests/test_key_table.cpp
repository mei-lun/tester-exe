#include "../comlib/test_util.h"

#include <cstdint>
#include <optional>
#include <string_view>

#include "key_table.h"
#include "version.h"

namespace {
using testbox::KeyKind;

bool isKey(std::string_view name, std::uint8_t value, KeyKind kind) {
    const std::optional<testbox::KeyDef> def = testbox::findKey(name);
    return def.has_value() && def->kind == kind && def->value == value;
}
}  // namespace

namespace testsuite {

// 键表：名称、usage、修饰键位和别名之间要能互相查回来。
void testKeyTable() {
    // usage 0x04（A）到 0x65（COMPOSE）每个都有名字，按名字查回来还是同一个 usage。
    int usageKeys = 0;
    for (int usage = 0x00; usage <= 0xff; ++usage) {
        const std::string_view name = testbox::keyName(static_cast<std::uint8_t>(usage));
        const bool expected = usage >= 0x04 && usage <= 0x65;
        CHECK(name.empty() != expected);
        if (expected) {
            ++usageKeys;
            CHECK(isKey(name, static_cast<std::uint8_t>(usage), KeyKind::Usage));
        }
    }
    CHECK(usageKeys == 0x65 - 0x04 + 1);

    // 修饰键占用修饰键字节的位，左右分开。
    CHECK(isKey("LEFTCTRL", 0x01, KeyKind::Modifier));
    CHECK(isKey("LEFTSHIFT", 0x02, KeyKind::Modifier));
    CHECK(isKey("LEFTALT", 0x04, KeyKind::Modifier));
    CHECK(isKey("LEFTMETA", 0x08, KeyKind::Modifier));
    CHECK(isKey("RIGHTCTRL", 0x10, KeyKind::Modifier));
    CHECK(isKey("RIGHTSHIFT", 0x20, KeyKind::Modifier));
    CHECK(isKey("RIGHTALT", 0x40, KeyKind::Modifier));
    CHECK(isKey("RIGHTMETA", 0x80, KeyKind::Modifier));

    // 键名不区分大小写，返回的是规范名。
    CHECK(testbox::findKey("a")->name == "A");
    CHECK(testbox::findKey("enter")->name == "ENTER");
    CHECK(testbox::findKey("LeftCtrl")->name == "LEFTCTRL");
    CHECK(testbox::findKey("pageup")->name == "PAGEUP");
    CHECK(testbox::findKey("102nd")->name == "102ND");

    // 不带左右的修饰键名一律指左侧键。
    CHECK(testbox::findKey("CTRL")->name == "LEFTCTRL");
    CHECK(testbox::findKey("shift")->name == "LEFTSHIFT");
    CHECK(testbox::findKey("Alt")->name == "LEFTALT");
    CHECK(testbox::findKey("META")->name == "LEFTMETA");

    // 键表之外的名称查不到。
    CHECK(!testbox::findKey("FOO"));
    CHECK(!testbox::findKey("A B"));
    CHECK(!testbox::findKey(""));
    CHECK(!testbox::findKey("\xe4\xb8\xad\xe6\x96\x87"));
    CHECK(!testbox::findKey("CTRL2"));

    // TypeText 可键入的字符：全部可打印 ASCII 加 \n、\t，其余都映射不了。
    for (int c = 0; c < 0x100; ++c) {
        const bool typable = (c >= 0x20 && c < 0x7f) || c == '\n' || c == '\t';
        CHECK(testbox::mapAsciiChar(static_cast<char>(c)).has_value() == typable);
    }
    CHECK(testbox::mapAsciiChar('a')->usage == 0x04 && !testbox::mapAsciiChar('a')->shift);
    CHECK(testbox::mapAsciiChar('A')->usage == 0x04 && testbox::mapAsciiChar('A')->shift);
    CHECK(testbox::mapAsciiChar('!')->usage == 0x1e && testbox::mapAsciiChar('!')->shift);  // Shift+1
    CHECK(testbox::mapAsciiChar('0')->usage == 0x27);
    CHECK(testbox::mapAsciiChar('\n')->usage == 0x28);
    CHECK(testbox::mapAsciiChar('\t')->usage == 0x2b);
    CHECK(testbox::mapAsciiChar(' ')->usage == 0x2c);

    // 键表版本与组件版本：版本信息资源和 README 都从这里取数值。
    CHECK(TESTBOX_INPUT_KEY_TABLE_VERSION == 1);
    CHECK(std::string_view(TESTBOX_INPUT_VERSION) ==
          std::to_string(TESTBOX_INPUT_VERSION_MAJOR) + "." + std::to_string(TESTBOX_INPUT_VERSION_MINOR) + "." +
              std::to_string(TESTBOX_INPUT_VERSION_PATCH));
}

}  // namespace testsuite
