#pragma once

// 窗口获取的核心：找窗口、核对句柄、三种后端取像素。不涉及 COM，单元测试直接链接本文件。
// 行为与 screenshot-recognition 的 window_capture.py、process_picker.py 一致。
//
// 三种后端的坐标约定一致：图像原点都是所截区域的左上角，单位是像素。area 表示截取的区域：
// window 是整个窗口（含标题栏和边框），client 是客户区。
// - window_dc：读窗口客户区的绘图表面（GetDC + BitBlt，和原来 Pillow 的窗口截图是同一种取法）。
//   窗口在桌面范围之外的部分从来没被画过，读出来是空白，所以客户区必须完整落在桌面范围内。
//   图像尺寸按目标窗口自己的 DPI 上下文计量，和那时的 Pillow 逐像素一致。
// - print_window：Win32 PrintWindow，整窗口或客户区；窗口在屏幕外也能取到画面。
//   取的是桌面的合成结果：窗口不可见（隐藏、从未显示）时得到的是整帧空白，刚显示的头几帧也可能还是空白。
//   目标程序还可能不支持，或者返回黑屏、不完整的画面：返回成功不代表画面可用，要靠预览确认。
// - screen_region：按窗口矩形截取桌面合成结果。窗口必须可见、未最小化、未被遮挡且在桌面范围内。

#include <windows.h>

#include <cstdint>
#include <exception>
#include <string>
#include <vector>

namespace testbox {
namespace capture {

enum class Backend { WindowDc, PrintWindow, ScreenRegion };
enum class Area { Window, Client };

// 后端名和区域名都不区分大小写。window_dc 另接受旧名 pillow_window：那时这个后端由 Pillow 实现，取像素的方法相同。
bool parseBackend(const std::wstring& name, Backend& backend);
bool parseArea(const std::wstring& name, Area& area);
const wchar_t* backendName(Backend backend);
const wchar_t* areaName(Area area);
// 这个后端能不能截这个区域：window_dc 只能截客户区。
bool supportsArea(Backend backend, Area area);

struct Rect {
    LONG left = 0;
    LONG top = 0;
    LONG right = 0;
    LONG bottom = 0;
    LONG width() const { return right - left; }
    LONG height() const { return bottom - top; }
};

// 一帧像素：自上而下的 BGR 字节，每行 stride 字节（补齐到 4 的倍数），其中前 width*3 字节是像素。
struct Image {
    LONG width = 0;
    LONG height = 0;
    LONG stride = 0;
    std::vector<std::uint8_t> pixels;
    // 第 y 行第 x 个像素的 3 个字节（B、G、R）。
    const std::uint8_t* at(LONG x, LONG y) const { return pixels.data() + y * stride + x * 3; }
};

// 一次截图的结果。rect 是所截区域在屏幕上的位置（物理像素），它的左上角就是图像原点。
struct Frame {
    Image image;
    Rect rect;
    Backend backend = Backend::WindowDc;
    Area area = Area::Window;
};

// 截图失败的原因。WindowLost 同时覆盖“句柄已失效”和“句柄已属于别的进程”：HWND 只是编号，窗口销毁后
// 会被系统复用，把旧句柄用到新窗口上会截到完全无关的画面。
enum class Code { UnsupportedBackend, UnsupportedArea, WindowLost, NotCapturable, Failed, InvalidImage };

class Error : public std::exception {
public:
    Error(Code code, const std::wstring& message);
    Code code() const { return code_; }
    const std::wstring& message() const { return message_; }
    const char* what() const noexcept override { return what_.c_str(); }

private:
    Code code_;
    std::wstring message_;
    std::string what_;
};

struct WindowRecord {
    HWND handle = nullptr;
    DWORD pid = 0;
    std::wstring title;
    std::wstring className;
    Rect rect;
};

struct ProcessRecord {
    DWORD pid = 0;
    std::wstring name;
    LONG windowCount = 0;
};

// ---- 几何 ----
// 所有显示器合起来的桌面范围，物理像素。
Rect desktopRect();
// 窗口（area=client 时是客户区）在屏幕上的矩形，物理像素。
Rect windowRect(HWND handle, Area area);
bool isOnDesktop(const Rect& rect);

// ---- 找窗口、找进程 ----
// 属于 pid 的可见、非零尺寸的应用窗口，按 Z 序排列。输入法、提示等辅助窗口被排除。
// 一个进程可能有多个顶层窗口：调用方必须明确选一个，不能默默取第一个。
std::vector<WindowRecord> listWindowsForPid(DWORD pid);
// 按标题子串（不区分大小写）缩小候选范围；空串表示不过滤。
std::vector<WindowRecord> filterByTitle(const std::vector<WindowRecord>& windows, const std::wstring& contains);
// 一个窗口的信息；句柄不是窗口时抛 Error(WindowLost)。
WindowRecord windowInfo(HWND handle);
// 可执行文件名等于 executableName 的进程（带不带 .exe 都可以，不区分大小写）。
// 同名进程可能有多个实例，全部返回，不替调用方挑。
std::vector<DWORD> findPidsByProcessName(const std::wstring& executableName);
// 至少有一个可见、有标题、尺寸可用的窗口的进程，按名称排序。
std::vector<ProcessRecord> listProcessesWithWindows();
// 进程的可执行文件名；进程不存在或没有权限时为空。
std::wstring processName(DWORD pid);
// 进程的创建时间，1970-01-01 起的秒数；进程不存在或没有权限时为 0。
double processCreateTime(DWORD pid);

// ---- 核对句柄 ----
// 句柄仍然有效、并且仍然属于 expectedPid（为 0 时不核对）时返回它当前所属的 PID，否则抛 Error(WindowLost)。
DWORD validateWindowHandle(HWND handle, DWORD expectedPid);

// ---- 截图 ----
// 按后端截取窗口。失败的种类见 Code；说明文字在 Error::message() 里。
// 度量和截图都在每显示器 DPI 感知的线程上下文里进行，单位是物理像素（window_dc 的图像尺寸除外，见上）。
Frame capture(HWND handle, Backend backend, Area area, DWORD expectedPid, bool fullContent);

}  // namespace capture
}  // namespace testbox
