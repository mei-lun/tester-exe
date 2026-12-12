// 窗口获取的核心实现。接口说明见 capture_core.h。

#include "capture_core.h"

#include <algorithm>
#include <cmath>
#include <cstring>
#include <cwctype>
#include <iterator>
#include <map>

#include <tlhelp32.h>

#include "comlib.h"
#include "dpi.h"

namespace testbox {
namespace capture {

namespace {

constexpr UINT kPrintWindowClientOnly = 0x1;
// 请求绘制 DWM 合成的内容（含硬件加速窗口）。这个标志不在 SDK 头文件里，但被截图工具广泛使用；
// 对具体目标程序是否有效必须实测。
constexpr UINT kPrintWindowRenderFullContent = 0x2;

// 输入法、提示等辅助窗口的类名前缀。
const wchar_t* const kUtilityClassPrefixes[] = {L"MSCTFIME", L"IME", L"tooltips_class32", L"SysShadow"};
constexpr LONG kExtendedStyle = -20;  // GWL_EXSTYLE
constexpr LONG kAppWindow = 0x00040000;
constexpr LONG kToolWindow = 0x00000080;
constexpr LONG kNoActivate = 0x08000000;

// 1970-01-01 到 1601-01-01 之间的 100 纳秒数：FILETIME 的起点是 1601 年。
constexpr unsigned long long kUnixEpochFileTime = 116444736000000000ULL;

[[noreturn]] void fail(Code code, const std::wstring& message) {
    throw Error(code, message);
}

std::wstring trim(const std::wstring& text) {
    const size_t begin = text.find_first_not_of(L" \t\r\n");
    if (begin == std::wstring::npos) {
        return {};
    }
    return text.substr(begin, text.find_last_not_of(L" \t\r\n") - begin + 1);
}

std::wstring lower(std::wstring text) {
    for (auto& c : text) {
        c = static_cast<wchar_t>(std::towlower(c));
    }
    return text;
}

bool startsWith(const std::wstring& text, const wchar_t* prefix) {
    const size_t length = std::wcslen(prefix);
    return text.size() >= length && text.compare(0, length, prefix) == 0;
}

std::wstring textOf(HWND handle) {
    return std::to_wstring(static_cast<unsigned long long>(reinterpret_cast<UINT_PTR>(handle)));
}

std::wstring textOf(const Rect& rect) {
    return L"(" + std::to_wstring(rect.left) + L", " + std::to_wstring(rect.top) + L", " + std::to_wstring(rect.right) + L", " +
           std::to_wstring(rect.bottom) + L")";
}

std::wstring windowText(HWND handle) {
    const int length = ::GetWindowTextLengthW(handle);
    std::wstring text(static_cast<size_t>(length) + 1, L'\0');
    const int copied = ::GetWindowTextW(handle, &text[0], length + 1);
    text.resize(static_cast<size_t>(copied > 0 ? copied : 0));
    return text;
}

std::wstring windowClass(HWND handle) {
    std::wstring name(512, L'\0');
    const int copied = ::GetClassNameW(handle, &name[0], static_cast<int>(name.size()));
    name.resize(static_cast<size_t>(copied > 0 ? copied : 0));
    return name;
}

// 显式出现在任务栏的窗口一律算应用窗口；其余带工具窗口或不激活样式的算辅助窗口。
bool isAuxiliaryWindow(HWND handle, const std::wstring& className) {
    if (std::any_of(std::begin(kUtilityClassPrefixes), std::end(kUtilityClassPrefixes),
                    [&](const wchar_t* prefix) { return startsWith(className, prefix); })) {
        return true;
    }
    // 查询失败时按 0 处理，不做过滤。
    const LONG style = ::GetWindowLongPtrW(handle, kExtendedStyle) & 0xFFFFFFFFL;
    if ((style & kAppWindow) != 0) {
        return false;
    }
    return (style & (kToolWindow | kNoActivate)) != 0;
}

template <typename Visitor>
void forEachTopLevelWindow(Visitor&& visitor) {
    ::EnumWindows(
        [](HWND handle, LPARAM parameter) -> BOOL {
            (*reinterpret_cast<Visitor*>(parameter))(handle);
            return TRUE;
        },
        reinterpret_cast<LPARAM>(&visitor));
}

// ---- DPI 感知上下文 ----

using GetWindowContextFunction = DPI_AWARENESS_CONTEXT(WINAPI)(HWND);
using SetThreadContextFunction = DPI_AWARENESS_CONTEXT(WINAPI)(DPI_AWARENESS_CONTEXT);

template <typename Function>
Function* user32Function(const char* name) {
    static Function* function = [name] {
        // 不能直接把void*强转成函数指针再取地址：先放到同宽度的变量里再拷贝，MSVC 才能正确解析。
        void* address = reinterpret_cast<void*>(::GetProcAddress(::GetModuleHandleW(L"user32.dll"), name));
        Function* result = nullptr;
        static_assert(sizeof(result) == sizeof(address), "function pointers have the size of a data pointer");
        std::memcpy(&result, &address, sizeof(result));
        return result;
    }();
    return function;
}

// DPI_AWARENESS_CONTEXT_PER_MONITOR_AWARE 的“值”是句柄而不是整数 -3，必须按指针宽度传递。
DPI_AWARENESS_CONTEXT perMonitorAware() {
    return reinterpret_cast<DPI_AWARENESS_CONTEXT>(static_cast<INT_PTR>(-3));
}

// 在 context 下执行 action，然后恢复线程原来的上下文。系统不支持或切换失败时直接执行。
template <typename Action>
void inContext(DPI_AWARENESS_CONTEXT context, Action&& action) {
    const auto set = user32Function<SetThreadContextFunction>("SetThreadDpiAwarenessContext");
    if (set == nullptr) {
        action();
        return;
    }
    const DPI_AWARENESS_CONTEXT previous = set(context);
    if (previous == nullptr) {
        action();
        return;
    }
    action();
    set(previous);
}

// ---- GDI 资源 ----

class WindowDc {
public:
    // wholeWindow 为 false 时取客户区的 DC，为 true 时取整个窗口（含标题栏和边框）的 DC。
    WindowDc(HWND handle, bool wholeWindow)
        : handle_(handle), dc_(wholeWindow ? ::GetWindowDC(handle) : ::GetDC(handle)) {}
    WindowDc(const WindowDc&) = delete;
    WindowDc& operator=(const WindowDc&) = delete;
    ~WindowDc() {
        if (dc_ != nullptr) {
            ::ReleaseDC(handle_, dc_);
        }
    }
    HDC get() const { return dc_; }

private:
    HWND handle_;
    HDC dc_;
};

class MemoryDc {
public:
    explicit MemoryDc(HDC reference) : dc_(::CreateCompatibleDC(reference)) {}
    MemoryDc(const MemoryDc&) = delete;
    MemoryDc& operator=(const MemoryDc&) = delete;
    ~MemoryDc() {
        if (dc_ != nullptr) {
            ::DeleteDC(dc_);
        }
    }
    HDC get() const { return dc_; }

private:
    HDC dc_;
};

class Bitmap {
public:
    Bitmap(HDC reference, LONG width, LONG height)
        : bitmap_(::CreateCompatibleBitmap(reference, static_cast<int>(width), static_cast<int>(height))) {}
    Bitmap(const Bitmap&) = delete;
    Bitmap& operator=(const Bitmap&) = delete;
    ~Bitmap() {
        if (bitmap_ != nullptr) {
            ::DeleteObject(bitmap_);
        }
    }
    HBITMAP get() const { return bitmap_; }

private:
    HBITMAP bitmap_;
};

// 选进 DC 的对象；析构时换回原来的对象。
class Selection {
public:
    Selection(HDC dc, HGDIOBJ object) : dc_(dc), previous_(::SelectObject(dc, object)) {}
    Selection(const Selection&) = delete;
    Selection& operator=(const Selection&) = delete;
    ~Selection() { restore(); }
    // GetDIBits 要求位图此刻没有选进任何 DC。
    void restore() {
        if (previous_ != nullptr) {
            ::SelectObject(dc_, previous_);
            previous_ = nullptr;
        }
    }

private:
    HDC dc_;
    HGDIOBJ previous_;
};

void requireOnScreen(HWND handle) {
    if (::IsIconic(handle)) {
        fail(Code::NotCapturable, L"窗口 hwnd=" + textOf(handle) + L" 已最小化，无法截图");
    }
    if (!::IsWindowVisible(handle)) {
        fail(Code::NotCapturable, L"窗口 hwnd=" + textOf(handle) + L" 已隐藏，无法从屏幕截取");
    }
}

// 窗口区域越出桌面范围时，各后端得到的结果不同，报错里要说清楚原因和出路。
void requireOnDesktop(HWND handle, const Rect& rect, Backend backend) {
    if (isOnDesktop(rect)) {
        return;
    }
    const std::wstring reason = backend == Backend::WindowDc
                                    ? L"窗口截图只能读到窗口已经画过的内容，桌面以外的部分会是空白；"
                                      L"请把窗口完整移回桌面范围，或改用 print_window 后端（窗口在屏幕外也能取到完整画面）"
                                    : L"屏幕区域截图只能截到桌面以内的像素，越界部分会是黑边；请把窗口移回桌面范围";
    fail(Code::NotCapturable, L"窗口 hwnd=" + textOf(handle) + L" 的区域 " + textOf(rect) + L" 没有完整落在桌面范围 " +
                                   textOf(desktopRect()) + L" 内。" + reason);
}

void requireUsableSize(LONG width, LONG height, HWND handle, Area area) {
    if (width > 0 && height > 0) {
        return;
    }
    fail(Code::NotCapturable, L"窗口 hwnd=" + textOf(handle) + L" 的" + areaName(area) + L"区域尺寸为 " +
                                   std::to_wstring(width) + L"x" + std::to_wstring(height) + L"，无法截图");
}

// 把选进 memoryDc 的位图读成 24 位 BGR：行自上而下，补齐到 4 字节。
Image readBitmap(HDC memoryDc, HBITMAP bitmap, LONG width, LONG height) {
    if (width <= 0 || height <= 0) {
        fail(Code::InvalidImage, L"位图尺寸 " + std::to_wstring(width) + L"x" + std::to_wstring(height) + L" 不合法");
    }
    Image image;
    image.width = width;
    image.height = height;
    image.stride = (width * 3 + 3) & ~3L;
    image.pixels.resize(static_cast<std::size_t>(image.stride) * static_cast<std::size_t>(height));
    BITMAPINFO info = {};
    info.bmiHeader.biSize = sizeof(BITMAPINFOHEADER);
    info.bmiHeader.biWidth = width;
    info.bmiHeader.biHeight = -height;  // 负数：第一行就是最上面一行
    info.bmiHeader.biPlanes = 1;
    info.bmiHeader.biBitCount = 24;
    info.bmiHeader.biCompression = BI_RGB;
    const int lines = ::GetDIBits(memoryDc, bitmap, 0, static_cast<UINT>(height), image.pixels.data(), &info, DIB_RGB_COLORS);
    if (lines != static_cast<int>(height)) {
        fail(Code::Failed, L"读取位图像素失败: GetDIBits 返回 " + std::to_wstring(lines) + L"，GetLastError=" +
                               std::to_wstring(::GetLastError()));
    }
    return image;
}

Frame makeFrame(Image image, const Rect& rect, Backend backend, Area area) {
    if (image.width <= 0 || image.height <= 0 || image.pixels.size() != static_cast<std::size_t>(image.stride) * static_cast<std::size_t>(image.height)) {
        fail(Code::InvalidImage, L"得到的图像不合法: " + std::to_wstring(image.width) + L"x" + std::to_wstring(image.height));
    }
    Frame frame;
    frame.image = std::move(image);
    frame.rect = rect;
    frame.backend = backend;
    frame.area = area;
    return frame;
}

// 读窗口客户区的绘图表面。取法和 Pillow 的 ImageGrab.grab(window=hwnd) 相同，结果逐像素一致。
Frame captureWindowDc(HWND handle) {
    requireOnScreen(handle);
    const Rect rect = windowRect(handle, Area::Client);
    requireOnDesktop(handle, rect, Backend::WindowDc);
    WindowDc window(handle, false);
    if (window.get() == nullptr) {
        fail(Code::Failed, L"取不到窗口的绘图设备上下文: hwnd=" + textOf(handle));
    }
    // 在目标窗口自己的 DPI 上下文里量客户区：未声明 DPI 感知的窗口给出的是它自己的像素尺寸。
    SIZE size = {};
    const auto getWindowContext = user32Function<GetWindowContextFunction>("GetWindowDpiAwarenessContext");
    const DPI_AWARENESS_CONTEXT own = getWindowContext != nullptr ? getWindowContext(handle) : nullptr;
    inContext(own != nullptr ? own : perMonitorAware(), [&] {
        RECT client = {};
        ::GetClientRect(handle, &client);
        size = SIZE{client.right - client.left, client.bottom - client.top};
    });
    requireUsableSize(size.cx, size.cy, handle, Area::Client);
    MemoryDc memory(window.get());
    Bitmap bitmap(window.get(), size.cx, size.cy);
    Selection selection(memory.get(), bitmap.get());
    if (!::BitBlt(memory.get(), 0, 0, size.cx, size.cy, window.get(), 0, 0, SRCCOPY)) {
        fail(Code::Failed, L"窗口截图失败 (BitBlt): hwnd=" + textOf(handle) + L"，GetLastError=" + std::to_wstring(::GetLastError()));
    }
    selection.restore();
    return makeFrame(readBitmap(memory.get(), bitmap.get(), size.cx, size.cy), rect, Backend::WindowDc, Area::Client);
}

// 按窗口在屏幕上的矩形截取桌面合成结果；窗口被遮挡时会截到遮挡它的内容。
Frame captureScreenRegion(HWND handle, Area area) {
    requireOnScreen(handle);
    const Rect rect = windowRect(handle, area);
    requireUsableSize(rect.width(), rect.height(), handle, area);
    requireOnDesktop(handle, rect, Backend::ScreenRegion);
    const HDC screen = ::CreateDCW(L"DISPLAY", nullptr, nullptr, nullptr);
    if (screen == nullptr) {
        fail(Code::Failed, L"取不到屏幕的绘图设备上下文");
    }
    MemoryDc memory(screen);
    Bitmap bitmap(screen, rect.width(), rect.height());
    Selection selection(memory.get(), bitmap.get());
    // 显示器 DC 的坐标就是虚拟桌面的坐标，负坐标（主显示器左侧、上方的显示器）也包括在内。
    const BOOL copied = memory.get() != nullptr && bitmap.get() != nullptr &&
                        ::BitBlt(memory.get(), 0, 0, rect.width(), rect.height(), screen, rect.left, rect.top, SRCCOPY);
    selection.restore();
    ::DeleteDC(screen);
    if (!copied) {
        fail(Code::Failed, L"屏幕区域截图失败 (BitBlt): hwnd=" + textOf(handle) + L"，GetLastError=" + std::to_wstring(::GetLastError()));
    }
    return makeFrame(readBitmap(memory.get(), bitmap.get(), rect.width(), rect.height()), rect, Backend::ScreenRegion, area);
}

// 把窗口内容绘制到内存位图后读出像素。窗口在屏幕外也能取到画面；窗口不可见时得到的是整帧空白（实测）。
// 这里不检查可见性：调用成功不代表画面可用，由调用方通过预览确认。
Frame capturePrintWindow(HWND handle, Area area, bool fullContent) {
    const Rect rect = windowRect(handle, area);
    requireUsableSize(rect.width(), rect.height(), handle, area);
    WindowDc window(handle, true);  // PrintWindow 要画在整个窗口的 DC 上，即使只画客户区
    if (window.get() == nullptr) {
        fail(Code::Failed, L"取不到窗口的绘图设备上下文: hwnd=" + textOf(handle));
    }
    UINT flags = area == Area::Client ? kPrintWindowClientOnly : 0;
    if (fullContent) {
        flags |= kPrintWindowRenderFullContent;
    }
    MemoryDc memory(window.get());
    Bitmap bitmap(window.get(), rect.width(), rect.height());
    Selection selection(memory.get(), bitmap.get());
    const BOOL printed = memory.get() != nullptr && bitmap.get() != nullptr && ::PrintWindow(handle, memory.get(), flags);
    if (!printed) {
        fail(Code::Failed, L"PrintWindow 失败: hwnd=" + textOf(handle) + L" area=" + areaName(area) +
                               L"，GetLastError=" + std::to_wstring(::GetLastError()));
    }
    selection.restore();
    return makeFrame(readBitmap(memory.get(), bitmap.get(), rect.width(), rect.height()), rect, Backend::PrintWindow, area);
}

}  // namespace

Error::Error(Code code, const std::wstring& message)
    : code_(code), message_(message), what_(comlib::narrow(message)) {}

bool parseBackend(const std::wstring& name, Backend& backend) {
    const std::wstring wanted = lower(trim(name));
    if (wanted == L"window_dc" || wanted == L"pillow_window") {
        backend = Backend::WindowDc;
    } else if (wanted == L"print_window") {
        backend = Backend::PrintWindow;
    } else if (wanted == L"screen_region") {
        backend = Backend::ScreenRegion;
    } else {
        return false;
    }
    return true;
}

bool parseArea(const std::wstring& name, Area& area) {
    const std::wstring wanted = lower(trim(name));
    if (wanted == L"window") {
        area = Area::Window;
    } else if (wanted == L"client") {
        area = Area::Client;
    } else {
        return false;
    }
    return true;
}

const wchar_t* backendName(Backend backend) {
    switch (backend) {
        case Backend::WindowDc: return L"window_dc";
        case Backend::PrintWindow: return L"print_window";
        case Backend::ScreenRegion: return L"screen_region";
    }
    return L"";
}

const wchar_t* areaName(Area area) {
    return area == Area::Window ? L"window" : L"client";
}

bool supportsArea(Backend backend, Area area) {
    return backend != Backend::WindowDc || area == Area::Client;
}

Rect desktopRect() {
    comlib::DpiScope scope;
    Rect rect;
    rect.left = ::GetSystemMetrics(SM_XVIRTUALSCREEN);
    rect.top = ::GetSystemMetrics(SM_YVIRTUALSCREEN);
    rect.right = rect.left + ::GetSystemMetrics(SM_CXVIRTUALSCREEN);
    rect.bottom = rect.top + ::GetSystemMetrics(SM_CYVIRTUALSCREEN);
    return rect;
}

Rect windowRect(HWND handle, Area area) {
    comlib::DpiScope scope;
    if (area == Area::Window) {
        RECT window = {};
        ::GetWindowRect(handle, &window);
        return Rect{window.left, window.top, window.right, window.bottom};
    }
    RECT client = {};
    ::GetClientRect(handle, &client);
    POINT corners[2] = {{client.left, client.top}, {client.right, client.bottom}};
    ::ClientToScreen(handle, &corners[0]);
    ::ClientToScreen(handle, &corners[1]);
    return Rect{corners[0].x, corners[0].y, corners[1].x, corners[1].y};
}

bool isOnDesktop(const Rect& rect) {
    const Rect desktop = desktopRect();
    return rect.left >= desktop.left && rect.top >= desktop.top && rect.right <= desktop.right && rect.bottom <= desktop.bottom;
}

std::vector<WindowRecord> listWindowsForPid(DWORD pid) {
    comlib::DpiScope scope;
    std::vector<WindowRecord> windows;
    forEachTopLevelWindow([&](HWND handle) {
        // 枚举过程中窗口被销毁时各个查询都会失败，跳过即可。
        if (!::IsWindowVisible(handle)) {
            return;
        }
        DWORD owner = 0;
        ::GetWindowThreadProcessId(handle, &owner);
        if (owner != pid) {
            return;
        }
        RECT rect = {};
        if (!::GetWindowRect(handle, &rect) || rect.right <= rect.left || rect.bottom <= rect.top) {
            return;
        }
        WindowRecord record{handle, owner, trim(windowText(handle)), windowClass(handle), Rect{rect.left, rect.top, rect.right, rect.bottom}};
        if (isAuxiliaryWindow(handle, record.className)) {
            return;
        }
        windows.push_back(std::move(record));
    });
    return windows;
}

std::vector<WindowRecord> filterByTitle(const std::vector<WindowRecord>& windows, const std::wstring& contains) {
    if (contains.empty()) {
        return windows;
    }
    const std::wstring wanted = lower(contains);
    std::vector<WindowRecord> result;
    for (const WindowRecord& window : windows) {
        if (lower(window.title).find(wanted) != std::wstring::npos) {
            result.push_back(window);
        }
    }
    return result;
}

WindowRecord windowInfo(HWND handle) {
    validateWindowHandle(handle, 0);
    comlib::DpiScope scope;
    WindowRecord record;
    record.handle = handle;
    record.pid = validateWindowHandle(handle, 0);
    record.title = trim(windowText(handle));
    record.className = windowClass(handle);
    record.rect = windowRect(handle, Area::Window);
    return record;
}

std::vector<DWORD> findPidsByProcessName(const std::wstring& executableName) {
    const std::wstring wanted = lower(trim(executableName));
    std::vector<DWORD> pids;
    if (wanted.empty()) {
        return pids;
    }
    const HANDLE snapshot = ::CreateToolhelp32Snapshot(TH32CS_SNAPPROCESS, 0);
    if (snapshot == INVALID_HANDLE_VALUE) {
        return pids;
    }
    PROCESSENTRY32W entry = {};
    entry.dwSize = sizeof(entry);
    for (BOOL more = ::Process32FirstW(snapshot, &entry); more; more = ::Process32NextW(snapshot, &entry)) {
        const std::wstring name = lower(entry.szExeFile);
        if (name == wanted || (name.size() > 4 && name.compare(name.size() - 4, 4, L".exe") == 0 && name.substr(0, name.size() - 4) == wanted)) {
            pids.push_back(entry.th32ProcessID);
        }
    }
    ::CloseHandle(snapshot);
    return pids;
}

std::vector<ProcessRecord> listProcessesWithWindows() {
    comlib::DpiScope scope;
    std::map<DWORD, LONG> counts;
    forEachTopLevelWindow([&](HWND handle) {
        if (!::IsWindowVisible(handle) || trim(windowText(handle)).empty()) {
            return;
        }
        RECT rect = {};
        if (!::GetWindowRect(handle, &rect) || rect.right - rect.left < 50 || rect.bottom - rect.top < 50) {
            return;
        }
        DWORD owner = 0;
        ::GetWindowThreadProcessId(handle, &owner);
        ++counts[owner];
    });
    std::vector<ProcessRecord> processes;
    for (const auto& count : counts) {
        const std::wstring name = processName(count.first);
        if (name.empty()) {
            continue;  // 进程已经退出，或者没有权限
        }
        processes.push_back(ProcessRecord{count.first, name, count.second});
    }
    std::sort(processes.begin(), processes.end(), [](const ProcessRecord& a, const ProcessRecord& b) {
        const int byName = _wcsicmp(a.name.c_str(), b.name.c_str());
        return byName != 0 ? byName < 0 : a.pid < b.pid;
    });
    return processes;
}

std::wstring processName(DWORD pid) {
    const HANDLE process = ::OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, FALSE, pid);
    if (process == nullptr) {
        return {};
    }
    wchar_t path[MAX_PATH * 2] = {};
    DWORD characters = static_cast<DWORD>(std::size(path));
    const BOOL ok = ::QueryFullProcessImageNameW(process, 0, path, &characters);
    ::CloseHandle(process);
    if (!ok) {
        return {};
    }
    std::wstring full(path, characters);
    const size_t separator = full.find_last_of(L"\\/");
    return separator == std::wstring::npos ? full : full.substr(separator + 1);
}

double processCreateTime(DWORD pid) {
    const HANDLE process = ::OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, FALSE, pid);
    if (process == nullptr) {
        return 0;
    }
    FILETIME creation = {}, exit = {}, kernel = {}, user = {};
    const BOOL ok = ::GetProcessTimes(process, &creation, &exit, &kernel, &user);
    ::CloseHandle(process);
    if (!ok) {
        return 0;
    }
    const unsigned long long ticks = (static_cast<unsigned long long>(creation.dwHighDateTime) << 32) | creation.dwLowDateTime;
    if (ticks < kUnixEpochFileTime) {
        return 0;
    }
    return static_cast<double>(ticks - kUnixEpochFileTime) / 1e7;
}

