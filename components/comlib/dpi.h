#pragma once

// 进程与线程的 DPI 感知。两个组件的坐标和截图都按物理像素工作，前提是宿主进程是每显示器感知的。

#ifndef WIN32_LEAN_AND_MEAN
#define WIN32_LEAN_AND_MEAN
#endif
#ifndef NOMINMAX
#define NOMINMAX
#endif
#include <windows.h>

namespace comlib {

enum class DpiAwareness { Unknown, Unaware, System, PerMonitor, PerMonitorV2 };

// 宿主进程当前的 DPI 感知状态。
DpiAwareness processDpiAwareness();
// 状态名称：unknown / unaware / system / per-monitor / per-monitor-v2。
const wchar_t* dpiAwarenessName(DpiAwareness awareness);

// 宿主还没有声明 DPI 感知时，替它声明为 Per-Monitor V2；宿主自己声明过（清单或 API）时不改变。
// 进程内组件不能替宿主撤销已有的声明，所以宿主如果声明成不感知，组件只能在缩放过的坐标系里工作。
void ensureProcessDpiAwareness();

// 在 Per-Monitor V2 的线程 DPI 上下文里测量：构造时切换，析构时恢复原来的上下文。
// 切换失败（进程不是每显示器感知，或系统太旧）时什么都不做，测量结果沿用线程原有的上下文。
class DpiScope {
public:
    DpiScope();
    ~DpiScope();
    DpiScope(const DpiScope&) = delete;
    DpiScope& operator=(const DpiScope&) = delete;

    // 本次切换是否生效。
    bool switched() const { return previous_ != nullptr; }

private:
    DPI_AWARENESS_CONTEXT previous_ = nullptr;
};

}  // namespace comlib
