#pragma once

// 极简测试工具：CHECK 统计失败数，任何一个失败都会让测试进程以非零码退出。两个组件的测试共用。

#include <cstdio>
#include <functional>
#include <string>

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
