#include "../comlib/test_bstr.h"
#include "../comlib/test_util.h"

#include <initializer_list>
#include <memory>
#include <string>
#include <utility>
#include <vector>

#include "controller_object.h"
#include "errors.h"
#include "fake_backend.h"
#include "version.h"

namespace {

using fake::Call;
using fake::FakeBackend;
using testbox::InputConfig;

comlib::ComPtr<IInputController> makeController(const std::shared_ptr<FakeBackend>& backend,
                                                const InputConfig& config = InputConfig{}) {
    comlib::ComPtr<IInputController> object;
    const HRESULT hr = InputControllerObject::createWithBackend(backend, config, IID_IInputController, object.putVoid());
    CHECK(hr == S_OK);
    return object;
}

// 测试用的快速配置：不带延迟。
InputConfig fastConfig() {
    InputConfig config;
    config.pressDelayMs = 0;
    config.typeCharDelayMs = 0;
    config.watchdogTickMs = 1;
    return config;
}

// 读出 BSTR 并释放它。
std::string text(BSTR value) {
    const std::string result = comlib::narrow(comlib::bstrToString(value));
    ::SysFreeString(value);
    return result;
}

// 读出组件返回的字符串数组并释放它。
std::vector<std::string> strings(SAFEARRAY* array) {
    std::vector<std::wstring> items;
    CHECK(comlib::readStringArray(array, items));
    ::SafeArrayDestroy(array);
    std::vector<std::string> result;
    for (const std::wstring& item : items) {
        result.push_back(comlib::narrow(item));
    }
    return result;
}

// 经 IDispatch::Invoke 调用一次的结果。成员返回失败时 Invoke 报 DISP_E_EXCEPTION：真正的 HRESULT 在
// exception.scode 里，IErrorInfo 的来源和描述在 exception.bstrSource / bstrDescription 里。
struct LateResult {
    EXCEPINFO exception = {};
    UINT argumentError = UINT_MAX;

    LateResult() = default;
    LateResult(const LateResult&) = delete;
    LateResult& operator=(const LateResult&) = delete;
    ~LateResult() { clear(); }

    // 每次调用之前清掉上一次的。
    void clear() {
        ::SysFreeString(exception.bstrSource);
        ::SysFreeString(exception.bstrDescription);
        ::SysFreeString(exception.bstrHelpFile);
        exception = {};
        argumentError = UINT_MAX;
    }

    std::string text() const {
        if (exception.bstrDescription == nullptr) {
            return {};
        }
        return comlib::narrow(comlib::bstrToString(exception.bstrDescription));
    }
};

HRESULT invokeLate(IDispatch* dispatch, DISPID id, WORD flags, DISPPARAMS* arguments, VARIANT* result,
                   LateResult& outcome) {
    outcome.clear();
    return dispatch->Invoke(id, IID_NULL, 0, flags, arguments, result, &outcome.exception, &outcome.argumentError);
}

struct Array {
    SAFEARRAY* value = nullptr;
    Array() = default;
    Array(const Array&) = delete;
    Array& operator=(const Array&) = delete;
    Array(Array&& other) noexcept : value(other.value) { other.value = nullptr; }
    Array& operator=(Array&& other) noexcept {
        if (this != &other) {
            if (value != nullptr) {
                ::SafeArrayDestroy(value);
            }
            value = other.value;
            other.value = nullptr;
        }
        return *this;
    }
    ~Array() {
        if (value != nullptr) {
            ::SafeArrayDestroy(value);
        }
    }
};

Array stringArray(std::initializer_list<const wchar_t*> items) {
    Array array;
    array.value = ::SafeArrayCreateVector(VT_BSTR, 0, static_cast<ULONG>(items.size()));
    LONG index = 0;
    for (const wchar_t* item : items) {
        // BSTR 数组只接受真正的 BSTR（带长度前缀），数组自己再复制一份；宽字符字面量不算。
        BSTR element = ::SysAllocString(item);
        ::SafeArrayPutElement(array.value, &index, element);
        ::SysFreeString(element);
        ++index;
    }
    return array;
}

// 晚绑定的调用方（脚本语言）交上来的往往是 VARIANT 数组。
Array variantStringArray(std::initializer_list<const wchar_t*> items) {
    Array array;
    array.value = ::SafeArrayCreateVector(VT_VARIANT, 0, static_cast<ULONG>(items.size()));
    LONG index = 0;
    for (const wchar_t* item : items) {
        VARIANT element;
        ::VariantInit(&element);
        element.vt = VT_BSTR;
        element.bstrVal = ::SysAllocString(item);
        ::SafeArrayPutElement(array.value, &index, &element);
        ::VariantClear(&element);
        ++index;
    }
    return array;
}

Array longArray(std::initializer_list<LONG> items) {
    Array array;
    array.value = ::SafeArrayCreateVector(VT_I4, 0, static_cast<ULONG>(items.size()));
    LONG index = 0;
    for (LONG item : items) {
        ::SafeArrayPutElement(array.value, &index, &item);
        ++index;
    }
    return array;
}

std::vector<Call> ofKind(const std::vector<Call>& calls, const char* kind) {
    std::vector<Call> result;
    for (const Call& item : calls) {
        if (item.kind == kind) {
            result.push_back(item);
        }
    }
    return result;
}

// 最近一次失败留下的错误信息：(来源, 说明)。
std::pair<std::string, std::string> lastError() {
    comlib::ComPtr<IErrorInfo> info;
    if (FAILED(::GetErrorInfo(0, info.put())) || !info) {
        return {"", ""};
    }
    BSTR source = nullptr;
    BSTR description = nullptr;
    info->GetSource(&source);
    info->GetDescription(&description);
    return {text(source), text(description)};
}

}  // namespace

