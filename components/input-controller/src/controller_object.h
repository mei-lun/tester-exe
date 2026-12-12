#pragma once

// IInputController 的实现。COM 的类工厂走 create()，用 SendInput 后端；单元测试直接链接本文件，
// 用 createWithBackend() 换成假后端，整组测试不向系统发送任何输入。

#include <atomic>
#include <memory>
#include <mutex>
#include <string>

#include "../comlib/comlib.h"
#include "TestBoxInput_h.h"
#include "input_backend.h"
#include "input_core.h"

class InputControllerObject final : public IInputController,
                                    public ISupportErrorInfo,
                                    protected comlib::TypeLibDispatch {
public:
    static HRESULT create(REFIID riid, void** ppv);
    static HRESULT createWithBackend(std::shared_ptr<testbox::InputBackend> backend, const testbox::InputConfig& config,
                                     REFIID riid, void** ppv);

    // IUnknown
    HRESULT STDMETHODCALLTYPE QueryInterface(REFIID riid, void** ppv) override;
    ULONG STDMETHODCALLTYPE AddRef() override;
    ULONG STDMETHODCALLTYPE Release() override;

    // IDispatch：转发给类型库。
    HRESULT STDMETHODCALLTYPE GetTypeInfoCount(UINT* count) override;
    HRESULT STDMETHODCALLTYPE GetTypeInfo(UINT index, LCID lcid, ITypeInfo** info) override;
    HRESULT STDMETHODCALLTYPE GetIDsOfNames(REFIID riid, LPOLESTR* names, UINT nameCount, LCID lcid, DISPID* ids) override;
    HRESULT STDMETHODCALLTYPE Invoke(DISPID memberId, REFIID riid, LCID lcid, WORD flags, DISPPARAMS* params,
                                     VARIANT* result, EXCEPINFO* excepInfo, UINT* argError) override;

    // ISupportErrorInfo
    HRESULT STDMETHODCALLTYPE InterfaceSupportsErrorInfo(REFIID riid) override;

    // IInputController：只读状态
    HRESULT STDMETHODCALLTYPE get_Version(BSTR* value) override;
    HRESULT STDMETHODCALLTYPE get_KeyTableVersion(LONG* value) override;
    HRESULT STDMETHODCALLTYPE get_Armed(VARIANT_BOOL* value) override;
    HRESULT STDMETHODCALLTYPE get_Connected(VARIANT_BOOL* value) override;
    HRESULT STDMETHODCALLTYPE get_ShuttingDown(VARIANT_BOOL* value) override;
    HRESULT STDMETHODCALLTYPE get_ReleaseConfirmed(VARIANT_BOOL* value) override;
    HRESULT STDMETHODCALLTYPE get_HeldKeys(SAFEARRAY** value) override;
    HRESULT STDMETHODCALLTYPE get_HeldButtons(SAFEARRAY** value) override;
    HRESULT STDMETHODCALLTYPE get_ArmContext(BSTR* value) override;
    HRESULT STDMETHODCALLTYPE get_LastError(BSTR* value) override;
    HRESULT STDMETHODCALLTYPE get_ExpiredHoldCount(LONG* value) override;
    HRESULT STDMETHODCALLTYPE get_LastExpiredKeys(SAFEARRAY** value) override;
    HRESULT STDMETHODCALLTYPE get_LastExpiredButtons(SAFEARRAY** value) override;
    HRESULT STDMETHODCALLTYPE get_SupportsRelativeMove(VARIANT_BOOL* value) override;
    HRESULT STDMETHODCALLTYPE get_SupportsAbsoluteMove(VARIANT_BOOL* value) override;
    HRESULT STDMETHODCALLTYPE get_SupportsScroll(VARIANT_BOOL* value) override;
    HRESULT STDMETHODCALLTYPE get_SupportsKeyHold(VARIANT_BOOL* value) override;
    HRESULT STDMETHODCALLTYPE get_SupportsModifiers(VARIANT_BOOL* value) override;

    // IInputController：设置
    HRESULT STDMETHODCALLTYPE get_MaxTextLength(LONG* value) override;
    HRESULT STDMETHODCALLTYPE put_MaxTextLength(LONG value) override;
    HRESULT STDMETHODCALLTYPE get_MaxHoldMs(LONG* value) override;
    HRESULT STDMETHODCALLTYPE put_MaxHoldMs(LONG value) override;
    HRESULT STDMETHODCALLTYPE get_PressDelayMs(LONG* value) override;
    HRESULT STDMETHODCALLTYPE put_PressDelayMs(LONG value) override;
    HRESULT STDMETHODCALLTYPE get_TypeCharDelayMs(LONG* value) override;
    HRESULT STDMETHODCALLTYPE put_TypeCharDelayMs(LONG value) override;
    HRESULT STDMETHODCALLTYPE get_WatchdogTickMs(LONG* value) override;
    HRESULT STDMETHODCALLTYPE put_WatchdogTickMs(LONG value) override;
    HRESULT STDMETHODCALLTYPE get_MoveToEnabled(VARIANT_BOOL* value) override;
    HRESULT STDMETHODCALLTYPE put_MoveToEnabled(VARIANT_BOOL value) override;

    // IInputController：控制
    HRESULT STDMETHODCALLTYPE Arm(BSTR context) override;
    HRESULT STDMETHODCALLTYPE Disarm(VARIANT_BOOL* released) override;
    HRESULT STDMETHODCALLTYPE ReleaseAll(VARIANT_BOOL* released) override;
    HRESULT STDMETHODCALLTYPE Abort() override;
    HRESULT STDMETHODCALLTYPE Shutdown(VARIANT_BOOL* released) override;

    // IInputController：鼠标
    HRESULT STDMETHODCALLTYPE MoveRelative(LONG dx, LONG dy) override;
    HRESULT STDMETHODCALLTYPE MoveTo(LONG x, LONG y) override;
    HRESULT STDMETHODCALLTYPE Click(BSTR button) override;
    HRESULT STDMETHODCALLTYPE ClickAt(BSTR button, LONG x, LONG y) override;
    HRESULT STDMETHODCALLTYPE ButtonDown(BSTR button) override;
    HRESULT STDMETHODCALLTYPE ButtonUp(BSTR button) override;

    // IInputController：键盘
    HRESULT STDMETHODCALLTYPE KeyTap(BSTR key) override;
    HRESULT STDMETHODCALLTYPE KeyTapWith(BSTR key, SAFEARRAY* modifiers) override;
    HRESULT STDMETHODCALLTYPE KeyDown(BSTR key) override;
    HRESULT STDMETHODCALLTYPE KeyUp(BSTR key) override;
    HRESULT STDMETHODCALLTYPE TypeText(BSTR text, LONG* typed) override;

private:
    InputControllerObject(std::shared_ptr<testbox::InputBackend> backend, const testbox::InputConfig& config);
    virtual ~InputControllerObject();

    // 释放在构造时持有的那一个引用之后，把对象交给调用方。
    HRESULT handOver(REFIID riid, void** ppv);

    // 读出当前配置、改动一个字段、写回并校验，三步对其他线程是原子的。
    template <typename Change>
    HRESULT updateConfig(Change&& change) {
        std::lock_guard<std::mutex> lock(configMutex_);
        testbox::InputConfig config = core_.config();
        change(config);
        return finish(core_.setConfig(config));
    }

    // 核心的结果换成 HRESULT 和错误说明；失败时附带 IErrorInfo。
    static HRESULT finish(const testbox::InputResult& result);
    // BSTR 参数转成核心用的 UTF-8；空指针按空串处理，不是合法 UTF-16 时返回 E_INVALIDARG。
    static HRESULT stringArgument(BSTR value, std::string& out);
    HRESULT stringArray(const std::vector<std::string>& names, SAFEARRAY** value) const;

    // 必须是第一个数据成员：等 core_ 析构完（停掉看门狗线程、释放全部按键）之后计数才归零，
    // 见 comlib::ObjectToken 的说明。
    comlib::ObjectToken token_;
    std::atomic<ULONG> ref_{1};
    std::mutex configMutex_;
    testbox::InputCore core_;
};
