#pragma once

// IWindowCapture 和它交出来的值对象（窗口、进程、目标、帧）的 COM 实现。COM 的类工厂走
// WindowCaptureObject::create()；单元测试直接链接本文件。

#include <atomic>
#include <string>

#include "TestBoxWindowCapture_h.h"
#include "capture_core.h"
#include "comlib.h"

namespace capturecom {

// 双接口对象共用的部分：引用计数、QueryInterface、转发给类型库的 IDispatch、ISupportErrorInfo。
// Interface 是 MIDL 生成的接口；晚绑定靠类型库里它的 dispinterface 那一半。
template <typename Interface>
class Object : public Interface, public ISupportErrorInfo, protected comlib::TypeLibDispatch {
public:
    // IUnknown
    HRESULT STDMETHODCALLTYPE QueryInterface(REFIID riid, void** ppv) override {
        if (ppv == nullptr) {
            return E_POINTER;
        }
        *ppv = nullptr;
        if (::IsEqualIID(riid, __uuidof(Interface)) || ::IsEqualIID(riid, IID_IUnknown) || ::IsEqualIID(riid, IID_IDispatch)) {
            *ppv = static_cast<Interface*>(this);
        } else if (::IsEqualIID(riid, __uuidof(ISupportErrorInfo))) {
            *ppv = static_cast<ISupportErrorInfo*>(this);
        } else {
            return E_NOINTERFACE;
        }
        AddRef();
        return S_OK;
    }

    ULONG STDMETHODCALLTYPE AddRef() override { return ++ref_; }

    ULONG STDMETHODCALLTYPE Release() override {
        const ULONG remaining = --ref_;
        if (remaining == 0) {
            delete this;
        }
        return remaining;
    }

    // IDispatch
    HRESULT STDMETHODCALLTYPE GetTypeInfoCount(UINT* count) override { return getTypeInfoCount(count); }
    HRESULT STDMETHODCALLTYPE GetTypeInfo(UINT index, LCID lcid, ITypeInfo** info) override {
        return getTypeInfo(__uuidof(Interface), index, lcid, info);
    }
    HRESULT STDMETHODCALLTYPE GetIDsOfNames(REFIID riid, LPOLESTR* names, UINT nameCount, LCID lcid, DISPID* ids) override {
        return getIdsOfNames(__uuidof(Interface), riid, names, nameCount, lcid, ids);
    }
    HRESULT STDMETHODCALLTYPE Invoke(DISPID memberId, REFIID riid, LCID lcid, WORD flags, DISPPARAMS* params,
                                     VARIANT* result, EXCEPINFO* excepInfo, UINT* argError) override {
        return invoke(static_cast<Interface*>(this), __uuidof(Interface), memberId, riid, lcid, flags, params, result,
                      excepInfo, argError);
    }

    // ISupportErrorInfo
    HRESULT STDMETHODCALLTYPE InterfaceSupportsErrorInfo(REFIID riid) override {
        return ::IsEqualIID(riid, __uuidof(Interface)) ? S_OK : S_FALSE;
    }

    // 对象构造时带着一个引用（ref_ 从 1 起）。这里按 riid 把对象交给调用方，然后放掉那一个引用。
    HRESULT handOver(REFIID riid, void** ppv) {
        if (ppv == nullptr) {
            return E_POINTER;
        }
        *ppv = nullptr;
        const HRESULT hr = QueryInterface(riid, ppv);
        Release();
        return hr;
    }

protected:
    Object() = default;
    virtual ~Object() = default;

    // 必须是第一个数据成员：其他成员都析构完之后计数才归零，见 comlib::ObjectToken。
    comlib::ObjectToken token_;
    std::atomic<ULONG> ref_{1};
};

// 造一个值对象并按 riid 交给调用方。
template <typename Value, typename... Args>
HRESULT makeValue(REFIID riid, void** ppv, Args&&... args) {
    auto* value = new (std::nothrow) Value(std::forward<Args>(args)...);
    return value != nullptr ? value->handOver(riid, ppv) : E_OUTOFMEMORY;
}

class WindowInfoObject final : public Object<IWindowInfo> {
public:
    explicit WindowInfoObject(const testbox::capture::WindowRecord& record) : record_(record) {}