namespace testsuite {

// COM 门面：HRESULT 和错误信息的映射、BSTR 与 SAFEARRAY 参数、属性，以及经 IDispatch 的晚绑定。
// 后端是假后端，整组测试不向系统发送任何输入。
void testControllerObject() {
    // ---- 创建、接口查询与引用计数 ----
    {
        auto backend = std::make_shared<FakeBackend>();
        IInputController* raw = nullptr;
        CHECK(SUCCEEDED(InputControllerObject::createWithBackend(backend, fastConfig(), IID_IInputController,
                                                                 reinterpret_cast<void**>(&raw))));
        CHECK(raw != nullptr);
        comlib::ComPtr<IUnknown> unknown;
        CHECK(SUCCEEDED(raw->QueryInterface(IID_IUnknown, unknown.putVoid())));
        CHECK(static_cast<void*>(unknown.get()) == static_cast<void*>(raw));  // IInputController 是主接口
        comlib::ComPtr<IDispatch> dispatch;
        CHECK(SUCCEEDED(raw->QueryInterface(IID_IDispatch, dispatch.putVoid())));
        comlib::ComPtr<ISupportErrorInfo> support;
        CHECK(SUCCEEDED(raw->QueryInterface(IID_ISupportErrorInfo, support.putVoid())));
        CHECK(support->InterfaceSupportsErrorInfo(IID_IInputController) == S_OK);
        CHECK(support->InterfaceSupportsErrorInfo(IID_IDispatch) == S_FALSE);
        CHECK(support->InterfaceSupportsErrorInfo(IID_ISupportErrorInfo) == S_FALSE);
        comlib::ComPtr<IClassFactory> wrong;
        CHECK(raw->QueryInterface(IID_IClassFactory, wrong.putVoid()) == E_NOINTERFACE);
        CHECK(raw->QueryInterface(IID_IClassFactory, nullptr) == E_POINTER);
        // 放掉上面几个接口指针之后，对象上只剩创建时的那一个引用。
        unknown.reset();
        dispatch.reset();
        support.reset();
        CHECK(raw->AddRef() == 2);
        CHECK(raw->Release() == 1);
        raw->Release();

        // 非法的初始配置、空后端、不认识的接口都不会生成对象。
        IInputController* rejected = nullptr;
        InputConfig invalid;
        invalid.pressDelayMs = invalid.maxHoldMs;
        CHECK(InputControllerObject::createWithBackend(backend, invalid, IID_IInputController,
                                                       reinterpret_cast<void**>(&rejected)) == E_INVALIDARG);
        CHECK(InputControllerObject::createWithBackend(nullptr, fastConfig(), IID_IInputController,
                                                       reinterpret_cast<void**>(&rejected)) == E_INVALIDARG);
        CHECK(InputControllerObject::createWithBackend(backend, fastConfig(), IID_IClassFactory,
                                                       reinterpret_cast<void**>(&rejected)) == E_NOINTERFACE);
        CHECK(rejected == nullptr);
        CHECK(InputControllerObject::createWithBackend(backend, fastConfig(), IID_IInputController, nullptr) == E_POINTER);
    }

    // ---- 默认状态与默认设置 ----
    {
        auto backend = std::make_shared<FakeBackend>();
        comlib::ComPtr<IInputController> object = makeController(backend);
        BSTR value = nullptr;
        CHECK(object->get_Version(&value) == S_OK);
        CHECK(text(value) == TESTBOX_INPUT_VERSION);
        LONG number = 0;
        CHECK(object->get_KeyTableVersion(&number) == S_OK && number == TESTBOX_INPUT_KEY_TABLE_VERSION);
        VARIANT_BOOL boolean = VARIANT_TRUE;
        CHECK(object->get_Armed(&boolean) == S_OK && boolean == VARIANT_FALSE);
        CHECK(object->get_Connected(&boolean) == S_OK && boolean == VARIANT_FALSE);
        CHECK(object->get_ShuttingDown(&boolean) == S_OK && boolean == VARIANT_FALSE);
        CHECK(object->get_ReleaseConfirmed(&boolean) == S_OK && boolean == VARIANT_TRUE);
        SAFEARRAY* array = nullptr;
        CHECK(object->get_HeldKeys(&array) == S_OK);
        CHECK(strings(array).empty());
        CHECK(object->get_HeldButtons(&array) == S_OK);
        CHECK(strings(array).empty());
        CHECK(object->get_LastExpiredKeys(&array) == S_OK);
        CHECK(strings(array).empty());
        CHECK(object->get_ArmContext(&value) == S_OK && text(value).empty());
        CHECK(object->get_LastError(&value) == S_OK && text(value).empty());
        CHECK(object->get_ExpiredHoldCount(&number) == S_OK && number == 0);
        CHECK(object->get_SupportsRelativeMove(&boolean) == S_OK && boolean == VARIANT_TRUE);
        CHECK(object->get_SupportsAbsoluteMove(&boolean) == S_OK && boolean == VARIANT_TRUE);
        CHECK(object->get_SupportsScroll(&boolean) == S_OK && boolean == VARIANT_FALSE);
        CHECK(object->get_SupportsKeyHold(&boolean) == S_OK && boolean == VARIANT_TRUE);
        CHECK(object->get_SupportsModifiers(&boolean) == S_OK && boolean == VARIANT_TRUE);
        CHECK(object->get_MaxTextLength(&number) == S_OK && number == 128);
        CHECK(object->get_MaxHoldMs(&number) == S_OK && number == 3000);
        CHECK(object->get_PressDelayMs(&number) == S_OK && number == 30);
        CHECK(object->get_TypeCharDelayMs(&number) == S_OK && number == 30);
        CHECK(object->get_WatchdogTickMs(&number) == S_OK && number == 10);
        CHECK(object->get_MoveToEnabled(&boolean) == S_OK && boolean == VARIANT_FALSE);
        // 空的输出指针不会让组件崩溃。
        CHECK(object->get_Armed(nullptr) == E_POINTER);
        CHECK(object->get_MaxTextLength(nullptr) == E_POINTER);
        CHECK(object->get_HeldKeys(nullptr) == E_POINTER);
        CHECK(object->Disarm(nullptr) == E_POINTER);
    }

    // ---- 未 arm：动作被拒绝，原因和来源通过 IErrorInfo 返回，不发输入 ----
    {
        auto backend = std::make_shared<FakeBackend>();
        comlib::ComPtr<IInputController> object = makeController(backend);
        CHECK(object->Click(BSTR_(L"left")) == INPUT_E_NOT_ARMED);
        const std::pair<std::string, std::string> error = lastError();
        CHECK(error.first == "TestBox.InputController");
        CHECK(error.second.find("arms the controller") != std::string::npos);
        // 取值校验先于 arm 状态：未 arm 时非法参数报的仍然是“参数不合法”。
        CHECK(object->Click(nullptr) == E_INVALIDARG);
        CHECK(lastError().second.find("left, right, middle") != std::string::npos);
        LONG typed = -1;
        CHECK(object->TypeText(BSTR_(L"hi"), &typed) == INPUT_E_NOT_ARMED);
        CHECK(typed == 0);
        CHECK(backend->inputCallCount() == 0);
        // 成功的调用清掉错误信息。
        VARIANT_BOOL boolean = VARIANT_TRUE;
        CHECK(object->Arm(BSTR_(L"")) == S_OK);
        CHECK(lastError().second.empty());
        CHECK(object->get_Armed(&boolean) == S_OK && boolean == VARIANT_TRUE);
    }

    // ---- 设置：范围校验，只能在未 arm 时修改 ----
    {
        auto backend = std::make_shared<FakeBackend>();
        comlib::ComPtr<IInputController> object = makeController(backend, fastConfig());
        CHECK(object->put_MaxTextLength(0) == E_INVALIDARG);
        CHECK(object->put_MaxTextLength(257) == E_INVALIDARG);
        CHECK(lastError().second.find("MaxTextLength") != std::string::npos);
        CHECK(object->put_PressDelayMs(-1) == E_INVALIDARG);
        CHECK(object->put_PressDelayMs(1001) == E_INVALIDARG);
        CHECK(object->put_MaxHoldMs(60001) == E_INVALIDARG);
        CHECK(object->put_TypeCharDelayMs(1001) == E_INVALIDARG);
        CHECK(object->put_WatchdogTickMs(0) == E_INVALIDARG);
        CHECK(object->put_PressDelayMs(3000) == E_INVALIDARG);  // 必须短于 MaxHoldMs
        LONG number = 0;
        CHECK(object->get_MaxTextLength(&number) == S_OK && number == 128);  // 没有被写进去
        CHECK(object->put_MaxTextLength(100) == S_OK);
        CHECK(object->put_MaxHoldMs(10000) == S_OK);
        CHECK(object->put_PressDelayMs(0) == S_OK);
        CHECK(object->put_TypeCharDelayMs(0) == S_OK);
        CHECK(object->put_WatchdogTickMs(1) == S_OK);
        CHECK(object->get_MaxTextLength(&number) == S_OK && number == 100);
        CHECK(object->get_MaxHoldMs(&number) == S_OK && number == 10000);

        CHECK(object->Arm(BSTR_(L"ctx-login")) == S_OK);
        CHECK(object->put_MaxTextLength(200) == INPUT_E_INVALID_STATE);
        CHECK(lastError().second.find("not armed") != std::string::npos);
        number = 0;
        CHECK(object->get_MaxTextLength(&number) == S_OK && number == 100);
        // 上下文字符串原样保存：UTF-16 → UTF-8 → UTF-16 不丢字符。
        BSTR context = nullptr;
        CHECK(object->get_ArmContext(&context) == S_OK);
        CHECK(text(context) == "ctx-login");
        CHECK(object->Arm(BSTR_(L"\x767b\x5f55-\x6d4b\x8bd5\x8d26\x53f7 01")) == S_OK);
        CHECK(object->get_ArmContext(&context) == S_OK);
        CHECK(text(context) == "\xe7\x99\xbb\xe5\xbd\x95-\xe6\xb5\x8b\xe8\xaf\x95\xe8\xb4\xa6\xe5\x8f\xb7 01");
    }

    // ---- arm、动作与核心结果的映射 ----
    {
        auto backend = std::make_shared<FakeBackend>();
        comlib::ComPtr<IInputController> object = makeController(backend, fastConfig());
        VARIANT_BOOL boolean = VARIANT_FALSE;
        CHECK(object->Arm(BSTR_(L"")) == S_OK);
        CHECK(object->get_Armed(&boolean) == S_OK && boolean == VARIANT_TRUE);
        CHECK(object->get_Connected(&boolean) == S_OK && boolean == VARIANT_TRUE);
        backend->clearCalls();

        CHECK(object->Click(BSTR_(L"left")) == S_OK);
        CHECK(ofKind(backend->calls(), "button").size() == 2);
        CHECK(object->Click(BSTR_(L"thumb")) == E_INVALIDARG);
        CHECK(object->Click(BSTR_(L"LEFT")) == E_INVALIDARG);  // 按钮名区分大小写
        CHECK(object->Click(nullptr) == E_INVALIDARG);
        // 不是合法 UTF-16 的字符串（落单的代理项）在到达核心之前就被拒绝。
        const wchar_t lone[1] = {0xD800};
        comlib::Bstr invalidText(std::wstring(lone, 1));
        CHECK(object->Click(invalidText.get()) == E_INVALIDARG);

        CHECK(object->ButtonDown(BSTR_(L"middle")) == S_OK);
        SAFEARRAY* held = nullptr;
        CHECK(object->get_HeldButtons(&held) == S_OK);
        CHECK(strings(held) == std::vector<std::string>{"middle"});
        CHECK(object->ButtonUp(BSTR_(L"middle")) == S_OK);
        CHECK(object->get_HeldButtons(&held) == S_OK);
        CHECK(strings(held).empty());

        CHECK(object->KeyTap(BSTR_(L"enter")) == S_OK);
        CHECK(ofKind(backend->calls(), "key").size() == 2);
        backend->clearCalls();
        Array modifiers = stringArray({L"CTRL", L"SHIFT"});
        CHECK(object->KeyTapWith(BSTR_(L"s"), modifiers.value) == S_OK);
        CHECK(ofKind(backend->calls(), "key").size() == 6);
        backend->clearCalls();
        // 晚绑定交上来的 VARIANT 数组同样可用；重复的修饰键只按一次。
        Array variantModifiers = variantStringArray({L"ctrl", L"shift", L"LEFTSHIFT"});
        CHECK(object->KeyTapWith(BSTR_(L"s"), variantModifiers.value) == S_OK);
        CHECK(ofKind(backend->calls(), "key").size() == 6);  // CTRL、SHIFT 两个不同的修饰键
        backend->clearCalls();
        Array sameModifier = variantStringArray({L"shift", L"LEFTSHIFT"});
        CHECK(object->KeyTapWith(BSTR_(L"s"), sameModifier.value) == S_OK);
        CHECK(ofKind(backend->calls(), "key").size() == 4);  // SHIFT、SHIFT+S、S 释放、SHIFT 释放
        CHECK(object->KeyTapWith(BSTR_(L"s"), nullptr) == S_OK);  // 不传数组等于没有修饰键
        Array numbers = longArray({1, 2});
        CHECK(object->KeyTapWith(BSTR_(L"s"), numbers.value) == E_INVALIDARG);
        CHECK(object->KeyTapWith(BSTR_(L"FOO"), modifiers.value) == E_INVALIDARG);
        CHECK(lastError().second.find("unknown key name") != std::string::npos);
        Array notModifiers = stringArray({L"enter"});
        CHECK(object->KeyTapWith(BSTR_(L"s"), notModifiers.value) == E_INVALIDARG);
        CHECK(lastError().second.find("modifier key names") != std::string::npos);

        CHECK(object->KeyDown(BSTR_(L"A")) == S_OK);
        CHECK(object->get_HeldKeys(&held) == S_OK);
        CHECK(strings(held) == std::vector<std::string>{"A"});
        CHECK(object->KeyTap(BSTR_(L"a")) == INPUT_E_INVALID_STATE);  // 已按住的键不能再敲
        CHECK(object->KeyUp(BSTR_(L"a")) == S_OK);

        LONG typed = -1;
        CHECK(object->TypeText(BSTR_(L"Hi!"), &typed) == S_OK && typed == 3);
        CHECK(object->TypeText(BSTR_(L"caf\x00e9"), &typed) == INPUT_E_UNSUPPORTED_CHARACTER);
        CHECK(typed == 0);
        CHECK(object->TypeText(BSTR_(L"line\r"), &typed) == INPUT_E_UNSUPPORTED_CHARACTER);
        const wchar_t chinese[2] = {0x4E2D, 0x6587};  // “中文”
        comlib::Bstr chineseText(std::wstring(chinese, 2));
        CHECK(object->TypeText(chineseText.get(), &typed) == INPUT_E_UNSUPPORTED_CHARACTER);
        CHECK(object->TypeText(BSTR_(L"hi"), nullptr) == E_POINTER);
        CHECK(object->TypeText(invalidText.get(), &typed) == E_INVALIDARG);
        CHECK(object->TypeText(nullptr, &typed) == S_OK && typed == 0);  // 空文本

        backend->clearCalls();
        CHECK(object->MoveTo(10, 20) == INPUT_E_UNSUPPORTED_OPERATION);  // 绝对移动默认关闭
        CHECK(object->ClickAt(BSTR_(L"left"), 10, 20) == INPUT_E_UNSUPPORTED_OPERATION);
        CHECK(backend->inputCallCount() == 0);
    }

    // ---- 绝对移动与移动失败的报告 ----
    {
        auto backend = std::make_shared<FakeBackend>();
        comlib::ComPtr<IInputController> object = makeController(backend, fastConfig());
        VARIANT_BOOL boolean = VARIANT_FALSE;
        CHECK(object->put_MoveToEnabled(VARIANT_TRUE) == S_OK);
        CHECK(object->get_MoveToEnabled(&boolean) == S_OK && boolean == VARIANT_TRUE);
        CHECK(object->Arm(BSTR_(L"")) == S_OK);
        CHECK(object->MoveTo(300, 400) == S_OK);
        CHECK(object->MoveTo(5000, 0) == E_INVALIDARG);
        CHECK(lastError().second.find("outside the virtual desktop") != std::string::npos);
        backend->moveBehaviour = fake::MoveBehaviour::NeverReach;
        backend->setCursor(7, 9);
        CHECK(object->MoveTo(500, 500) == INPUT_E_MOVE_FAILED);
        // GetErrorInfo 取走错误信息，所以只取一次、核对两处。
        const std::pair<std::string, std::string> failure = lastError();
        CHECK(failure.second.find("did not reach the target") != std::string::npos);
        CHECK(failure.second.find("cursor at 7, 9") != std::string::npos);
        CHECK(object->get_Armed(&boolean) == S_OK && boolean == VARIANT_FALSE);  // 失败后自动解除 arm
        CHECK(object->get_ReleaseConfirmed(&boolean) == S_OK && boolean == VARIANT_TRUE);
        BSTR error = nullptr;
        CHECK(object->get_LastError(&error) == S_OK);
        CHECK(text(error).find("did not reach the target") != std::string::npos);
    }

    // ---- 后端错误、释放确认 ----
    {
        auto backend = std::make_shared<FakeBackend>();
        comlib::ComPtr<IInputController> object = makeController(backend, fastConfig());
        CHECK(object->Arm(BSTR_(L"")) == S_OK);
        backend->failOnCall = backend->inputCallCount() + 2;  // 点击的“释放”那一次失败
        CHECK(object->Click(BSTR_(L"left")) == INPUT_E_DRIVER_ERROR);
        CHECK(lastError().second.find("driver operation failed") != std::string::npos);
        VARIANT_BOOL boolean = VARIANT_TRUE;
        CHECK(object->get_Armed(&boolean) == S_OK && boolean == VARIANT_FALSE);
        CHECK(object->get_Connected(&boolean) == S_OK && boolean == VARIANT_TRUE);  // 已经重连
        CHECK(object->get_ReleaseConfirmed(&boolean) == S_OK && boolean == VARIANT_TRUE);

        // 释放本身失败：Disarm 返回 False，并用错误码明说“状态未知”。
        CHECK(object->Arm(BSTR_(L"")) == S_OK);
        CHECK(object->KeyDown(BSTR_(L"A")) == S_OK);
        backend->failOnCall = backend->inputCallCount() + 1;  // disarm 的第一份空键盘状态失败
        boolean = VARIANT_TRUE;
        CHECK(object->Disarm(&boolean) == INPUT_E_RELEASE_UNCONFIRMED);
        CHECK(boolean == VARIANT_FALSE);
        CHECK(object->get_ReleaseConfirmed(&boolean) == S_OK && boolean == VARIANT_FALSE);
        CHECK(lastError().second.find("could not be confirmed") != std::string::npos);
        // 再释放一次成功，状态恢复为已确认。
        boolean = VARIANT_FALSE;
        CHECK(object->ReleaseAll(&boolean) == S_OK);
        CHECK(boolean == VARIANT_TRUE);
        CHECK(object->get_ReleaseConfirmed(&boolean) == S_OK && boolean == VARIANT_TRUE);
    }

    // ---- abort 与 shutdown ----
    {
        auto backend = std::make_shared<FakeBackend>();
        comlib::ComPtr<IInputController> object = makeController(backend, fastConfig());
        VARIANT_BOOL boolean = VARIANT_FALSE;
        CHECK(object->Arm(BSTR_(L"")) == S_OK);
        CHECK(object->KeyDown(BSTR_(L"A")) == S_OK);
        CHECK(object->Abort() == S_OK);
        CHECK(object->get_Armed(&boolean) == S_OK && boolean == VARIANT_FALSE);
        SAFEARRAY* held = nullptr;
        CHECK(object->get_HeldKeys(&held) == S_OK);
        CHECK(strings(held).empty());
        CHECK(object->Click(BSTR_(L"left")) == INPUT_E_NOT_ARMED);

        boolean = VARIANT_FALSE;
        CHECK(object->Shutdown(&boolean) == S_OK);
        CHECK(boolean == VARIANT_TRUE);
        CHECK(object->get_ShuttingDown(&boolean) == S_OK && boolean == VARIANT_TRUE);
        CHECK(object->Arm(BSTR_(L"")) == INPUT_E_SHUTTING_DOWN);
        CHECK(object->Click(BSTR_(L"left")) == INPUT_E_SHUTTING_DOWN);
        CHECK(object->Disarm(&boolean) == INPUT_E_SHUTTING_DOWN);
        CHECK(object->Shutdown(&boolean) == S_OK && boolean == VARIANT_TRUE);  // 幂等
        CHECK(object->get_Version(nullptr) == E_POINTER);  // 关闭之后只读属性照常可用
    }

    // ---- 对象销毁时释放它按下的键 ----
    {
        auto backend = std::make_shared<FakeBackend>();
        IInputController* raw = nullptr;
        CHECK(SUCCEEDED(InputControllerObject::createWithBackend(backend, fastConfig(), IID_IInputController,
                                                                 reinterpret_cast<void**>(&raw))));
        CHECK(raw->Arm(BSTR_(L"")) == S_OK);
        CHECK(raw->KeyDown(BSTR_(L"A")) == S_OK);
        CHECK(raw->ButtonDown(BSTR_(L"left")) == S_OK);
        backend->clearCalls();
        raw->Release();  // 最后一个引用：析构时释放
        const std::vector<Call> keys = ofKind(backend->calls(), "key");
        CHECK(keys.size() == 1);  // 一份空键盘状态：A 被放开
        if (keys.size() == 1) {
            CHECK(keys[0].keys == std::vector<std::uint8_t>(6, 0));
        }
        CHECK(ofKind(backend->calls(), "button").size() == 3);
        CHECK(ofKind(backend->calls(), "disconnect").size() == 1);
    }

    // ---- IDispatch：晚绑定（脚本语言）走这条路径 ----
    {
        auto backend = std::make_shared<FakeBackend>();
        comlib::ComPtr<IInputController> object = makeController(backend, fastConfig());
        comlib::ComPtr<IDispatch> dispatch;
        CHECK(SUCCEEDED(object->QueryInterface(IID_IDispatch, dispatch.putVoid())));

        UINT count = 0;
        CHECK(dispatch->GetTypeInfoCount(&count) == S_OK && count == 1);
        comlib::ComPtr<ITypeInfo> info;
        CHECK(dispatch->GetTypeInfo(0, 0, info.put()) == S_OK);
        BSTR name = nullptr;
        CHECK(info->GetDocumentation(MEMBERID_NIL, &name, nullptr, nullptr, nullptr) == S_OK);
        CHECK(text(name) == "IInputController");
        comlib::ComPtr<ITypeInfo> extra;
        CHECK(dispatch->GetTypeInfo(1, 0, extra.put()) == DISP_E_BADINDEX);

        OLECHAR versionText[] = L"Version";
        OLECHAR armText[] = L"Arm";
        OLECHAR moveToText[] = L"MoveToEnabled";
        LPOLESTR names[] = {versionText, armText, moveToText};
        DISPID ids[3] = {};
        // 只查成员名时每次传一个：GetIDsOfNames 把第二个名字起当成该成员的参数名。
        CHECK(dispatch->GetIDsOfNames(IID_NULL, names, 1, 0, &ids[0]) == S_OK);
        CHECK(dispatch->GetIDsOfNames(IID_NULL, names + 1, 1, 0, &ids[1]) == S_OK);
        CHECK(dispatch->GetIDsOfNames(IID_NULL, names + 2, 1, 0, &ids[2]) == S_OK);
        CHECK(ids[0] == 0x00000001 && ids[1] == 0x00000100 && ids[2] == 0x00000025);
        // 成员名后面可以跟着它的参数名，一次查出参数的编号。
        OLECHAR withText[] = L"KeyTapWith";
        OLECHAR keyParam[] = L"key";
        OLECHAR modifiersParam[] = L"modifiers";
        LPOLESTR withParameters[] = {withText, keyParam, modifiersParam};
        DISPID parameterIds[3] = {};
        CHECK(dispatch->GetIDsOfNames(IID_NULL, withParameters, 3, 0, parameterIds) == S_OK);
        CHECK(parameterIds[0] == 0x00000126);
        OLECHAR lowerCase[] = L"version";  // 名称不区分大小写；本组件不区分语言，任何 LCID 都接受
        LPOLESTR lowerCaseName[] = {lowerCase};
        DISPID anyLocale = 0;
        CHECK(dispatch->GetIDsOfNames(IID_NULL, lowerCaseName, 1, 0x409, &anyLocale) == S_OK && anyLocale == ids[0]);
        OLECHAR unknownText[] = L"NoSuchMember";
        LPOLESTR unknown[] = {unknownText};
        DISPID unknownId = 0;
        const HRESULT unknownHr = dispatch->GetIDsOfNames(IID_NULL, unknown, 1, 0, &unknownId);
        CHECK(unknownHr == DISP_E_UNKNOWNNAME);  // GetIDsOfNames 对不认识的名字返回这个码
        CHECK(unknownId == DISPID_UNKNOWN);

        DISPPARAMS noArgs = {};
        VARIANT result;
        ::VariantInit(&result);
        LateResult outcome;
        CHECK(invokeLate(dispatch.get(), ids[0], DISPATCH_PROPERTYGET, &noArgs, &result, outcome) == S_OK);
        CHECK(result.vt == VT_BSTR && text(result.bstrVal) == TESTBOX_INPUT_VERSION);

        // 方法调用可以省略带默认值的参数（Arm 的 context）。
        CHECK(invokeLate(dispatch.get(), ids[1], DISPATCH_METHOD, &noArgs, nullptr, outcome) == S_OK);
        VARIANT_BOOL boolean = VARIANT_FALSE;
        CHECK(object->get_Armed(&boolean) == S_OK && boolean == VARIANT_TRUE);

        // 属性读取与写入。写入要指明哪个实参是赋给属性的（DISPID_PROPERTYPUT）。
        CHECK(invokeLate(dispatch.get(), ids[2], DISPATCH_PROPERTYGET, &noArgs, &result, outcome) == S_OK);
        CHECK(result.vt == VT_BOOL && result.boolVal == VARIANT_FALSE);
        VARIANT arguments[2];
        ::VariantInit(&arguments[0]);
        arguments[0].vt = VT_BOOL;
        arguments[0].boolVal = VARIANT_TRUE;
        DISPID propertyPut = DISPID_PROPERTYPUT;
        DISPPARAMS putArgs = {arguments, &propertyPut, 1, 1};
        CHECK(invokeLate(dispatch.get(), ids[2], DISPATCH_PROPERTYPUT, &putArgs, nullptr, outcome) == DISP_E_EXCEPTION);
        CHECK(outcome.exception.scode == INPUT_E_INVALID_STATE);  // 已 arm，不能改
        CHECK(outcome.text().find("not armed") != std::string::npos);

        // 带参数的方法，失败时 HRESULT 和错误信息都照常穿过 IDispatch。
        ::VariantInit(&arguments[0]);
        arguments[0].vt = VT_BSTR;
        arguments[0].bstrVal = ::SysAllocString(L"thumb");
        DISPPARAMS clickArgs = {arguments, nullptr, 1, 0};
        OLECHAR clickText[] = L"Click";
        LPOLESTR clickName[] = {clickText};
        DISPID clickId = 0;
        CHECK(dispatch->GetIDsOfNames(IID_NULL, clickName, 1, 0, &clickId) == S_OK);
        CHECK(invokeLate(dispatch.get(), clickId, DISPATCH_METHOD, &clickArgs, nullptr, outcome) == DISP_E_EXCEPTION);
        CHECK(outcome.exception.scode == E_INVALIDARG);
        CHECK(outcome.text().find("left, right, middle") != std::string::npos);

        // KeyTapWith 的数组参数：类型库里是 VARIANT 数组，脚本语言交上来的就是这种。
        // rgvarg[0] 对应最后一个参数，所以数组排在前面。
        Array modifiers = variantStringArray({L"ctrl"});
        ::VariantInit(&arguments[0]);
        arguments[0].vt = VT_ARRAY | VT_VARIANT;
        CHECK(SUCCEEDED(::SafeArrayCopy(modifiers.value, &arguments[0].parray)));
        ::VariantInit(&arguments[1]);
        arguments[1].vt = VT_BSTR;
        arguments[1].bstrVal = ::SysAllocString(L"s");
        DISPPARAMS keyArgs = {arguments, nullptr, 2, 0};
        OLECHAR keyText[] = L"KeyTapWith";
        LPOLESTR keyName[] = {keyText};
        DISPID keyId = 0;
        CHECK(dispatch->GetIDsOfNames(IID_NULL, keyName, 1, 0, &keyId) == S_OK);
        backend->clearCalls();
        CHECK(invokeLate(dispatch.get(), keyId, DISPATCH_METHOD, &keyArgs, nullptr, outcome) == S_OK);
        CHECK(ofKind(backend->calls(), "key").size() == 4);  // CTRL、CTRL+S、S 释放、CTRL 释放
        ::VariantClear(&arguments[0]);
        ::VariantClear(&arguments[1]);
    }
}

}  // namespace testsuite
