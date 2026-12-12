#pragma once

// 测试用的窗口。用户可能正在用这台机器：窗口不抢焦点（WS_EX_NOACTIVATE，用 SW_SHOWNOACTIVATE 显示）、
// 不置顶，用完立刻销毁。客户区画成四个纯色方块，截到的像素可以逐个核对。

#include <cstdint>
#include <cstdio>
#include <string>

#include <windows.h>
#include <dwmapi.h>

#include "capture_core.h"

#pragma comment(lib, "dwmapi.lib")

namespace testwindow {

// 四个方块的 BGR 值。
constexpr std::uint8_t kTopLeft[3] = {40, 40, 200};        // RGB(200, 40, 40)
constexpr std::uint8_t kTopRight[3] = {40, 200, 40};      // RGB(40, 200, 40)
constexpr std::uint8_t kBottomLeft[3] = {200, 40, 40};    // RGB(40, 40, 200)
constexpr std::uint8_t kBottomRight[3] = {200, 200, 200};  // RGB(200, 200, 200)

constexpr LONG kWidth = 202;  // 202*3 = 606：每行要补 2 个字节，顺便测 Stride
constexpr LONG kHeight = 150;
constexpr LONG kStride = 608;
constexpr const wchar_t kClassName[] = L"TestBoxCaptureTestWindow";

inline void paint(HWND handle, HDC dc) {
    RECT client = {};
    ::GetClientRect(handle, &client);
    const LONG middleX = (client.right - client.left) / 2;
    const LONG middleY = (client.bottom - client.top) / 2;
    const RECT quadrants[4] = {{0, 0, middleX, middleY},
                               {middleX, 0, client.right, middleY},
                               {0, middleY, middleX, client.bottom},
                               {middleX, middleY, client.right, client.bottom}};
    const COLORREF colors[4] = {RGB(200, 40, 40), RGB(40, 200, 40), RGB(40, 40, 200), RGB(200, 200, 200)};
    for (int quadrant = 0; quadrant < 4; ++quadrant) {
        HBRUSH brush = ::CreateSolidBrush(colors[quadrant]);
        ::FillRect(dc, &quadrants[quadrant], brush);
        ::DeleteObject(brush);
    }
}

inline LRESULT CALLBACK procedure(HWND handle, UINT message, WPARAM wParam, LPARAM lParam) {
    switch (message) {
        case WM_ERASEBKGND:
            return 1;
        case WM_PAINT: {
            PAINTSTRUCT update = {};
            HDC dc = ::BeginPaint(handle, &update);
            paint(handle, dc);
            ::EndPaint(handle, &update);
            return 0;
        }
        case WM_PRINTCLIENT:  // 收到就按要求把客户区画到给定的设备上下文上
            paint(handle, reinterpret_cast<HDC>(wParam));
            return 0;
        case WM_MOUSEACTIVATE:
            return MA_NOACTIVATE;
        default:
            return ::DefWindowProcW(handle, message, wParam, lParam);
    }
}

inline HINSTANCE thisModule() {
    HMODULE module = nullptr;
    ::GetModuleHandleExW(GET_MODULE_HANDLE_EX_FLAG_FROM_ADDRESS | GET_MODULE_HANDLE_EX_FLAG_UNCHANGED_REFCOUNT,
                        reinterpret_cast<LPCWSTR>(&procedure), &module);
    return module;
}

inline void registerClass() {
    static const ATOM registered = [] {
        WNDCLASSEXW windowClass = {};
        windowClass.cbSize = sizeof(windowClass);
        windowClass.lpfnWndProc = procedure;
        windowClass.hInstance = thisModule();
        windowClass.hCursor = ::LoadCursorW(nullptr, MAKEINTRESOURCEW(32512) /* IDC_ARROW */);
        windowClass.lpszClassName = kClassName;
        return ::RegisterClassExW(&windowClass);
    }();
    (void)registered;
}

// 等到窗口在桌面的合成结果里有了画面。定义在下面：要用到截图和像素比对。
inline void waitForComposition(HWND handle);

class TestWindow {
public:
    // style、exStyle 原样传给 CreateWindowExW。show 为 false 时只创建、不显示。
    TestWindow(LONG x, LONG y, const wchar_t* title, DWORD style = WS_POPUP, DWORD exStyle = WS_EX_NOACTIVATE, bool show = true) {
        registerClass();
        handle_ = ::CreateWindowExW(exStyle, kClassName, title, style, x, y, kWidth, kHeight, nullptr, nullptr, thisModule(), nullptr);
        if (show && handle_ != nullptr) {
            ::ShowWindow(handle_, SW_SHOWNOACTIVATE);
            ::UpdateWindow(handle_);
            // PrintWindow 带 PW_RENDERFULLCONTENT 取的是桌面的合成结果，刚创建时还没有：等它出来。
            waitForComposition(handle_);
        }
    }
    TestWindow(const TestWindow&) = delete;
    TestWindow& operator=(const TestWindow&) = delete;
    ~TestWindow() { destroy(); }

