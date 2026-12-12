#pragma once

// 测试里给 BSTR 参数传字面量用的辅助类。宽字符串字面量不是 BSTR（没有长度前缀），
// 组件按 SysStringLen 读长度会读到垃圾，所以必须真正分配一个。

#ifndef WIN32_LEAN_AND_MEAN
#define WIN32_LEAN_AND_MEAN
#endif
#include <windows.h>
#include <oleauto.h>

namespace testutil {

class LiteralBstr {
public:
    explicit LiteralBstr(const wchar_t* text) : value_(::SysAllocString(text)) {}
    LiteralBstr(const LiteralBstr&) = delete;
    LiteralBstr& operator=(const LiteralBstr&) = delete;
    ~LiteralBstr() { ::SysFreeString(value_); }

    operator BSTR() const { return value_; }

private:
    BSTR value_;
};

}  // namespace testutil

#define BSTR_(literal) ::testutil::LiteralBstr(literal)