DWORD validateWindowHandle(HWND handle, DWORD expectedPid) {
    DWORD owner = 0;
    if (handle == nullptr || !::IsWindow(handle) || ::GetWindowThreadProcessId(handle, &owner) == 0) {
        fail(Code::WindowLost, L"窗口句柄已失效: hwnd=" + textOf(handle));
    }
    if (expectedPid != 0 && owner != expectedPid) {
        fail(Code::WindowLost, L"窗口句柄 hwnd=" + textOf(handle) + L" 当前属于 PID " + std::to_wstring(owner) +
                                   L"，不是目标进程 PID " + std::to_wstring(expectedPid) + L"；句柄可能已被系统复用");
    }
    return owner;
}

Frame capture(HWND handle, Backend backend, Area area, DWORD expectedPid, bool fullContent) {
    if (!supportsArea(backend, area)) {
        fail(Code::UnsupportedArea, std::wstring(L"截图后端 ") + backendName(backend) + L" 不支持 area=" + areaName(area) +
                                        (backend == Backend::WindowDc ? L"，只能截客户区 (client)" : L""));
    }
    validateWindowHandle(handle, expectedPid);
    if (::IsIconic(handle)) {
        fail(Code::NotCapturable, L"窗口 hwnd=" + textOf(handle) + L" 已最小化，无法截图");
    }
    comlib::DpiScope scope;
    switch (backend) {
        case Backend::WindowDc: return captureWindowDc(handle);
        case Backend::PrintWindow: return capturePrintWindow(handle, area, fullContent);
        case Backend::ScreenRegion: return captureScreenRegion(handle, area);
    }
    fail(Code::UnsupportedBackend, L"不支持的截图后端");
}

}  // namespace capture
}  // namespace testbox
