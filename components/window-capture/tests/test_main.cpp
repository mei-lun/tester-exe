#include <cstdio>
#include <cstring>
#include <cstdint>

#ifndef WIN32_LEAN_AND_MEAN
#define WIN32_LEAN_AND_MEAN
#endif
#include <windows.h>

#include "../comlib/dpi.h"
#include "../comlib/test_util.h"

namespace testsuite {
void testCore();
void testObject();
void testActivation();
void testReleaseAfterUninitialize();
void testRegistrationRoundTrip();
}

// 测试进程意外崩溃时，把异常码和出错位置（模块内的偏移）打印出来，
// 配合构建目录里的 .map 文件能定位到函数。只负责报告，不改变异常的处理。
LONG WINAPI reportCrash(PEXCEPTION_POINTERS info) {
    const DWORD code = info->ExceptionRecord->ExceptionCode;
    if (code == 0x406D1388 /*线程命名*/ || code == DBG_PRINTEXCEPTION_C || code == 0xE06D7363 /*C++ 异常*/) {
        return EXCEPTION_CONTINUE_SEARCH;
    }
    HMODULE module = nullptr;
    wchar_t path[MAX_PATH] = L"<unknown module>";
    const std::uintptr_t address = reinterpret_cast<std::uintptr_t>(info->ExceptionRecord->ExceptionAddress);
    if (::GetModuleHandleExW(GET_MODULE_HANDLE_EX_FLAG_FROM_ADDRESS | GET_MODULE_HANDLE_EX_FLAG_UNCHANGED_REFCOUNT,
                            reinterpret_cast<LPCWSTR>(address), &module)) {
        ::GetModuleFileNameW(module, path, MAX_PATH);
    }
    const std::uintptr_t offset = module != nullptr ? address - reinterpret_cast<std::uintptr_t>(module) : 0;
    std::fprintf(stderr, "CRASH: exception 0x%08lX at %ls+0x%llX\n", static_cast<unsigned long>(code), path,
                 static_cast<unsigned long long>(offset));
    return EXCEPTION_CONTINUE_SEARCH;
}

// 默认的测试不改桌面上任何东西：截图只是读像素。唯一的可见影响是一个不抢焦点的小窗口闪现不到一秒。
// 带 --register 时另外做一次“按用户登记 → 注销”的往返，会临时写 HKCU\Software\Classes。
int main(int argc, char** argv) {
    ::AddVectoredExceptionHandler(1, reportCrash);

    // 核心按物理像素度量矩形，前提是进程声明了 DPI 感知。组件在创建对象时也会替宿主声明（共用同一段代码，
    // 那条路径由输入组件的测试和 Python 冒烟测试覆盖：它们的宿主事先没有声明）。
    comlib::ensureProcessDpiAwareness();

    testsuite::testCore();
    testsuite::testObject();
    testsuite::testActivation();
    testsuite::testReleaseAfterUninitialize();
    if (argc > 1 && std::strcmp(argv[1], "--register") == 0) {
        testsuite::testRegistrationRoundTrip();
    }

    const testutil::Totals& totals = testutil::totals();
    std::printf("window capture tests: %d checks, %d failures\n", totals.checks, totals.failures);
    return totals.failures == 0 ? 0 : 1;
}
