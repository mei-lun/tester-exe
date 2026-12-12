#include "../comlib/test_bstr.h"
#include "../comlib/test_util.h"

#include <cstdio>
#include <cstring>
#include <string>
#include <thread>

#include "../comlib/comlib.h"
#include "../comlib/dpi.h"
#include "TestBoxWindowCapture_h.h"
#include "errors.h"
#include "test_window.h"
#include "version.h"

namespace {

struct Apartment {
    explicit Apartment(COINIT mode) : hr(::CoInitializeEx(nullptr, mode)) {}
    ~Apartment() { uninitialize(); }
    // 可以提前结束单元（之后本线程不再调用 COM）；析构时不会重复做。
    void uninitialize() {
        if (active && SUCCEEDED(hr)) {
            active = false;
            ::CoUninitialize();
        }
    }
    Apartment(const Apartment&) = delete;
    Apartment& operator=(const Apartment&) = delete;
    bool active = true;
    const HRESULT hr;
};

std::string text(BSTR value) {
    const std::string result = comlib::narrow(comlib::bstrToString(value));
    ::SysFreeString(value);
    return result;
}

hyper handleOf(HWND handle) {
    return static_cast<hyper>(reinterpret_cast<INT_PTR>(handle));
}

// 取 DLL 导出的函数。DLL 已经被 COM 加载进本进程。Function 是函数类型的别名。
template <typename Function>
Function* exportOf(const char* name) {
    HMODULE module = ::GetModuleHandleW(L"TestBox.WindowCapture.dll");
    if (module == nullptr) {
        return nullptr;
    }
    void* address = reinterpret_cast<void*>(::GetProcAddress(module, name));
    Function* function = nullptr;
    static_assert(sizeof(function) == sizeof(address), "function pointers have the size of a data pointer");
    std::memcpy(&function, &address, sizeof(function));
    return function;
}

// 一个不存在的类：免注册清单里没有它，注册表里也不会有。
constexpr CLSID kUnknownClass = {0x0f1e2d3c, 0x4b5a, 0x6978, {0x87, 0x96, 0xa5, 0xb4, 0xc3, 0xd2, 0xe1, 0xf0}};

}  // namespace

