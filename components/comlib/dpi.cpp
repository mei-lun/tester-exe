#include "dpi.h"

#include <cstring>

namespace comlib {
namespace {

// 函数指针类型的别名。
using GetThreadContextFn = DPI_AWARENESS_CONTEXT(WINAPI*)();
using AwarenessFromContextFn = DPI_AWARENESS(WINAPI*)(DPI_AWARENESS_CONTEXT);
using ContextsEqualFn = BOOL(WINAPI*)(DPI_AWARENESS_CONTEXT, DPI_AWARENESS_CONTEXT);
using SetThreadContextFn = DPI_AWARENESS_CONTEXT(WINAPI*)(DPI_AWARENESS_CONTEXT);
using SetProcessContextFn = BOOL(WINAPI*)(DPI_AWARENESS_CONTEXT);
using SetProcessAwarenessFn = HRESULT(WINAPI*)(int);

// DPI_AWARENESS_CONTEXT 的“值”是指针宽度的句柄，不是普通的负整数，所以不依赖 SDK 的宏。
inline DPI_AWARENESS_CONTEXT perMonitorAwareV2() {
    return reinterpret_cast<DPI_AWARENESS_CONTEXT>(static_cast<INT_PTR>(-4));
}

HMODULE user32Module() {
    return ::GetModuleHandleW(L"user32.dll");
}

// 按名称取模块里的函数。Fn 是指向函数的指针类型的别名；系统里没有这个函数时返回空指针。
// user32 的 DPI 接口从 Windows 10 1607 / 1703 起才有，写成静态导入会让 DLL 在更老的系统上加载失败。
template <typename Fn>
Fn moduleFunction(HMODULE module, const char* name) {
    // GetProcAddress 返回的是通用函数指针。按位拷贝成目标类型：转换写法在这台编译器上对
    // “函数指针别名再加指针”的类型解析不可靠，拷贝则总是对的。
    void* address = reinterpret_cast<void*>(::GetProcAddress(module, name));
    Fn function = nullptr;
    static_assert(sizeof(function) == sizeof(address), "function pointers have the size of a data pointer");
    std::memcpy(&function, &address, sizeof(function));
    return function;
}

}  // namespace

DpiAwareness processDpiAwareness() {
    HMODULE user32 = user32Module();
    const auto getContext = moduleFunction<GetThreadContextFn>(user32, "GetThreadDpiAwarenessContext");
    const auto fromContext = moduleFunction<AwarenessFromContextFn>(user32, "GetAwarenessFromDpiAwarenessContext");
    const auto equalContext = moduleFunction<ContextsEqualFn>(user32, "AreDpiAwarenessContextsEqual");
    if (getContext == nullptr || fromContext == nullptr) {
        return DpiAwareness::Unknown;
    }
    const DPI_AWARENESS_CONTEXT context = getContext();
    // V1 和 V2 在 GetAwarenessFromDpiAwarenessContext 里是同一个值，要单独比较。
    if (equalContext != nullptr && equalContext(context, perMonitorAwareV2())) {
        return DpiAwareness::PerMonitorV2;
    }
    switch (fromContext(context)) {
        case DPI_AWARENESS_UNAWARE:
            return DpiAwareness::Unaware;
        case DPI_AWARENESS_SYSTEM_AWARE:
            return DpiAwareness::System;
        case DPI_AWARENESS_PER_MONITOR_AWARE:
            return DpiAwareness::PerMonitor;
        default:
            return DpiAwareness::Unknown;
    }
}

const wchar_t* dpiAwarenessName(DpiAwareness awareness) {
    switch (awareness) {
        case DpiAwareness::Unknown:
            return L"unknown";
        case DpiAwareness::Unaware:
            return L"unaware";
        case DpiAwareness::System:
            return L"system";
        case DpiAwareness::PerMonitor:
            return L"per-monitor";
        case DpiAwareness::PerMonitorV2:
            return L"per-monitor-v2";
    }
    return L"unknown";
}

void ensureProcessDpiAwareness() {
    // DPI 感知在进程生命周期内只能设置一次：宿主已经声明过时这些调用都会失败，宿主的声明保持不变。
    if (const auto setContext = moduleFunction<SetProcessContextFn>(user32Module(), "SetProcessDpiAwarenessContext")) {
        if (setContext(perMonitorAwareV2())) {
            return;
        }
    }
    // Windows 8.1 的等价接口。shcore.dll 只从系统目录加载。
    const HMODULE shcore = ::LoadLibraryExW(L"shcore.dll", nullptr, LOAD_LIBRARY_SEARCH_SYSTEM32);
    if (shcore != nullptr) {
        if (const auto setAwareness = moduleFunction<SetProcessAwarenessFn>(shcore, "SetProcessDpiAwareness")) {
            if (SUCCEEDED(setAwareness(2 /*PROCESS_PER_MONITOR_DPI_AWARE*/))) {
                return;
            }
        }
    }
    ::SetProcessDPIAware();
}

DpiScope::DpiScope() {
    const auto setThread = moduleFunction<SetThreadContextFn>(user32Module(), "SetThreadDpiAwarenessContext");
    if (setThread == nullptr) {
        return;
    }
    // 返回空表示切换失败：进程不是每显示器感知时，不能把线程切到每显示器上下文。
    previous_ = setThread(perMonitorAwareV2());
}

DpiScope::~DpiScope() {
    if (previous_ != nullptr) {
        if (const auto setThread = moduleFunction<SetThreadContextFn>(user32Module(), "SetThreadDpiAwarenessContext")) {
            setThread(previous_);
        }
    }
}

}  // namespace comlib