    HWND handle() const { return handle_; }

    void destroy() {
        if (handle_ != nullptr) {
            ::DestroyWindow(handle_);
            handle_ = nullptr;
        }
    }

private:
    HWND handle_ = nullptr;
};

inline bool sameColor(const std::uint8_t* pixel, const std::uint8_t* expected) {
    return pixel[0] == expected[0] && pixel[1] == expected[1] && pixel[2] == expected[2];
}

// 四个方块各自的采样点（相对图像左上角）。
inline void samplePoints(const testbox::capture::Image& image, LONG points[4][2]) {
    const LONG computed[4][2] = {{image.width / 4, image.height / 4},
                                 {image.width * 3 / 4, image.height / 4},
                                 {image.width / 4, image.height * 3 / 4},
                                 {image.width * 3 / 4, image.height * 3 / 4}};
    for (int quadrant = 0; quadrant < 4; ++quadrant) {
        points[quadrant][0] = computed[quadrant][0];
        points[quadrant][1] = computed[quadrant][1];
    }
}

// 四个采样点实际截到的颜色（BGR），写测试输出用。
inline std::string samples(const testbox::capture::Image& image) {
    LONG points[4][2] = {};
    samplePoints(image, points);
    std::string text;
    for (int quadrant = 0; quadrant < 4; ++quadrant) {
        const std::uint8_t* pixel = image.at(points[quadrant][0], points[quadrant][1]);
        text += "(" + std::to_string(pixel[0]) + "," + std::to_string(pixel[1]) + "," + std::to_string(pixel[2]) + ") ";
    }
    return text;
}

// 图像里四个方块中心的像素是不是画上去的颜色。截到的区域必须正好是客户区（或者客户区等于窗口）。
inline bool hasPattern(const testbox::capture::Image& image) {
    LONG points[4][2] = {};
    samplePoints(image, points);
    const std::uint8_t* expected[4] = {kTopLeft, kTopRight, kBottomLeft, kBottomRight};
    for (int quadrant = 0; quadrant < 4; ++quadrant) {
        if (!sameColor(image.at(points[quadrant][0], points[quadrant][1]), expected[quadrant])) {
            return false;
        }
    }
    return true;
}

// 同上；对不上时把实际截到的颜色写出来：是空白、整体偏移还是被别的内容盖住，一眼能看出来。
inline bool matchesPattern(const testbox::capture::Image& image) {
    if (hasPattern(image)) {
        return true;
    }
    std::fprintf(stderr, "note: %dx%d image, samples are BGR %s; expected (40,40,200) (40,200,40) (200,40,40) (200,200,200)\n",
                 static_cast<int>(image.width), static_cast<int>(image.height), samples(image).c_str());
    return false;
}

// PrintWindow 带 PW_RENDERFULLCONTENT 取的是桌面的合成结果，窗口刚显示时还没有：实测屏幕外的窗口在
// 创建之后 DwmFlush 完仍然是整帧黑，过一会儿才有。所以等到截到画面为止，最多等 2 秒；之后各个测试就可以
// 直接截图。整窗口和客户区重合（没有边框）时两者都等，带边框的窗口只看客户区。
inline void waitForComposition(HWND handle) {
    using testbox::capture::Area;
    using testbox::capture::Backend;
    ::DwmFlush();
    for (int attempt = 0; attempt < 80; ++attempt) {
        // 截图本身失败时不再等，让后面的测试去报告。
        const bool ready = [&] {
            try {
                const bool clientReady = hasPattern(testbox::capture::capture(handle, Backend::PrintWindow, Area::Client, 0, true).image);
                const bool sameSize = testbox::capture::windowRect(handle, Area::Window).width() ==
                                          testbox::capture::windowRect(handle, Area::Client).width() &&
                                      testbox::capture::windowRect(handle, Area::Window).height() ==
                                          testbox::capture::windowRect(handle, Area::Client).height();
                const bool wholeReady = !sameSize || hasPattern(testbox::capture::capture(handle, Backend::PrintWindow, Area::Window, 0, true).image);
                return clientReady && wholeReady;
            } catch (const testbox::capture::Error&) {
                return false;
            }
        }();
        if (ready) {
            return;
        }
        ::Sleep(25);
    }
}

// 四个采样点上最前面的窗口是不是 handle 自己。不是的话 screen_region 会截到遮挡它的内容。
inline bool isUnobstructed(HWND handle) {
    const LONG points[4][2] = {{kWidth / 4, kHeight / 4},
                               {kWidth * 3 / 4, kHeight / 4},
                               {kWidth / 4, kHeight * 3 / 4},
                               {kWidth * 3 / 4, kHeight * 3 / 4}};
    for (const auto& point : points) {
        POINT screen = {point[0], point[1]};
        ::ClientToScreen(handle, &screen);
        const HWND front = ::WindowFromPoint(screen);
        if (front != handle && ::GetAncestor(front, GA_ROOT) != handle) {
            return false;
        }
    }
    return true;
}

}  // namespace testwindow
