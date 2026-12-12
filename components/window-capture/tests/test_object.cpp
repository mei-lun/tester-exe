#include <algorithm>
#include <cstdio>
#include <string>
#include <vector>

#include <windows.h>

#include "../comlib/test_bstr.h"
#include "../comlib/test_util.h"
#include "TestBoxWindowCapture_h.h"
#include "capture_object.h"
#include "errors.h"
#include "test_window.h"
#include "version.h"

namespace {

using capturecom::WindowCaptureObject;

std::string text(BSTR value) {
    const std::string result = comlib::narrow(comlib::bstrToString(value));
    ::SysFreeString(value);
    return result;
}

// 读出对象数组（调用后数组被销毁），每个元素带一个引用。
std::vector<comlib::ComPtr<IDispatch>> objects(SAFEARRAY* array) {
    std::vector<comlib::ComPtr<IDispatch>> result;
    LONG lower = 0;
    LONG upper = -1;
    if (array != nullptr) {
        ::SafeArrayGetLBound(array, 1, &lower);
        ::SafeArrayGetUBound(array, 1, &upper);
    }
    for (LONG index = lower; index <= upper; ++index) {
        VARIANT element;
        ::VariantInit(&element);
        CHECK(SUCCEEDED(::SafeArrayGetElement(array, &index, &element)) && element.vt == VT_DISPATCH);
        result.push_back(comlib::ComPtr<IDispatch>(element.pdispVal));
    }
    ::SafeArrayDestroy(array);
    return result;
}

std::vector<std::int32_t> numbers(SAFEARRAY* array) {
    std::vector<std::int32_t> result;
    CHECK(comlib::readLongArray(array, result));
    ::SafeArrayDestroy(array);
    return result;
}

// 失败返回之后读出组件留下的错误说明；没有错误信息时返回空串。
std::string lastError() {
    comlib::ComPtr<IErrorInfo> info;
    if (FAILED(::GetErrorInfo(0, info.put())) || !info) {
        return {};
    }
    BSTR description = nullptr;
    info->GetDescription(&description);
    return comlib::narrow(comlib::bstrToString(description));
}

std::wstring executableName() {
    wchar_t path[MAX_PATH] = {};
    ::GetModuleFileNameW(nullptr, path, MAX_PATH);
    const std::wstring full(path);
    return full.substr(full.find_last_of(L"\\/") + 1);
}

hyper handleOf(HWND handle) {
    return static_cast<hyper>(reinterpret_cast<INT_PTR>(handle));
}

// 晚绑定：查成员编号，再调用。参数顺序与 rgvarg 一致（rgvarg[0] 是最后一个参数）。
HRESULT invokeLate(IDispatch* dispatch, const wchar_t* member, WORD flags, DISPPARAMS* arguments, VARIANT* result,
                   EXCEPINFO* exception) {
    LPOLESTR names[] = {const_cast<LPOLESTR>(member)};
    DISPID id = 0;
    HRESULT hr = dispatch->GetIDsOfNames(IID_NULL, names, 1, 0, &id);
    if (FAILED(hr)) {
        return hr;
    }
    return dispatch->Invoke(id, IID_NULL, 0, flags, arguments, result, exception, nullptr);
}

void testFacade() {
    comlib::ComPtr<IWindowCapture> capture;
    CHECK(WindowCaptureObject::create(IID_IWindowCapture, capture.putVoid()) == S_OK);
    CHECK(WindowCaptureObject::create(IID_IWindowCapture, nullptr) == E_POINTER);
    comlib::ComPtr<IWindowCapture> notThisInterface;  // putVoid() 会先放掉指针，所以不能拿 capture 来探测
    CHECK(WindowCaptureObject::create(IID_IWindowTarget, notThisInterface.putVoid()) == E_NOINTERFACE);  // 值对象的接口
    comlib::ComPtr<IUnknown> other;
    CHECK(WindowCaptureObject::create(IID_IUnknown, other.putVoid()) == S_OK && other);

    BSTR value = nullptr;
    CHECK(capture->get_Version(&value) == S_OK && text(value) == TESTBOX_CAPTURE_VERSION);
    CHECK(capture->get_Version(nullptr) == E_POINTER);

    SAFEARRAY* array = nullptr;
    CHECK(capture->get_DesktopRect(&array) == S_OK);
    const std::vector<std::int32_t> desktop = numbers(array);
    const testbox::capture::Rect expected = testbox::capture::desktopRect();
    CHECK(desktop.size() == 4 && desktop[0] == expected.left && desktop[1] == expected.top && desktop[2] == expected.right &&
          desktop[3] == expected.bottom);
    CHECK(capture->get_DesktopRect(nullptr) == E_POINTER);

    const DWORD pid = ::GetCurrentProcessId();
    CHECK(capture->ListWindowsForPid(static_cast<LONG>(pid), &array) == S_OK && objects(array).empty());
    CHECK(capture->ListWindowsForPid(static_cast<LONG>(pid), nullptr) == E_POINTER);

    testwindow::TestWindow app(40, 40, L"TestBox capture facade", WS_POPUP, WS_EX_NOACTIVATE | WS_EX_APPWINDOW);
    testwindow::TestWindow untitled(40, 300, L"", WS_POPUP, WS_EX_NOACTIVATE | WS_EX_APPWINDOW);
    const hyper handle = handleOf(app.handle());

    CHECK(capture->ListWindowsForPid(static_cast<LONG>(pid), &array) == S_OK);
    std::vector<comlib::ComPtr<IDispatch>> windows = objects(array);
    CHECK(windows.size() == 2);
    comlib::ComPtr<IWindowInfo> info;
    CHECK(SUCCEEDED(windows.empty() ? E_POINTER : windows[0]->QueryInterface(IID_IWindowInfo, info.putVoid())));
    hyper found = 0;
    LONG number = 0;
    CHECK(info->get_Handle(&found) == S_OK && (found == handle || found == handleOf(untitled.handle())));
    CHECK(info->get_Pid(&number) == S_OK && number == static_cast<LONG>(pid));
    CHECK(info->get_ClassName(&value) == S_OK && text(value) == "TestBoxCaptureTestWindow");
    CHECK(info->get_Width(&number) == S_OK && number == testwindow::kWidth);
    CHECK(info->get_Height(&number) == S_OK && number == testwindow::kHeight);
    CHECK(info->get_Left(&number) == S_OK && number == 40 && info->get_Top(&number) == S_OK && number >= 40);

    CHECK(capture->FindWindowsByTitle(static_cast<LONG>(pid), BSTR_(L"capture FACADE"), &array) == S_OK);
    windows = objects(array);
    CHECK(windows.size() == 1);
    CHECK(capture->FindWindowsByTitle(static_cast<LONG>(pid), BSTR_(L"nope"), &array) == S_OK && objects(array).empty());
    CHECK(capture->FindWindowsByTitle(static_cast<LONG>(pid), nullptr, &array) == S_OK && objects(array).size() == 2);

    info.reset();
    CHECK(capture->GetWindowInfo(handle, info.put()) == S_OK);
    CHECK(info->get_Title(&value) == S_OK && text(value) == "TestBox capture facade");
    CHECK(info->get_DisplayTitle(&value) == S_OK && text(value) == "TestBox capture facade");
    info.reset();
    CHECK(capture->GetWindowInfo(handleOf(untitled.handle()), info.put()) == S_OK);
    CHECK(info->get_Title(&value) == S_OK && text(value).empty());
    CHECK(info->get_DisplayTitle(&value) == S_OK && text(value) == "TestBoxCaptureTestWindow (hwnd=" + std::to_string(reinterpret_cast<UINT_PTR>(untitled.handle())) + ")");
    CHECK(capture->GetWindowInfo(handle, nullptr) == E_POINTER);
    info.reset();
    CHECK(capture->GetWindowInfo(static_cast<hyper>(-5), info.put()) == CAPTURE_E_WINDOW_LOST && !info);
    CHECK(lastError().find("窗口句柄已失效") != std::string::npos);
    comlib::ComPtr<ISupportErrorInfo> support;
    CHECK(SUCCEEDED(capture->QueryInterface(IID_ISupportErrorInfo, support.putVoid())));
    CHECK(support->InterfaceSupportsErrorInfo(IID_IWindowCapture) == S_OK);
    CHECK(support->InterfaceSupportsErrorInfo(IID_IWindowInfo) == S_FALSE);

    CHECK(capture->FindPidsByProcessName(BSTR_(L"no-such-process-testbox"), &array) == S_OK && numbers(array).empty());
    const std::wstring name = executableName();
    std::vector<std::int32_t> pids;
    if (name.size() > 4 && _wcsicmp(name.c_str() + name.size() - 4, L".exe") == 0) {
        const comlib::Bstr withoutSuffix(name.substr(0, name.size() - 4));
        CHECK(capture->FindPidsByProcessName(withoutSuffix.get(), &array) == S_OK);
        pids = numbers(array);
    }
    CHECK(std::find(pids.begin(), pids.end(), static_cast<std::int32_t>(pid)) != pids.end());
    CHECK(capture->ListProcessesWithWindows(&array) == S_OK);
    std::vector<comlib::ComPtr<IDispatch>> processes = objects(array);
    LONG windowCount = 0;
    for (const auto& process : processes) {
        comlib::ComPtr<IProcessInfo> item;
        CHECK(SUCCEEDED(process->QueryInterface(IID_IProcessInfo, item.putVoid())));
        LONG itemPid = 0;
        CHECK(item->get_Pid(&itemPid) == S_OK && item->get_WindowCount(&number) == S_OK);
        if (itemPid == static_cast<LONG>(pid)) {
            windowCount = number;
            CHECK(item->get_Name(&value) == S_OK && _wcsicmp(comlib::bstrToString(value).c_str(), name.c_str()) == 0);
        }
    }
    CHECK(windowCount == 1);  // 没有标题的窗口不计入（见 ListProcessesWithWindows）
    CHECK(capture->GetProcessName(static_cast<LONG>(pid), &value) == S_OK && _wcsicmp(comlib::bstrToString(value).c_str(), name.c_str()) == 0);
    CHECK(capture->GetProcessName(0, &value) == S_OK && text(value).empty());
    DOUBLE created = 0;
    CHECK(capture->GetProcessCreateTime(static_cast<LONG>(pid), &created) == S_OK && created > 1500000000.0);
    DOUBLE none = 0;
    CHECK(capture->GetProcessCreateTime(0, &none) == S_OK && none == 0);  // 不能动 created：下面还要拿它比对

    // 目标：记下句柄、PID 和进程创建时间，之后每次截图之前核对。
    comlib::ComPtr<IWindowTarget> target;
    CHECK(capture->CreateTarget(handle, static_cast<LONG>(pid), target.put()) == S_OK);
    hyper targetHandle = 0;
    DOUBLE targetCreated = 0;
    CHECK(target->get_Handle(&targetHandle) == S_OK && targetHandle == handle);
    CHECK(target->get_Pid(&number) == S_OK && number == static_cast<LONG>(pid));
    CHECK(target->get_CreateTime(&targetCreated) == S_OK && targetCreated == created);
    CHECK(target->Validate() == S_OK);
    comlib::ComPtr<IWindowTarget> currentOwner;
    CHECK(capture->CreateTarget(handle, 0, currentOwner.put()) == S_OK);  // pid 为 0：取当前所属的进程
    CHECK(currentOwner->get_Pid(&number) == S_OK && number == static_cast<LONG>(pid));
    CHECK(capture->CreateTarget(handle, static_cast<LONG>(pid) + 1, nullptr) == E_POINTER);
    comlib::ComPtr<IWindowTarget> wrongOwner;
    CHECK(capture->CreateTarget(handle, static_cast<LONG>(pid) + 1, wrongOwner.put()) == CAPTURE_E_WINDOW_LOST && !wrongOwner);
    CHECK(lastError().find("PID") != std::string::npos);
    LONG owner = 0;
    CHECK(capture->ValidateWindow(handle, static_cast<LONG>(pid), &owner) == S_OK && owner == static_cast<LONG>(pid));
    CHECK(capture->ValidateWindow(handle, 0, &owner) == S_OK && owner == static_cast<LONG>(pid));
    CHECK(capture->ValidateWindow(handle, static_cast<LONG>(pid) + 1, &owner) == CAPTURE_E_WINDOW_LOST);
    app.destroy();
    CHECK(target->Validate() == CAPTURE_E_WINDOW_LOST);  // 窗口没了，目标随之失效
    CHECK(lastError().find("窗口句柄已失效") != std::string::npos);

    // ---- 截图 ----
    testwindow::TestWindow window(40, 40, L"TestBox capture", WS_POPUP);
    testwindow::TestWindow hidden(40, 40, L"TestBox hidden", WS_POPUP, WS_EX_NOACTIVATE, false);
    const hyper live = handleOf(window.handle());
    comlib::ComPtr<ICapturedFrame> frame;
    CHECK(capture->Capture(live, BSTR_(L"PRINT_WINDOW"), BSTR_(L"CLIENT"), 0, VARIANT_TRUE, frame.put()) == S_OK);
    CHECK(frame->get_Width(&number) == S_OK && number == testwindow::kWidth);
    CHECK(frame->get_Height(&number) == S_OK && number == testwindow::kHeight);
    CHECK(frame->get_Stride(&number) == S_OK && number == testwindow::kStride);
    CHECK(frame->get_Left(&number) == S_OK && number == 40 && frame->get_Top(&number) == S_OK && number == 40);
    CHECK(frame->get_Right(&number) == S_OK && number == 40 + testwindow::kWidth);
    CHECK(frame->get_Bottom(&number) == S_OK && number == 40 + testwindow::kHeight);
    CHECK(frame->get_Backend(&value) == S_OK && text(value) == "print_window");
    CHECK(frame->get_Area(&value) == S_OK && text(value) == "client");
    CHECK(frame->get_Pixels(nullptr) == E_POINTER);
    array = nullptr;
    CHECK(frame->get_Pixels(&array) == S_OK);
    CHECK(array->cbElements == 1 && array->rgsabound[0].cElements == static_cast<ULONG>(testwindow::kStride) * testwindow::kHeight);
    BYTE* bytes = nullptr;
    CHECK(SUCCEEDED(::SafeArrayAccessData(array, reinterpret_cast<void**>(&bytes))));
    testbox::capture::Image image;
    image.width = testwindow::kWidth;
    image.height = testwindow::kHeight;
    image.stride = testwindow::kStride;
    image.pixels.assign(bytes, bytes + testwindow::kStride * testwindow::kHeight);
    CHECK(testwindow::matchesPattern(image));
    ::SafeArrayUnaccessData(array);
    ::SafeArrayDestroy(array);

    // 各个参数的默认值：区域 window、不核对 PID、带 PW_RENDERFULLCONTENT。
    frame.reset();
    CHECK(capture->Capture(live, BSTR_(L"window_dc"), BSTR_(L"client"), 0, VARIANT_TRUE, frame.put()) == S_OK);
    CHECK(frame->get_Width(&number) == S_OK && number == testwindow::kWidth);

    frame.reset();
    CHECK(capture->Capture(live, BSTR_(L"nope"), BSTR_(L"window"), 0, VARIANT_TRUE, frame.put()) == CAPTURE_E_UNSUPPORTED_BACKEND && !frame);
    CHECK(lastError().find("window_dc, print_window, screen_region") != std::string::npos);
    CHECK(capture->Capture(live, BSTR_(L"window_dc"), BSTR_(L"window"), 0, VARIANT_TRUE, frame.put()) == CAPTURE_E_UNSUPPORTED_AREA);
    CHECK(capture->Capture(live, BSTR_(L"print_window"), BSTR_(L"screen"), 0, VARIANT_TRUE, frame.put()) == CAPTURE_E_UNSUPPORTED_AREA);
    CHECK(capture->Capture(live, BSTR_(L"print_window"), BSTR_(L"window"), static_cast<LONG>(pid) + 1, VARIANT_TRUE, frame.put()) ==
          CAPTURE_E_WINDOW_LOST);
    CHECK(capture->Capture(handleOf(hidden.handle()), BSTR_(L"screen_region"), BSTR_(L"window"), 0, VARIANT_TRUE, frame.put()) ==
          CAPTURE_E_NOT_CAPTURABLE);
    CHECK(capture->Capture(live, BSTR_(L"print_window"), BSTR_(L"window"), 0, VARIANT_TRUE, nullptr) == E_POINTER);
    CHECK(capture->Capture(live, nullptr, BSTR_(L"window"), 0, VARIANT_TRUE, frame.put()) == CAPTURE_E_UNSUPPORTED_BACKEND);

    // 存成 BMP。
    wchar_t temporary[MAX_PATH] = {};
    ::GetTempPathW(MAX_PATH, temporary);
    const std::wstring path = std::wstring(temporary) + L"testbox-capture-test.bmp";
    frame.reset();
    CHECK(capture->Capture(live, BSTR_(L"print_window"), BSTR_(L"window"), 0, VARIANT_TRUE, frame.put()) == S_OK);
    BSTR pathValue = ::SysAllocString(path.c_str());
    CHECK(frame->SaveAsBmp(pathValue) == S_OK);
    ::SysFreeString(pathValue);
    HANDLE file = ::CreateFileW(path.c_str(), GENERIC_READ, FILE_SHARE_READ, nullptr, OPEN_EXISTING, 0, nullptr);
    CHECK(file != INVALID_HANDLE_VALUE);
    if (file != INVALID_HANDLE_VALUE) {
        BYTE header[54] = {};
        DWORD read = 0;
        CHECK(::ReadFile(file, header, sizeof(header), &read, nullptr) && read == sizeof(header));
        CHECK(header[0] == 'B' && header[1] == 'M');
        CHECK(::GetFileSize(file, nullptr) == sizeof(header) + static_cast<DWORD>(testwindow::kStride) * testwindow::kHeight);
        ::CloseHandle(file);
    }
    CHECK(::DeleteFileW(path.c_str()) == TRUE);
    CHECK(frame->SaveAsBmp(BSTR_(L"")) == E_INVALIDARG);
    CHECK(frame->SaveAsBmp(BSTR_(L"C:\\testbox-no-such-directory\\frame.bmp")) == CAPTURE_E_FAILED);

    // ---- IDispatch：晚绑定（脚本语言）走这条路径 ----
    comlib::ComPtr<IDispatch> dispatch;
    CHECK(SUCCEEDED(capture->QueryInterface(IID_IDispatch, dispatch.putVoid())));
    VARIANT result;
    ::VariantInit(&result);
    DISPPARAMS noArgs = {};
    EXCEPINFO exception = {};
    CHECK(invokeLate(dispatch.get(), L"Version", DISPATCH_PROPERTYGET | DISPATCH_METHOD, &noArgs, &result, &exception) == S_OK);
    CHECK(result.vt == VT_BSTR && text(result.bstrVal) == TESTBOX_CAPTURE_VERSION);
    ::VariantClear(&result);
    OLECHAR unknown[] = L"NoSuchMember";
    LPOLESTR unknownName[] = {unknown};
    DISPID unknownId = 0;
    CHECK(dispatch->GetIDsOfNames(IID_NULL, unknownName, 1, 0, &unknownId) == DISP_E_UNKNOWNNAME);

    // 带默认值的参数可以省略；给出来的参数排在 rgvarg 里，最后一个参数在最前面。
    VARIANT arguments[2];
    ::VariantInit(&arguments[0]);
    arguments[0].vt = VT_BSTR;
    arguments[0].bstrVal = ::SysAllocString(L"print_window");
    ::VariantInit(&arguments[1]);
    arguments[1].vt = VT_I8;
    arguments[1].llVal = live;
    DISPPARAMS captureArgs = {arguments, nullptr, 2, 0};
    ::VariantInit(&result);
    CHECK(invokeLate(dispatch.get(), L"Capture", DISPATCH_METHOD, &captureArgs, &result, &exception) == S_OK);
    CHECK(result.vt == VT_DISPATCH && result.pdispVal != nullptr);
    comlib::ComPtr<IDispatch> lateFrame = comlib::ComPtr<IDispatch>(result.pdispVal);  // 接管 result 里的那一个引用
    result.vt = VT_EMPTY;
    ::VariantClear(&arguments[0]);
    ::VariantClear(&arguments[1]);
    ::VariantInit(&result);
    CHECK(invokeLate(lateFrame.get(), L"Width", DISPATCH_PROPERTYGET | DISPATCH_METHOD, &noArgs, &result, &exception) == S_OK);
    CHECK(result.vt == VT_I4 && result.lVal == testwindow::kWidth);
    ::VariantClear(&result);
    ::VariantInit(&result);
    CHECK(invokeLate(lateFrame.get(), L"Area", DISPATCH_PROPERTYGET | DISPATCH_METHOD, &noArgs, &result, &exception) == S_OK);
    CHECK(result.vt == VT_BSTR && text(result.bstrVal) == "window");
    ::VariantClear(&result);
}

}  // namespace

namespace testsuite {

// 在测试进程里直接创建对象（不经 COM 激活），核对 COM 门面本身。
void testObject() {
    testFacade();
}

}  // namespace testsuite
