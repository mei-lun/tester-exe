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
void testKeyTable();
void testCore();
void testSendInputBackend();
void testControllerObject();
void testActivation(bool realInput, comlib::DpiAwareness awarenessBefore);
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

// 默认的测试不向系统发送任何输入。带 --real-input 时，testActivation 另外发两次位移为零的移动；
// 虽然光标停在原处，仍然建议在没人使用桌面的时候运行。
int main(int argc, char** argv) {
    ::AddVectoredExceptionHandler(1, reportCrash);

    // 在创建任何对象之前记录宿主进程的 DPI 感知：测试程序的清单没有声明 DPI 感知。
    const comlib::DpiAwareness awarenessBefore = comlib::processDpiAwareness();
    const bool realInput = argc > 1 && std::strcmp(argv[1], "--real-input") == 0;
    // --register：另外做一次“按用户登记 → 注销”的往返，会临时写 HKCU\Software\Classes。
    const bool register_ = argc > 1 && std::strcmp(argv[1], "--register") == 0;

    testsuite::testKeyTable();
    testsuite::testSendInputBackend();
    testsuite::testCore();
    testsuite::testControllerObject();
    testsuite::testActivation(realInput, awarenessBefore);
    testsuite::testReleaseAfterUninitialize();
    if (register_) {
        testsuite::testRegistrationRoundTrip();
    }

    const testutil::Totals& totals = testutil::totals();
    std::printf("input controller tests: %d checks, %d failures%s\n", totals.checks, totals.failures,
                realInput ? " (including real input)" : "");
    return totals.failures == 0 ? 0 : 1;
}
