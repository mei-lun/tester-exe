// TestBox.InputController.dll 的导出函数：COM 的入口和登记。对象的实现在 controller_object.cpp。

#include <cwchar>

#include <objbase.h>

#include "../comlib/comlib.h"
#include "TestBoxInput_h.h"
#include "controller_object.h"

namespace {

const comlib::ClassEntry kClasses[] = {
    {&CLSID_InputController, L"TestBox.InputController.1", L"TestBox.InputController",
     L"TestBox Input Controller", &InputControllerObject::create},
};

const comlib::Server kServer = {L"TestBox.InputController", &LIBID_TestBoxInputLib, 1, 0, kClasses, 1};

}  // namespace

// 这里只记下模块句柄，并让 DLL 在进程结束前卸载不掉（见 comlib::pinModule）：加载器锁里不能调用 COM，
// 缓存的释放放在 DllCanUnloadNow 里（见 comlib::canUnloadNow）。
BOOL WINAPI DllMain(HINSTANCE instance, DWORD reason, LPVOID /*reserved*/) {
    if (reason == DLL_PROCESS_ATTACH) {
        comlib::setModuleInstance(instance);
        comlib::pinModule();
    }
    return TRUE;
}

extern "C" HRESULT WINAPI DllGetClassObject(REFCLSID clsid, REFIID riid, void** ppv) {
    return comlib::getClassObject(kServer, clsid, riid, ppv);
}

extern "C" HRESULT WINAPI DllCanUnloadNow() {
    return comlib::canUnloadNow();
}

extern "C" HRESULT WINAPI DllRegisterServer() {
    return comlib::registerServer(kServer, true, false);
}

extern "C" HRESULT WINAPI DllUnregisterServer() {
    return comlib::registerServer(kServer, false, false);
}

// regsvr32 /n /i:user 会带着 "user" 参数调用这里：登记到当前用户，不需要管理员权限。
extern "C" HRESULT WINAPI DllInstall(BOOL install, LPCWSTR commandLine) {
    const bool perUser = commandLine != nullptr && std::wcsstr(commandLine, L"user") != nullptr;
    return comlib::registerServer(kServer, install != FALSE, perUser);
}