namespace testsuite {

// 经 COM 激活真正的 TestBox.WindowCapture.dll：测试程序的清单免注册引用同目录下的 DLL，全程不改注册表。
// 测试窗口不抢焦点，用完立刻销毁；截图不改变桌面上任何东西。
void testActivation() {
    Apartment apartment(COINIT_APARTMENTTHREADED);
    CHECK(SUCCEEDED(apartment.hr));
    comlib::ComPtr<IWindowCapture> capture;
    HRESULT hr =
        ::CoCreateInstance(CLSID_WindowCapture, nullptr, CLSCTX_INPROC_SERVER, IID_IWindowCapture, capture.putVoid());
    if (FAILED(hr)) {
        std::fprintf(stderr, "CoCreateInstance(CLSID_WindowCapture) failed: 0x%08lX\n", static_cast<unsigned long>(hr));
    }
    CHECK(hr == S_OK);
    if (!capture) {
        return;
    }
    // 组件替宿主声明了 Per-Monitor V2（测试进程为了跑核心测试本来也这样声明了，见 test_main.cpp）。
    CHECK(comlib::processDpiAwareness() == comlib::DpiAwareness::PerMonitorV2);

    BSTR value = nullptr;
    CHECK(capture->get_Version(&value) == S_OK && text(value) == TESTBOX_CAPTURE_VERSION);

    testwindow::TestWindow window(40, 40, L"TestBox activation", WS_POPUP);
    comlib::ComPtr<ICapturedFrame> frame;
    CHECK(capture->Capture(handleOf(window.handle()), BSTR_(L"window_dc"), BSTR_(L"client"), 0, VARIANT_TRUE, frame.put()) ==
          S_OK);
    LONG width = 0;
    CHECK(frame->get_Width(&width) == S_OK && width == testwindow::kWidth);
    frame.reset();
    // 失败的 HRESULT 和错误说明从 DLL 里原样带到调用方。
    CHECK(capture->Capture(handleOf(window.handle()), BSTR_(L"window_dc"), BSTR_(L"window"), 0, VARIANT_TRUE, frame.put()) ==
          CAPTURE_E_UNSUPPORTED_AREA);
    comlib::ComPtr<IErrorInfo> info;
    BSTR description = nullptr;
    CHECK(SUCCEEDED(::GetErrorInfo(0, info.put())) && info);
    if (info) {
        info->GetDescription(&description);
    }
    CHECK(comlib::narrow(comlib::bstrToString(description)).find("window_dc") != std::string::npos);
    // 宿主靠 ISupportErrorInfo 判断要不要去取错误说明：从经 COM 激活出来的对象上必须查得到。
    comlib::ComPtr<ISupportErrorInfo> support;
    CHECK(SUCCEEDED(capture->QueryInterface(IID_ISupportErrorInfo, support.putVoid())) && support &&
          support->InterfaceSupportsErrorInfo(IID_IWindowCapture) == S_OK);

    // 晚绑定：脚本语言经类型库调用。
    comlib::ComPtr<IDispatch> dispatch;
    CHECK(SUCCEEDED(capture->QueryInterface(IID_IDispatch, dispatch.putVoid())));
    OLECHAR versionText[] = L"Version";
    LPOLESTR names[] = {versionText};
    DISPID id = 0;
    CHECK(dispatch->GetIDsOfNames(IID_NULL, names, 1, 0, &id) == S_OK);
    DISPPARAMS noArgs = {};
    VARIANT result;
    ::VariantInit(&result);
    CHECK(dispatch->Invoke(id, IID_NULL, 0, DISPATCH_PROPERTYGET, &noArgs, &result, nullptr, nullptr) == S_OK);
    CHECK(result.vt == VT_BSTR && text(result.bstrVal) == TESTBOX_CAPTURE_VERSION);

    // 跨单元：另一个单元（MTA 线程）经代理调用。截到的帧也是经代理交回去的。
    IStream* stream = nullptr;
    CHECK(::CoMarshalInterThreadInterfaceInStream(IID_IWindowCapture, capture.get(), &stream) == S_OK);
    std::string remoteVersion;
    LONG remoteWidth = 0;
    HRESULT remoteCall = E_FAIL;
    std::thread worker([&stream, &remoteVersion, &remoteWidth, &remoteCall, &window] {
        const Apartment mta(COINIT_MULTITHREADED);
        remoteCall = mta.hr;
        if (FAILED(remoteCall)) {
            ::CoReleaseMarshalData(stream);
            stream->Release();
            return;
        }
        IWindowCapture* remote = nullptr;
        remoteCall = ::CoGetInterfaceAndReleaseStream(stream, IID_IWindowCapture, reinterpret_cast<void**>(&remote));
        if (SUCCEEDED(remoteCall)) {
            BSTR version = nullptr;
            remoteCall = remote->get_Version(&version);
            remoteVersion = text(version);
            ICapturedFrame* remoteFrame = nullptr;
            remoteCall = remote->Capture(handleOf(window.handle()), BSTR_(L"print_window"), BSTR_(L"client"), 0, VARIANT_TRUE,
                                         &remoteFrame);
            if (SUCCEEDED(remoteCall)) {
                remoteCall = remoteFrame->get_Width(&remoteWidth);
                remoteFrame->Release();
            }
            remote->Release();
        }
    });
    // 对象住在 STA 里：本线程必须泵消息，另一个单元的调用才进得来。干等 join() 会死锁。
    const HANDLE done = static_cast<HANDLE>(worker.native_handle());
    MSG message;
    while (::WaitForSingleObject(done, 5) != WAIT_OBJECT_0) {
        while (::PeekMessageW(&message, nullptr, 0, 0, PM_REMOVE)) {
            ::TranslateMessage(&message);
            ::DispatchMessageW(&message);
        }
    }
    worker.join();
    if (FAILED(remoteCall)) {
        std::fprintf(stderr, "cross-apartment call failed: 0x%08lX\n", static_cast<unsigned long>(remoteCall));
    }
    CHECK(remoteCall == S_OK);
    CHECK(remoteVersion == TESTBOX_CAPTURE_VERSION);
    CHECK(remoteWidth == testwindow::kWidth);
    window.destroy();

    // ---- DLL 导出与类工厂 ----
    const auto canUnloadNow = exportOf<HRESULT(WINAPI)()>("DllCanUnloadNow");
    CHECK(canUnloadNow != nullptr && canUnloadNow() == S_FALSE);  // 还有活着的对象，DLL 不能卸载
    const auto getClassObject = exportOf<HRESULT(WINAPI)(REFCLSID, REFIID, void**)>("DllGetClassObject");
    CHECK(getClassObject != nullptr);
    comlib::ComPtr<IClassFactory> factory;
    CHECK(getClassObject(CLSID_WindowCapture, IID_IClassFactory, factory.putVoid()) == S_OK);
    comlib::ComPtr<IWindowCapture> created;
    CHECK(factory->CreateInstance(nullptr, IID_IWindowCapture, created.putVoid()) == S_OK);
    BSTR createdVersion = nullptr;
    CHECK(created->get_Version(&createdVersion) == S_OK && text(createdVersion) == TESTBOX_CAPTURE_VERSION);
    comlib::ComPtr<IUnknown> aggregated;
    CHECK(factory->CreateInstance(created.get(), IID_IUnknown, aggregated.putVoid()) == CLASS_E_NOAGGREGATION);
    CHECK(factory->LockServer(TRUE) == S_OK && canUnloadNow() == S_FALSE);
    CHECK(factory->LockServer(FALSE) == S_OK);
    // 清单和注册表里都没有的类：COM 报“没有登记”，而不是去加载别的东西。
    comlib::ComPtr<IClassFactory> missing;
    CHECK(getClassObject(kUnknownClass, IID_IClassFactory, missing.putVoid()) == CLASS_E_CLASSNOTAVAILABLE);
    CHECK(::CoGetClassObject(kUnknownClass, CLSCTX_INPROC_SERVER, nullptr, IID_IClassFactory, missing.putVoid()) ==
          REGDB_E_CLASSNOTREG);
    created.reset();
    capture.reset();
    dispatch.reset();  // 它和 support 都还持有对象上的引用
    support.reset();
    CHECK(canUnloadNow() == S_FALSE);  // 调用方还拿着类工厂
    factory.reset();
    CHECK(canUnloadNow() == S_OK);  // 对象全部释放之后 DLL 可以卸载
}

// 宿主在 CoUninitialize 之后才放掉最后一个对象引用（解释器退出时的垃圾回收就是这样）。
// 这条测试在回归时不是断言失败，而是整个进程崩溃，见 comlib::pinModule。
void testReleaseAfterUninitialize() {
    Apartment apartment(COINIT_APARTMENTTHREADED);
    CHECK(SUCCEEDED(apartment.hr));
    comlib::ComPtr<IWindowCapture> capture;
    CHECK(::CoCreateInstance(CLSID_WindowCapture, nullptr, CLSCTX_INPROC_SERVER, IID_IWindowCapture, capture.putVoid()) == S_OK);
    apartment.uninitialize();
    capture.reset();
}

// 可选（--register）：按用户登记到注册表（HKCU\Software\Classes，不需要管理员）再注销，检查登记和
// 清理是否对称。只在显式要求时做，因为它会写注册表；结束时恢复原状。
void testRegistrationRoundTrip() {
    const auto dllInstall = exportOf<HRESULT(WINAPI)(BOOL, LPCWSTR)>("DllInstall");
    CHECK(dllInstall != nullptr);
    if (!dllInstall) {
        return;
    }
    const wchar_t* keys[] = {
        L"TestBox.WindowCapture.1", L"TestBox.WindowCapture",
        L"CLSID\\{6D42D85A-E5F4-4E54-A8B1-A0C3D37C705C}",
        L"TypeLib\\{AB1B92D8-77F8-4E68-8B02-42B02C86C03D}",
    };
    const auto registered = [](const wchar_t* path) {
        HKEY key = nullptr;
        const std::wstring full = std::wstring(L"Software\\Classes\\") + path;
        if (::RegOpenKeyExW(HKEY_CURRENT_USER, full.c_str(), 0, KEY_READ, &key) == ERROR_SUCCESS) {
            ::RegCloseKey(key);
            return true;
        }
        return false;
    };
    for (const wchar_t* path : keys) {
        CHECK(registered(path) == false);  // 前提：没有登记过
    }
    CHECK(dllInstall(TRUE, L"user") == S_OK);
    for (const wchar_t* path : keys) {
        CHECK(registered(path));
    }
    wchar_t server[MAX_PATH] = {};
    DWORD bytes = sizeof(server);
    CHECK(::RegGetValueW(HKEY_CURRENT_USER, L"Software\\Classes\\CLSID\\{6D42D85A-E5F4-4E54-A8B1-A0C3D37C705C}\\InprocServer32",
                        nullptr, RRF_RT_REG_SZ, nullptr, server, &bytes) == ERROR_SUCCESS);
    wchar_t module[MAX_PATH] = {};
    ::GetModuleFileNameW(::GetModuleHandleW(L"TestBox.WindowCapture.dll"), module, MAX_PATH);
    CHECK(_wcsicmp(server, module) == 0);
    CHECK(dllInstall(FALSE, L"user") == S_OK);
    for (const wchar_t* path : keys) {
        CHECK(registered(path) == false);
    }
    CHECK(dllInstall(FALSE, L"user") == S_OK);  // 重复注销没有副作用
    CHECK(dllInstall(FALSE, L"") == S_OK);      // 也没有登记到本机（那需要管理员）：什么都没留下
}

}  // namespace testsuite
