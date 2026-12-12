#include <algorithm>
#include <cstdio>
#include <functional>
#include <string>
#include <vector>

#include <windows.h>

#include "../comlib/test_util.h"
#include "capture_core.h"
#include "test_window.h"

namespace {

using testbox::capture::Area;
using testbox::capture::Backend;
using testbox::capture::Code;
using testbox::capture::Error;
using testbox::capture::Frame;
using testbox::capture::ProcessRecord;
using testbox::capture::Rect;
using testbox::capture::WindowRecord;

constexpr Code kNoError = static_cast<Code>(-1);
const HWND kNotAWindow = reinterpret_cast<HWND>(static_cast<INT_PTR>(-5));

// 执行 action，返回核心抛出的错误码（说明放进 message）；没有抛异常时返回 kNoError。
Code codeOf(const std::function<void()>& action, std::wstring* message = nullptr) {
    try {
        action();
    } catch (const Error& error) {
        if (message != nullptr) {
            *message = error.message();
        }
        return error.code();
    }
    return kNoError;
}

std::wstring executableName() {
    wchar_t path[MAX_PATH] = {};
    ::GetModuleFileNameW(nullptr, path, MAX_PATH);
    const std::wstring full(path);
    return full.substr(full.find_last_of(L"\\/") + 1);
}

bool contains(const std::vector<DWORD>& values, DWORD value) {
    return std::find(values.begin(), values.end(), value) != values.end();
}

bool listsPid(const std::vector<ProcessRecord>& processes, DWORD pid, LONG windowCount) {
    for (const ProcessRecord& process : processes) {
        if (process.pid == pid) {
            return process.windowCount == windowCount && _wcsicmp(process.name.c_str(), executableName().c_str()) == 0;
        }
    }
    return false;
}

const WindowRecord& withHandle(const std::vector<WindowRecord>& windows, HWND handle) {
    static const WindowRecord missing;
    for (const WindowRecord& window : windows) {
        if (window.handle == handle) {
            return window;
        }
    }
    return missing;
}

void testNames() {
    Backend backend = Backend::PrintWindow;
    Area area = Area::Client;
    CHECK(testbox::capture::parseBackend(L"WINDOW_DC", backend) && backend == Backend::WindowDc);
    CHECK(testbox::capture::parseBackend(L" pillow_window ", backend) && backend == Backend::WindowDc);  // 旧名
    CHECK(testbox::capture::parseBackend(L"print_window", backend) && backend == Backend::PrintWindow);
    CHECK(testbox::capture::parseBackend(L"screen_region", backend) && backend == Backend::ScreenRegion);
    CHECK(!testbox::capture::parseBackend(L"bitblt", backend));
    CHECK(testbox::capture::parseArea(L"Window", area) && area == Area::Window);
    CHECK(testbox::capture::parseArea(L"CLIENT", area) && area == Area::Client);
    CHECK(!testbox::capture::parseArea(L"fullscreen", area));
    CHECK(testbox::capture::supportsArea(Backend::WindowDc, Area::Client));
    CHECK(!testbox::capture::supportsArea(Backend::WindowDc, Area::Window));
    CHECK(testbox::capture::supportsArea(Backend::PrintWindow, Area::Window));
    CHECK(testbox::capture::supportsArea(Backend::ScreenRegion, Area::Window));
    CHECK(wcscmp(testbox::capture::backendName(Backend::ScreenRegion), L"screen_region") == 0);
    CHECK(wcscmp(testbox::capture::areaName(Area::Window), L"window") == 0);
}

void testProcesses() {
    const DWORD pid = ::GetCurrentProcessId();
    const std::wstring name = executableName();
    CHECK(_wcsicmp(testbox::capture::processName(pid).c_str(), name.c_str()) == 0);
    CHECK(testbox::capture::processName(0).empty());
    const double created = testbox::capture::processCreateTime(pid);
    CHECK(created > 1500000000.0);  // 2017 年之后的某个时刻
    CHECK(testbox::capture::processCreateTime(pid) == created);
    CHECK(testbox::capture::processCreateTime(0) == 0);

    CHECK(contains(testbox::capture::findPidsByProcessName(name), pid));
    std::wstring upper = name;
    for (auto& c : upper) {
        c = static_cast<wchar_t>(towupper(c));
    }
    CHECK(contains(testbox::capture::findPidsByProcessName(upper), pid));
    if (name.size() > 4 && _wcsicmp(name.c_str() + name.size() - 4, L".exe") == 0) {
        CHECK(contains(testbox::capture::findPidsByProcessName(name.substr(0, name.size() - 4)), pid));
    }
    CHECK(testbox::capture::findPidsByProcessName(L"   ").empty());
    CHECK(testbox::capture::findPidsByProcessName(L"no-such-process-testbox").empty());

    const std::vector<ProcessRecord> processes = testbox::capture::listProcessesWithWindows();
    for (std::size_t i = 0; i < processes.size(); ++i) {
        CHECK(!processes[i].name.empty() && processes[i].windowCount >= 1);
        if (i > 0) {
            const int byName = _wcsicmp(processes[i - 1].name.c_str(), processes[i].name.c_str());
            CHECK(byName < 0 || (byName == 0 && processes[i - 1].pid < processes[i].pid));
        }
    }
    CHECK(!listsPid(processes, pid, -1));  // 本进程现在没有窗口，不在列表里
}

void testWindows() {
    const DWORD pid = ::GetCurrentProcessId();
    CHECK(testbox::capture::listWindowsForPid(pid).empty());

    const Rect desktop = testbox::capture::desktopRect();
    CHECK(desktop.width() > 0 && desktop.height() > 0);
    CHECK(desktop.left <= 0 && desktop.top <= 0 && desktop.right > 0 && desktop.bottom > 0);  // 主显示器包含原点
    CHECK(testbox::capture::isOnDesktop(desktop));
    CHECK(!testbox::capture::isOnDesktop(Rect{desktop.right, 0, desktop.right + 10, 10}));

    // 出现在任务栏里的才算应用窗口；只带 WS_EX_NOACTIVATE 的按辅助窗口排除。
    testwindow::TestWindow app(40, 40, L"  TestBox capture test A  ", WS_POPUP, WS_EX_NOACTIVATE | WS_EX_APPWINDOW);
    testwindow::TestWindow untitled(40, 300, L"", WS_POPUP, WS_EX_NOACTIVATE | WS_EX_APPWINDOW);
    testwindow::TestWindow tool(300, 40, L"TestBox capture test B", WS_POPUP, WS_EX_NOACTIVATE | WS_EX_TOOLWINDOW);
    testwindow::TestWindow hidden(40, 500, L"TestBox capture test C", WS_POPUP, WS_EX_NOACTIVATE, false);
    const HWND handle = app.handle();
    CHECK(handle != nullptr);

    const std::vector<WindowRecord> windows = testbox::capture::listWindowsForPid(pid);
    CHECK(windows.size() == 2);  // 工具窗口和没显示的窗口都不算
    const WindowRecord& record = withHandle(windows, handle);
    CHECK(record.pid == pid);
    CHECK(record.title == L"TestBox capture test A");  // 标题两端的多余空白去掉
    CHECK(record.className == testwindow::kClassName);
    CHECK(record.rect.left == 40 && record.rect.top == 40 && record.rect.width() == testwindow::kWidth &&
          record.rect.height() == testwindow::kHeight);
    CHECK(listsPid(testbox::capture::listProcessesWithWindows(), pid, 2));

    CHECK(testbox::capture::filterByTitle(windows, L"CAPTURE").size() == 1);  // 没有标题的那个不匹配
    CHECK(testbox::capture::filterByTitle(windows, L"nothing").empty());
    CHECK(testbox::capture::filterByTitle(windows, L"").size() == 2);

    const WindowRecord info = testbox::capture::windowInfo(handle);
    CHECK(info.title == L"TestBox capture test A" && info.className == testwindow::kClassName && info.pid == pid);
    CHECK(info.rect.width() == testwindow::kWidth && info.rect.height() == testwindow::kHeight);
    std::wstring message;
    CHECK(codeOf([&] { testbox::capture::windowInfo(kNotAWindow); }, &message) == Code::WindowLost);
    CHECK(message.find(L"窗口句柄已失效") != std::wstring::npos);

    CHECK(testbox::capture::validateWindowHandle(handle, pid) == pid);
    CHECK(testbox::capture::validateWindowHandle(handle, 0) == pid);
    CHECK(codeOf([&] { testbox::capture::validateWindowHandle(handle, pid + 1); }, &message) == Code::WindowLost);
    CHECK(message.find(L"PID") != std::wstring::npos);
    CHECK(codeOf([&] { testbox::capture::validateWindowHandle(kNotAWindow, 0); }) == Code::WindowLost);

    app.destroy();
    CHECK(codeOf([&] { testbox::capture::windowInfo(handle); }) == Code::WindowLost);
}

void checkDimensions(const Frame& frame, const Rect& rect, Backend backend, Area area) {
    CHECK(frame.image.width == rect.width() && frame.image.height == rect.height());
    CHECK(frame.image.stride == testwindow::kStride);
    CHECK(frame.image.pixels.size() == static_cast<std::size_t>(testwindow::kStride) * testwindow::kHeight);
    CHECK(frame.rect.left == rect.left && frame.rect.top == rect.top && frame.rect.right == rect.right && frame.rect.bottom == rect.bottom);
    CHECK(frame.backend == backend && frame.area == area);
}

void testCapture() {
    const DWORD pid = ::GetCurrentProcessId();
    const Rect desktop = testbox::capture::desktopRect();
    testwindow::TestWindow onScreen(40, 40, L"TestBox capture test", WS_POPUP);
    const HWND handle = onScreen.handle();
    CHECK(handle != nullptr);

    // print_window：整窗口和客户区，带不带 PW_RENDERFULLCONTENT 都能画出来。
    for (const Area area : {Area::Window, Area::Client}) {
        const Frame frame = testbox::capture::capture(handle, Backend::PrintWindow, area, pid, true);
        checkDimensions(frame, testbox::capture::windowRect(handle, area), Backend::PrintWindow, area);
        CHECK(testwindow::matchesPattern(frame.image));
        CHECK(testwindow::matchesPattern(testbox::capture::capture(handle, Backend::PrintWindow, area, 0, false).image));
    }

    // window_dc：读客户区的绘图表面，只支持客户区。
    const Frame surface = testbox::capture::capture(handle, Backend::WindowDc, Area::Client, pid, true);
    checkDimensions(surface, testbox::capture::windowRect(handle, Area::Client), Backend::WindowDc, Area::Client);
    CHECK(testwindow::matchesPattern(surface.image));
    CHECK(codeOf([&] { testbox::capture::capture(handle, Backend::WindowDc, Area::Window, 0, true); }) == Code::UnsupportedArea);

    // screen_region：截桌面合成结果。测试窗口被别的窗口盖住时截到的是遮挡物，这时只核对尺寸。
    for (const Area area : {Area::Window, Area::Client}) {
        const Frame frame = testbox::capture::capture(handle, Backend::ScreenRegion, area, pid, true);
        checkDimensions(frame, testbox::capture::windowRect(handle, area), Backend::ScreenRegion, area);
        if (testwindow::isUnobstructed(handle)) {
            CHECK(testwindow::matchesPattern(frame.image));
        } else {
            std::fprintf(stderr, "note: the test window is covered, screen_region pixels were not checked\n");
        }
    }

    // 截图之前核对归属：句柄失效，或者已经不是目标进程的窗口。
    CHECK(codeOf([&] { testbox::capture::capture(handle, Backend::PrintWindow, Area::Window, pid + 1, true); }) == Code::WindowLost);
    CHECK(codeOf([&] { testbox::capture::capture(kNotAWindow, Backend::PrintWindow, Area::Window, 0, true); }) == Code::WindowLost);

    // 没显示的窗口：读屏幕表面的两个后端拒绝。PrintWindow 不拒绝，但实测得到的是整帧空白（带不带
    // PW_RENDERFULLCONTENT、整窗口还是客户区都一样），所以这里只核对尺寸：“截图成功”不等于“画面可用”。
    testwindow::TestWindow hidden(40, 40, L"TestBox hidden", WS_POPUP, WS_EX_NOACTIVATE, false);
    CHECK(codeOf([&] { testbox::capture::capture(hidden.handle(), Backend::WindowDc, Area::Client, 0, true); }) == Code::NotCapturable);
    CHECK(codeOf([&] { testbox::capture::capture(hidden.handle(), Backend::ScreenRegion, Area::Window, 0, true); }) == Code::NotCapturable);
    checkDimensions(testbox::capture::capture(hidden.handle(), Backend::PrintWindow, Area::Window, 0, true),
                    testbox::capture::windowRect(hidden.handle(), Area::Window), Backend::PrintWindow, Area::Window);

    // 最小化的窗口：三个后端都拒绝，说明里指出原因。
    testwindow::TestWindow minimized(40, 40, L"TestBox minimized");
    ::ShowWindow(minimized.handle(), SW_SHOWMINNOACTIVE);
    CHECK(::IsIconic(minimized.handle()) != FALSE);
    std::wstring minimizedMessage;
    CHECK(codeOf([&] { testbox::capture::capture(minimized.handle(), Backend::PrintWindow, Area::Window, 0, true); },
                 &minimizedMessage) == Code::NotCapturable);
    CHECK(minimizedMessage.find(L"最小化") != std::wstring::npos);
    CHECK(codeOf([&] { testbox::capture::capture(minimized.handle(), Backend::WindowDc, Area::Client, 0, true); }) ==
          Code::NotCapturable);
    CHECK(codeOf([&] { testbox::capture::capture(minimized.handle(), Backend::ScreenRegion, Area::Window, 0, true); }) ==
          Code::NotCapturable);
    minimized.destroy();

    // 在桌面范围之外的窗口：只有 PrintWindow 能取到画面，报错里要指出这条路。
    testwindow::TestWindow offScreen(desktop.right + 300, desktop.bottom + 300, L"TestBox off-screen", WS_POPUP);
    std::wstring message;
    CHECK(codeOf([&] { testbox::capture::capture(offScreen.handle(), Backend::WindowDc, Area::Client, 0, true); }, &message) ==
          Code::NotCapturable);
    CHECK(message.find(L"print_window") != std::wstring::npos);
    CHECK(codeOf([&] { testbox::capture::capture(offScreen.handle(), Backend::ScreenRegion, Area::Window, 0, true); }) == Code::NotCapturable);
    CHECK(testwindow::matchesPattern(testbox::capture::capture(offScreen.handle(), Backend::PrintWindow, Area::Window, 0, true).image));

    // 带标题栏的窗口：整窗口比客户区大，两种区域各截各的。
    testwindow::TestWindow framed(desktop.right + 300, 100, L"TestBox framed",
                                  static_cast<DWORD>(WS_OVERLAPPED | WS_CAPTION | WS_SYSMENU | WS_MINIMIZEBOX));
    const Rect whole = testbox::capture::windowRect(framed.handle(), Area::Window);
    const Rect client = testbox::capture::windowRect(framed.handle(), Area::Client);
    CHECK(whole.width() > client.width() && whole.height() > client.height());
    const Frame windowFrame = testbox::capture::capture(framed.handle(), Backend::PrintWindow, Area::Window, 0, true);
    CHECK(windowFrame.image.width == whole.width() && windowFrame.image.height == whole.height());
    const Frame clientFrame = testbox::capture::capture(framed.handle(), Backend::PrintWindow, Area::Client, 0, true);
    CHECK(clientFrame.image.width == client.width() && clientFrame.image.height == client.height());
    CHECK(clientFrame.image.stride == ((client.width() * 3 + 3) & ~3L));
    CHECK(testwindow::matchesPattern(clientFrame.image));

}

}  // namespace

namespace testsuite {

// 前提：进程已经声明了 DPI 感知（见 test_main.cpp），矩形的单位是物理像素。
void testCore() {
    testNames();
    testProcesses();
    testWindows();
    testCapture();
}

}  // namespace testsuite
