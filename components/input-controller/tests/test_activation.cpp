#include "../comlib/test_bstr.h"
#include "../comlib/test_util.h"

#include <cstdio>
#include <cstring>
#include <string>
#include <thread>

#include "../comlib/comlib.h"
#include "../comlib/dpi.h"
#include "TestBoxInput_h.h"
#include "errors.h"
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

// 取 DLL 导出的函数。DLL 已经被 COM 加载进本进程。Function 是函数类型的别名。
template <typename Function>
Function* exportOf(const char* name) {
    HMODULE module = ::GetModuleHandleW(L"TestBox.InputController.dll");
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

// 经 COM 激活真正的 TestBox.InputController.dll：测试程序的清单免注册引用同目录下的 DLL，全程不改注册表。
// 默认不发送真实输入；带 --real-input 时另外发两次位移为零的移动，确认 SendInput 这条路径在宿主进程里是通的。
void testActivation(bool realInput, comlib::DpiAwareness awarenessBefore) {
    // ---- 免注册激活 ----
    Apartment apartment(COINIT_APARTMENTTHREADED);
    CHECK(SUCCEEDED(apartment.hr));
    comlib::ComPtr<IInputController> controller;
    HRESULT hr =
        ::CoCreateInstance(CLSID_InputController, nullptr, CLSCTX_INPROC_SERVER, IID_IInputController, controller.putVoid());
    if (FAILED(hr)) {
        std::fprintf(stderr, "CoCreateInstance(CLSID_InputController) failed: 0x%08lX\n", static_cast<unsigned long>(hr));
    }
    CHECK(hr == S_OK);
    if (!controller) {
        return;
    }

    // 宿主没有声明 DPI 感知时，组件在创建对象时替它声明为 Per-Monitor V2。
    // 前提：宿主自己没有声明 Per-Monitor V2。新进程的默认状态随系统而异（有的版本是不感知，
    // Windows 11 build 26300 上实测是每显示器感知 v1），所以只排除“已经是 V2”。
    CHECK(awarenessBefore != comlib::DpiAwareness::PerMonitorV2);
    CHECK(comlib::processDpiAwareness() == comlib::DpiAwareness::PerMonitorV2);

    BSTR value = nullptr;
    CHECK(controller->get_Version(&value) == S_OK);
    CHECK(text(value) == TESTBOX_INPUT_VERSION);
    VARIANT_BOOL boolean = VARIANT_TRUE;
    CHECK(controller->get_Armed(&boolean) == S_OK && boolean == VARIANT_FALSE);  // 默认不启用输入
    CHECK(controller->get_Connected(&boolean) == S_OK && boolean == VARIANT_TRUE);  // SendInput 后端不需要设备
    LONG number = 0;
    CHECK(controller->get_KeyTableVersion(&number) == S_OK && number == TESTBOX_INPUT_KEY_TABLE_VERSION);

    // 未 arm 的动作被拒绝，不会发出输入。
    CHECK(controller->Click(BSTR_(L"left")) == INPUT_E_NOT_ARMED);
    comlib::ComPtr<IErrorInfo> info;
    CHECK(SUCCEEDED(::GetErrorInfo(0, info.put())) && info);
    BSTR description = nullptr;
    if (info) {
        info->GetDescription(&description);
    }
    CHECK(text(description).find("arms the controller") != std::string::npos);

    // arm → 释放 → disarm：这一串不发任何输入（没有按下过的键和鼠标键）。
    CHECK(controller->Arm(BSTR_(L"activation test")) == S_OK);
    CHECK(controller->get_Armed(&boolean) == S_OK && boolean == VARIANT_TRUE);
    CHECK(controller->get_ArmContext(&value) == S_OK && text(value) == "activation test");
    boolean = VARIANT_FALSE;
    CHECK(controller->ReleaseAll(&boolean) == S_OK);
    CHECK(boolean == VARIANT_TRUE);
    CHECK(controller->get_HeldKeys(nullptr) == E_POINTER);
    CHECK(controller->MoveTo(1, 1) == INPUT_E_UNSUPPORTED_OPERATION);  // 绝对移动默认关闭
    boolean = VARIANT_FALSE;
    CHECK(controller->Disarm(&boolean) == S_OK);
    CHECK(boolean == VARIANT_TRUE);
    CHECK(controller->get_Armed(&boolean) == S_OK && boolean == VARIANT_FALSE);

    {
        comlib::ComPtr<IDispatch> dispatch;
        CHECK(SUCCEEDED(controller->QueryInterface(IID_IDispatch, dispatch.putVoid())));
        OLECHAR member[] = L"Version";
        LPOLESTR names[] = {member};
        DISPID id = 0;
        CHECK(dispatch->GetIDsOfNames(IID_NULL, names, 1, 0, &id) == S_OK);
        DISPPARAMS noArgs = {};
        VARIANT result;
        ::VariantInit(&result);
        CHECK(dispatch->Invoke(id, IID_NULL, 0, DISPATCH_PROPERTYGET, &noArgs, &result, nullptr, nullptr) == S_OK);
        CHECK(result.vt == VT_BSTR && text(result.bstrVal) == TESTBOX_INPUT_VERSION);
    }

    {
        IStream* stream = nullptr;
        CHECK(::CoMarshalInterThreadInterfaceInStream(IID_IInputController, controller.get(), &stream) == S_OK);
        std::string remoteVersion;
        HRESULT remoteCall = E_FAIL;
        std::thread worker([&stream, &remoteVersion, &remoteCall] {
            const Apartment mta(COINIT_MULTITHREADED);
            remoteCall = mta.hr;
            if (FAILED(remoteCall)) {
                ::CoReleaseMarshalData(stream);
                stream->Release();
                return;
            }
            IInputController* remote = nullptr;
            remoteCall = ::CoGetInterfaceAndReleaseStream(stream, IID_IInputController, reinterpret_cast<void**>(&remote));
            if (SUCCEEDED(remoteCall)) {
                BSTR version = nullptr;
                remoteCall = remote->get_Version(&version);
                remoteVersion = text(version);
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
        CHECK(remoteVersion == TESTBOX_INPUT_VERSION);
    }

    // ---- DLL 导出与类工厂 ----
    {
        HMODULE module = ::GetModuleHandleW(L"TestBox.InputController.dll");
        CHECK(module != nullptr);
        const auto canUnloadNow = exportOf<HRESULT(WINAPI)()>("DllCanUnloadNow");
        CHECK(canUnloadNow != nullptr);
        CHECK(canUnloadNow() == S_FALSE);  // 还有活着的对象，DLL 不能卸载

        const auto getClassObject = exportOf<HRESULT(WINAPI)(REFCLSID, REFIID, void**)>("DllGetClassObject");
        CHECK(getClassObject != nullptr);
        comlib::ComPtr<IClassFactory> factory;
        CHECK(getClassObject(CLSID_InputController, IID_IClassFactory, factory.putVoid()) == S_OK);
        comlib::ComPtr<IUnknown> asUnknown;
        CHECK(getClassObject(CLSID_InputController, IID_IUnknown, asUnknown.putVoid()) == S_OK);
        comlib::ComPtr<IInputController> notAnInterface;
        CHECK(getClassObject(CLSID_InputController, IID_IInputController, notAnInterface.putVoid()) == E_NOINTERFACE);
        comlib::ComPtr<IClassFactory> unknown;
        CHECK(getClassObject(kUnknownClass, IID_IClassFactory, unknown.putVoid()) == CLASS_E_CLASSNOTAVAILABLE);
        CHECK(getClassObject(CLSID_InputController, IID_IClassFactory, nullptr) == E_POINTER);

        comlib::ComPtr<IInputController> created;
        CHECK(factory->CreateInstance(nullptr, IID_IInputController, created.putVoid()) == S_OK);
        CHECK(created->get_Version(&value) == S_OK && text(value) == TESTBOX_INPUT_VERSION);
        comlib::ComPtr<IUnknown> aggregated;
        CHECK(factory->CreateInstance(created.get(), IID_IUnknown, aggregated.putVoid()) == CLASS_E_NOAGGREGATION);
        comlib::ComPtr<IClassFactory> unsupported;
        CHECK(factory->CreateInstance(nullptr, IID_IClassFactory, unsupported.putVoid()) == E_NOINTERFACE);
        CHECK(factory->LockServer(TRUE) == S_OK);
        CHECK(canUnloadNow() == S_FALSE);
        CHECK(factory->LockServer(FALSE) == S_OK);

        // 清单和注册表里都没有的类：COM 报“没有登记”，而不是去加载别的东西。
        comlib::ComPtr<IClassFactory> missing;
        CHECK(::CoGetClassObject(kUnknownClass, CLSCTX_INPROC_SERVER, nullptr, IID_IClassFactory, missing.putVoid()) ==
              REGDB_E_CLASSNOTREG);

        created.reset();
        asUnknown.reset();
        controller.reset();
        CHECK(canUnloadNow() == S_FALSE);  // 调用方还拿着类工厂，DLL 同样不能卸载
        factory.reset();
        CHECK(canUnloadNow() == S_OK);  // 对象全部释放之后 DLL 可以卸载
    }

    if (!realInput) {
        return;
    }

    // ---- 真实输入：只发位移为零的移动，光标停在原处 ----
    CHECK(SUCCEEDED(::CoCreateInstance(CLSID_InputController, nullptr, CLSCTX_INPROC_SERVER, IID_IInputController,
                                       controller.putVoid())));
    if (!controller) {
        return;
    }
    CHECK(controller->put_MoveToEnabled(VARIANT_TRUE) == S_OK);
    CHECK(controller->Arm(BSTR_(L"real-input test")) == S_OK);
    // 使用者恰好在这时动了鼠标会让位置对不上，所以多试几次。
    bool stayed = false;
    for (int attempt = 0; attempt < 5 && !stayed; ++attempt) {
        POINT before{};
        POINT after{};
        ::GetCursorPos(&before);
        const HRESULT moved = controller->MoveRelative(0, 0);
        ::GetCursorPos(&after);
        if (moved == S_OK) {
            stayed = before.x == after.x && before.y == after.y;
        } else {
            std::fprintf(stderr, "MoveRelative(0, 0) failed: 0x%08lX\n", static_cast<unsigned long>(moved));
            break;
        }
    }
    CHECK(stayed);
    POINT cursor{};
    ::GetCursorPos(&cursor);
    const HRESULT movedTo = controller->MoveTo(cursor.x, cursor.y);  // 移到光标当前所在的位置
    if (FAILED(movedTo)) {
        std::fprintf(stderr, "MoveTo(%ld, %ld) failed: 0x%08lX\n", cursor.x, cursor.y, static_cast<unsigned long>(movedTo));
    }
    CHECK(movedTo == S_OK);
    LONG typed = -1;
    CHECK(controller->TypeText(BSTR_(L""), &typed) == S_OK && typed == 0);
    VARIANT_BOOL released = VARIANT_FALSE;
    CHECK(controller->Disarm(&released) == S_OK);
    CHECK(released == VARIANT_TRUE);
    CHECK(controller->get_ReleaseConfirmed(&released) == S_OK && released == VARIANT_TRUE);
    controller.reset();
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
        L"TestBox.InputController.1", L"TestBox.InputController",
        L"CLSID\\{545B62AE-5A1A-4387-9B7A-951740767E30}",
        L"TypeLib\\{26AF2512-D522-4521-B975-71F9462B7594}",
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
    // 登记的服务器就是这份 DLL，线程模型是 Both。
    wchar_t server[MAX_PATH] = {};
    DWORD bytes = sizeof(server);
    CHECK(::RegGetValueW(HKEY_CURRENT_USER,
                        L"Software\\Classes\\CLSID\\{545B62AE-5A1A-4387-9B7A-951740767E30}\\InprocServer32", nullptr,
                        RRF_RT_REG_SZ, nullptr, server, &bytes) == ERROR_SUCCESS);
    wchar_t module[MAX_PATH] = {};
    ::GetModuleFileNameW(::GetModuleHandleW(L"TestBox.InputController.dll"), module, MAX_PATH);
    CHECK(_wcsicmp(server, module) == 0);
    wchar_t threading[32] = {};
    bytes = sizeof(threading);
    CHECK(::RegGetValueW(HKEY_CURRENT_USER,
                        L"Software\\Classes\\CLSID\\{545B62AE-5A1A-4387-9B7A-951740767E30}\\InprocServer32",
                        L"ThreadingModel", RRF_RT_REG_SZ, nullptr, threading, &bytes) == ERROR_SUCCESS &&
          _wcsicmp(threading, L"Both") == 0);
    wchar_t currentVersion[64] = {};
    bytes = sizeof(currentVersion);
    CHECK(::RegGetValueW(HKEY_CURRENT_USER, L"Software\\Classes\\TestBox.InputController", L"CurVer", RRF_RT_REG_SZ,
                        nullptr, currentVersion, &bytes) == ERROR_SUCCESS &&
          wcscmp(currentVersion, L"TestBox.InputController.1") == 0);
    CHECK(dllInstall(FALSE, L"user") == S_OK);
    for (const wchar_t* path : keys) {
        CHECK(registered(path) == false);
    }
    CHECK(dllInstall(FALSE, L"user") == S_OK);  // 重复注销没有副作用
    CHECK(dllInstall(FALSE, L"") == S_OK);      // 也没有登记到本机（那需要管理员）：什么都没留下
}

// 宿主在 CoUninitialize 之后才放掉最后一个对象引用（解释器退出时的垃圾回收就是这样）：对象析构要停掉
// 自己的看门狗线程，这期间 COM 不能把 DLL 卸载掉，否则析构剩下的代码会跑在已经解除映射的内存里。
// 这条测试在回归时不是断言失败，而是整个进程崩溃。
void testReleaseAfterUninitialize() {
    Apartment apartment(COINIT_APARTMENTTHREADED);
    CHECK(SUCCEEDED(apartment.hr));
    comlib::ComPtr<IInputController> controller;
    CHECK(::CoCreateInstance(CLSID_InputController, nullptr, CLSCTX_INPROC_SERVER, IID_IInputController,
                             controller.putVoid()) == S_OK);
    apartment.uninitialize();
    controller.reset();
}

}  // namespace testsuite