    HRESULT STDMETHODCALLTYPE get_Handle(hyper* value) override;
    HRESULT STDMETHODCALLTYPE get_Pid(LONG* value) override;
    HRESULT STDMETHODCALLTYPE get_Title(BSTR* value) override;
    HRESULT STDMETHODCALLTYPE get_ClassName(BSTR* value) override;
    HRESULT STDMETHODCALLTYPE get_Left(LONG* value) override;
    HRESULT STDMETHODCALLTYPE get_Top(LONG* value) override;
    HRESULT STDMETHODCALLTYPE get_Right(LONG* value) override;
    HRESULT STDMETHODCALLTYPE get_Bottom(LONG* value) override;
    HRESULT STDMETHODCALLTYPE get_Width(LONG* value) override;
    HRESULT STDMETHODCALLTYPE get_Height(LONG* value) override;
    HRESULT STDMETHODCALLTYPE get_DisplayTitle(BSTR* value) override;

private:
    testbox::capture::WindowRecord record_;
};

class ProcessInfoObject final : public Object<IProcessInfo> {
public:
    explicit ProcessInfoObject(const testbox::capture::ProcessRecord& record) : record_(record) {}

    HRESULT STDMETHODCALLTYPE get_Pid(LONG* value) override;
    HRESULT STDMETHODCALLTYPE get_Name(BSTR* value) override;
    HRESULT STDMETHODCALLTYPE get_WindowCount(LONG* value) override;

private:
    testbox::capture::ProcessRecord record_;
};

class WindowTargetObject final : public Object<IWindowTarget> {
public:
    WindowTargetObject(HWND handle, DWORD pid, double createTime) : handle_(handle), pid_(pid), createTime_(createTime) {}

    HRESULT STDMETHODCALLTYPE get_Handle(hyper* value) override;
    HRESULT STDMETHODCALLTYPE get_Pid(LONG* value) override;
    HRESULT STDMETHODCALLTYPE get_CreateTime(DOUBLE* value) override;
    // 句柄失效、归属变化，或者 PID 对应的进程已经不是当初那个实例时返回 CAPTURE_E_WINDOW_LOST。
    HRESULT STDMETHODCALLTYPE Validate() override;

private:
    HWND handle_;
    DWORD pid_;
    double createTime_;
};

class FrameObject final : public Object<ICapturedFrame> {
public:
    explicit FrameObject(testbox::capture::Frame frame) : frame_(std::move(frame)) {}

    HRESULT STDMETHODCALLTYPE get_Width(LONG* value) override;
    HRESULT STDMETHODCALLTYPE get_Height(LONG* value) override;
    HRESULT STDMETHODCALLTYPE get_Stride(LONG* value) override;
    // 每次调用都复制一份字节数组。
    HRESULT STDMETHODCALLTYPE get_Pixels(SAFEARRAY** value) override;
    HRESULT STDMETHODCALLTYPE get_Left(LONG* value) override;
    HRESULT STDMETHODCALLTYPE get_Top(LONG* value) override;
    HRESULT STDMETHODCALLTYPE get_Right(LONG* value) override;
    HRESULT STDMETHODCALLTYPE get_Bottom(LONG* value) override;
    HRESULT STDMETHODCALLTYPE get_Backend(BSTR* value) override;
    HRESULT STDMETHODCALLTYPE get_Area(BSTR* value) override;
    HRESULT STDMETHODCALLTYPE SaveAsBmp(BSTR path) override;

private:
    testbox::capture::Frame frame_;
};

class WindowCaptureObject final : public Object<IWindowCapture> {
public:
    static HRESULT create(REFIID riid, void** ppv);

    HRESULT STDMETHODCALLTYPE get_Version(BSTR* value) override;
    HRESULT STDMETHODCALLTYPE get_DesktopRect(SAFEARRAY** value) override;

    HRESULT STDMETHODCALLTYPE ListWindowsForPid(LONG pid, SAFEARRAY** windows) override;
    HRESULT STDMETHODCALLTYPE FindWindowsByTitle(LONG pid, BSTR titleContains, SAFEARRAY** windows) override;
    HRESULT STDMETHODCALLTYPE GetWindowInfo(hyper handle, IWindowInfo** info) override;
    HRESULT STDMETHODCALLTYPE FindPidsByProcessName(BSTR executableName, SAFEARRAY** pids) override;
    HRESULT STDMETHODCALLTYPE ListProcessesWithWindows(SAFEARRAY** processes) override;
    HRESULT STDMETHODCALLTYPE GetProcessName(LONG pid, BSTR* name) override;
    HRESULT STDMETHODCALLTYPE GetProcessCreateTime(LONG pid, DOUBLE* seconds) override;

    HRESULT STDMETHODCALLTYPE CreateTarget(hyper handle, LONG pid, IWindowTarget** target) override;
    HRESULT STDMETHODCALLTYPE ValidateWindow(hyper handle, LONG expectedPid, LONG* pid) override;

    HRESULT STDMETHODCALLTYPE Capture(hyper handle, BSTR backend, BSTR area, LONG expectedPid, VARIANT_BOOL fullContent,
                                      ICapturedFrame** frame) override;

private:
    WindowCaptureObject() = default;
};

}  // namespace capturecom
