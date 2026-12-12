#include "controller_object.h"

#include <new>
#include <utility>
#include <vector>

#include "../comlib/dpi.h"
#include "errors.h"
#include "sendinput_backend.h"
#include "version.h"

namespace {

constexpr wchar_t kSourceName[] = L"TestBox.InputController";

HRESULT hresultFor(testbox::InputCode code) {
    switch (code) {
        case testbox::InputCode::Ok: return S_OK;
        case testbox::InputCode::InvalidArgument: return E_INVALIDARG;
        case testbox::InputCode::NotArmed: return INPUT_E_NOT_ARMED;
        case testbox::InputCode::DriverUnavailable: return INPUT_E_DRIVER_UNAVAILABLE;
        case testbox::InputCode::DriverError: return INPUT_E_DRIVER_ERROR;
        case testbox::InputCode::MoveFailed: return INPUT_E_MOVE_FAILED;
        case testbox::InputCode::UnsupportedOperation: return INPUT_E_UNSUPPORTED_OPERATION;
        case testbox::InputCode::RolloverFull: return INPUT_E_ROLLOVER_FULL;
        case testbox::InputCode::InvalidState: return INPUT_E_INVALID_STATE;
        case testbox::InputCode::UnsupportedCharacter: return INPUT_E_UNSUPPORTED_CHARACTER;
        case testbox::InputCode::ShuttingDown: return INPUT_E_SHUTTING_DOWN;
        case testbox::InputCode::Aborted: return INPUT_E_ABORTED;
        case testbox::InputCode::InternalError: return INPUT_E_INTERNAL_ERROR;
    }
    return INPUT_E_INTERNAL_ERROR;
}

bool required(void* pointer) {
    return pointer != nullptr;
}

}  // namespace

// COM 的类工厂走这里：默认的 SendInput 后端，不依赖任何驱动。
HRESULT InputControllerObject::create(REFIID riid, void** ppv) {
    return createWithBackend(std::make_shared<testbox::SendInputBackend>(), testbox::InputConfig{}, riid, ppv);
}

HRESULT InputControllerObject::createWithBackend(std::shared_ptr<testbox::InputBackend> backend,
                                                 const testbox::InputConfig& config, REFIID riid, void** ppv) {
    if (ppv == nullptr) {
        return E_POINTER;
    }
    *ppv = nullptr;
    // 进程内组件不能在加载器锁里做事，所以放在创建对象时：坐标和截图都按物理像素工作。
    comlib::ensureProcessDpiAwareness();
    // COM 的边界上不能让异常穿出去：核心不接受空后端或不合法的配置时，在这里换成 HRESULT。
    const std::string problem = backend ? testbox::validateConfig(config) : std::string("backend must not be null");
    if (!problem.empty()) {
        return comlib::setError(E_INVALIDARG, kSourceName, IID_IInputController, comlib::widen(problem));
    }
    auto* object = new (std::nothrow) InputControllerObject(std::move(backend), config);
    if (object == nullptr) {
        return E_OUTOFMEMORY;
    }
    return object->handOver(riid, ppv);
}

// InputCore 析构时释放全部按键和鼠标键并停止看门狗：对象消失时不会留下按下状态。
InputControllerObject::InputControllerObject(std::shared_ptr<testbox::InputBackend> backend,
                                             const testbox::InputConfig& config)
    : core_(std::move(backend), config) {}

InputControllerObject::~InputControllerObject() = default;

HRESULT InputControllerObject::handOver(REFIID riid, void** ppv) {
    const HRESULT hr = QueryInterface(riid, ppv);
    Release();  // 构造时的那一个引用
    return hr;
}

// ---- IUnknown ----

HRESULT STDMETHODCALLTYPE InputControllerObject::QueryInterface(REFIID riid, void** ppv) {
    if (ppv == nullptr) {
        return E_POINTER;
    }
    *ppv = nullptr;
    if (::IsEqualIID(riid, IID_IUnknown) || ::IsEqualIID(riid, IID_IDispatch) ||
        ::IsEqualIID(riid, IID_IInputController)) {
        *ppv = static_cast<IInputController*>(this);
    } else if (::IsEqualIID(riid, IID_ISupportErrorInfo)) {
        *ppv = static_cast<ISupportErrorInfo*>(this);
    } else {
        return E_NOINTERFACE;
    }
    AddRef();
    return S_OK;
}

ULONG STDMETHODCALLTYPE InputControllerObject::AddRef() {
    return ++ref_;
}

ULONG STDMETHODCALLTYPE InputControllerObject::Release() {
    const ULONG remaining = --ref_;
    if (remaining == 0) {
        delete this;
    }
    return remaining;
}

// ---- IDispatch ----

HRESULT STDMETHODCALLTYPE InputControllerObject::GetTypeInfoCount(UINT* count) {
    return getTypeInfoCount(count);
}

HRESULT STDMETHODCALLTYPE InputControllerObject::GetTypeInfo(UINT index, LCID lcid, ITypeInfo** info) {
    return getTypeInfo(IID_IInputController, index, lcid, info);
}

HRESULT STDMETHODCALLTYPE InputControllerObject::GetIDsOfNames(REFIID riid, LPOLESTR* names, UINT nameCount, LCID lcid,
                                                              DISPID* ids) {
    return getIdsOfNames(IID_IInputController, riid, names, nameCount, lcid, ids);
}

HRESULT STDMETHODCALLTYPE InputControllerObject::Invoke(DISPID memberId, REFIID riid, LCID lcid, WORD flags,
                                                       DISPPARAMS* params, VARIANT* result, EXCEPINFO* excepInfo,
                                                       UINT* argError) {
    return invoke(static_cast<IInputController*>(this), IID_IInputController, memberId, riid, lcid, flags, params, result,
                  excepInfo, argError);
}

HRESULT STDMETHODCALLTYPE InputControllerObject::InterfaceSupportsErrorInfo(REFIID riid) {
    return ::IsEqualIID(riid, IID_IInputController) ? S_OK : S_FALSE;
}

// ---- 只读状态 ----

HRESULT STDMETHODCALLTYPE InputControllerObject::get_Version(BSTR* value) {
    if (!required(value)) {
        return E_POINTER;
    }
    comlib::Bstr version(comlib::widen(TESTBOX_INPUT_VERSION));
    *value = version.get() == nullptr ? nullptr : version.detach();
    return *value != nullptr ? S_OK : E_OUTOFMEMORY;
}

HRESULT STDMETHODCALLTYPE InputControllerObject::get_KeyTableVersion(LONG* value) {
    if (!required(value)) {
        return E_POINTER;
    }
    *value = TESTBOX_INPUT_KEY_TABLE_VERSION;
    return S_OK;
}

HRESULT STDMETHODCALLTYPE InputControllerObject::get_Armed(VARIANT_BOOL* value) {
    if (!required(value)) {
        return E_POINTER;
    }
    *value = core_.status().armed ? VARIANT_TRUE : VARIANT_FALSE;
    return S_OK;
}

HRESULT STDMETHODCALLTYPE InputControllerObject::get_Connected(VARIANT_BOOL* value) {
    if (!required(value)) {
        return E_POINTER;
    }
    *value = core_.status().connected ? VARIANT_TRUE : VARIANT_FALSE;
    return S_OK;
}

HRESULT STDMETHODCALLTYPE InputControllerObject::get_ShuttingDown(VARIANT_BOOL* value) {
    if (!required(value)) {
        return E_POINTER;
    }
    *value = core_.status().shuttingDown ? VARIANT_TRUE : VARIANT_FALSE;
    return S_OK;
}

HRESULT STDMETHODCALLTYPE InputControllerObject::get_ReleaseConfirmed(VARIANT_BOOL* value) {
    if (!required(value)) {
        return E_POINTER;
    }
    *value = core_.status().releaseConfirmed ? VARIANT_TRUE : VARIANT_FALSE;
    return S_OK;
}

HRESULT STDMETHODCALLTYPE InputControllerObject::get_HeldKeys(SAFEARRAY** value) {
    return stringArray(core_.status().heldKeys, value);
}

HRESULT STDMETHODCALLTYPE InputControllerObject::get_HeldButtons(SAFEARRAY** value) {
    return stringArray(core_.status().heldButtons, value);
}

HRESULT STDMETHODCALLTYPE InputControllerObject::get_ArmContext(BSTR* value) {
    if (!required(value)) {
        return E_POINTER;
    }
    comlib::Bstr context(comlib::widen(core_.status().armContext));
    *value = context.get() == nullptr ? nullptr : context.detach();
    return *value != nullptr ? S_OK : E_OUTOFMEMORY;
}

HRESULT STDMETHODCALLTYPE InputControllerObject::get_LastError(BSTR* value) {
    if (!required(value)) {
        return E_POINTER;
    }
    comlib::Bstr error(comlib::widen(core_.status().lastError));
    *value = error.get() == nullptr ? nullptr : error.detach();
    return *value != nullptr ? S_OK : E_OUTOFMEMORY;
}

HRESULT STDMETHODCALLTYPE InputControllerObject::get_ExpiredHoldCount(LONG* value) {
    if (!required(value)) {
        return E_POINTER;
    }
    // 计数在 2^31 次长按到期之后回绕；它只用来发现“发生过释放”，不影响安全性。
    *value = static_cast<LONG>(core_.status().expiredHoldCount & 0x7FFFFFFF);
    return S_OK;
}

HRESULT STDMETHODCALLTYPE InputControllerObject::get_LastExpiredKeys(SAFEARRAY** value) {
    return stringArray(core_.status().lastExpiredKeys, value);
}

HRESULT STDMETHODCALLTYPE InputControllerObject::get_LastExpiredButtons(SAFEARRAY** value) {
    return stringArray(core_.status().lastExpiredButtons, value);
}

HRESULT STDMETHODCALLTYPE InputControllerObject::get_SupportsRelativeMove(VARIANT_BOOL* value) {
    if (!required(value)) {
        return E_POINTER;
    }
    *value = core_.status().capabilities.relativeMove ? VARIANT_TRUE : VARIANT_FALSE;
    return S_OK;
}

HRESULT STDMETHODCALLTYPE InputControllerObject::get_SupportsAbsoluteMove(VARIANT_BOOL* value) {
    if (!required(value)) {
        return E_POINTER;
    }
    *value = core_.status().capabilities.absoluteMove ? VARIANT_TRUE : VARIANT_FALSE;
    return S_OK;
}

HRESULT STDMETHODCALLTYPE InputControllerObject::get_SupportsScroll(VARIANT_BOOL* value) {
    if (!required(value)) {
        return E_POINTER;
    }
    *value = core_.status().capabilities.scroll ? VARIANT_TRUE : VARIANT_FALSE;
    return S_OK;
}

HRESULT STDMETHODCALLTYPE InputControllerObject::get_SupportsKeyHold(VARIANT_BOOL* value) {
    if (!required(value)) {
        return E_POINTER;
    }
    *value = core_.status().capabilities.keyHold ? VARIANT_TRUE : VARIANT_FALSE;
    return S_OK;
}

HRESULT STDMETHODCALLTYPE InputControllerObject::get_SupportsModifiers(VARIANT_BOOL* value) {
    if (!required(value)) {
        return E_POINTER;
    }
    *value = core_.status().capabilities.modifiers ? VARIANT_TRUE : VARIANT_FALSE;
    return S_OK;
}

// ---- 设置 ----

HRESULT STDMETHODCALLTYPE InputControllerObject::get_MaxTextLength(LONG* value) {
    if (!required(value)) {
        return E_POINTER;
    }
    *value = core_.config().maxTextLength;
    return S_OK;
}

HRESULT STDMETHODCALLTYPE InputControllerObject::put_MaxTextLength(LONG value) {
    return updateConfig([value](testbox::InputConfig& config) { config.maxTextLength = value; });
}

HRESULT STDMETHODCALLTYPE InputControllerObject::get_MaxHoldMs(LONG* value) {
    if (!required(value)) {
        return E_POINTER;
    }
    *value = core_.config().maxHoldMs;
    return S_OK;
}

HRESULT STDMETHODCALLTYPE InputControllerObject::put_MaxHoldMs(LONG value) {
    return updateConfig([value](testbox::InputConfig& config) { config.maxHoldMs = value; });
}

HRESULT STDMETHODCALLTYPE InputControllerObject::get_PressDelayMs(LONG* value) {
    if (!required(value)) {
        return E_POINTER;
    }
    *value = core_.config().pressDelayMs;
    return S_OK;
}

HRESULT STDMETHODCALLTYPE InputControllerObject::put_PressDelayMs(LONG value) {
    return updateConfig([value](testbox::InputConfig& config) { config.pressDelayMs = value; });
}

HRESULT STDMETHODCALLTYPE InputControllerObject::get_TypeCharDelayMs(LONG* value) {
    if (!required(value)) {
        return E_POINTER;
    }
    *value = core_.config().typeCharDelayMs;
    return S_OK;
}

HRESULT STDMETHODCALLTYPE InputControllerObject::put_TypeCharDelayMs(LONG value) {
    return updateConfig([value](testbox::InputConfig& config) { config.typeCharDelayMs = value; });
}

HRESULT STDMETHODCALLTYPE InputControllerObject::get_WatchdogTickMs(LONG* value) {
    if (!required(value)) {
        return E_POINTER;
    }
    *value = core_.config().watchdogTickMs;
    return S_OK;
}

HRESULT STDMETHODCALLTYPE InputControllerObject::put_WatchdogTickMs(LONG value) {
    return updateConfig([value](testbox::InputConfig& config) { config.watchdogTickMs = value; });
}

HRESULT STDMETHODCALLTYPE InputControllerObject::get_MoveToEnabled(VARIANT_BOOL* value) {
    if (!required(value)) {
        return E_POINTER;
    }
    *value = core_.config().moveToEnabled ? VARIANT_TRUE : VARIANT_FALSE;
    return S_OK;
}

HRESULT STDMETHODCALLTYPE InputControllerObject::put_MoveToEnabled(VARIANT_BOOL value) {
    return updateConfig(
        [value](testbox::InputConfig& config) { config.moveToEnabled = value != VARIANT_FALSE; });
}

// ---- 控制 ----

HRESULT STDMETHODCALLTYPE InputControllerObject::Arm(BSTR context) {
    std::string contextUtf8;
    HRESULT hr = stringArgument(context, contextUtf8);
    if (FAILED(hr)) {
        return hr;
    }
    return finish(core_.arm(contextUtf8));
}

HRESULT STDMETHODCALLTYPE InputControllerObject::Disarm(VARIANT_BOOL* released) {
    if (!required(released)) {
        return E_POINTER;
    }
    *released = VARIANT_FALSE;
    const testbox::InputResult result = core_.disarm();
    if (result.code != testbox::InputCode::Ok) {
        return finish(result);
    }
    *released = result.released ? VARIANT_TRUE : VARIANT_FALSE;
    return result.released ? S_OK : finish(result);
}

HRESULT STDMETHODCALLTYPE InputControllerObject::ReleaseAll(VARIANT_BOOL* released) {
    if (!required(released)) {
        return E_POINTER;
    }
    *released = VARIANT_FALSE;
    const testbox::InputResult result = core_.releaseAll();
    if (result.code != testbox::InputCode::Ok) {
        return finish(result);
    }
    *released = result.released ? VARIANT_TRUE : VARIANT_FALSE;
    return result.released ? S_OK : finish(result);
}

HRESULT STDMETHODCALLTYPE InputControllerObject::Abort() {
    core_.abort();
    comlib::clearError();
    return S_OK;
}

HRESULT STDMETHODCALLTYPE InputControllerObject::Shutdown(VARIANT_BOOL* released) {
    if (!required(released)) {
        return E_POINTER;
    }
    *released = VARIANT_FALSE;
    const testbox::InputResult result = core_.shutdown();
    if (result.code != testbox::InputCode::Ok) {
        return finish(result);
    }
    *released = result.released ? VARIANT_TRUE : VARIANT_FALSE;
    return result.released ? S_OK : finish(result);
}

// ---- 鼠标 ----

// 涉及坐标的动作都在 Per-Monitor V2 的线程上下文里执行：桌面矩形、光标位置和 SendInput 用同一套物理像素坐标。
HRESULT STDMETHODCALLTYPE InputControllerObject::MoveRelative(LONG dx, LONG dy) {
    comlib::DpiScope dpiScope;
    return finish(core_.moveRelative(dx, dy));
}

HRESULT STDMETHODCALLTYPE InputControllerObject::MoveTo(LONG x, LONG y) {
    comlib::DpiScope dpiScope;
    return finish(core_.moveTo(x, y));
}

HRESULT STDMETHODCALLTYPE InputControllerObject::Click(BSTR button) {
    std::string name;
    HRESULT hr = stringArgument(button, name);
    if (FAILED(hr)) {
        return hr;
    }
    return finish(core_.click(name));
}

HRESULT STDMETHODCALLTYPE InputControllerObject::ClickAt(BSTR button, LONG x, LONG y) {
    std::string name;
    HRESULT hr = stringArgument(button, name);
    if (FAILED(hr)) {
        return hr;
    }
    comlib::DpiScope dpiScope;
    return finish(core_.clickAt(name, x, y));
}

HRESULT STDMETHODCALLTYPE InputControllerObject::ButtonDown(BSTR button) {
    std::string name;
    HRESULT hr = stringArgument(button, name);
    if (FAILED(hr)) {
        return hr;
    }
    return finish(core_.buttonDown(name));
}

HRESULT STDMETHODCALLTYPE InputControllerObject::ButtonUp(BSTR button) {
    std::string name;
    HRESULT hr = stringArgument(button, name);
    if (FAILED(hr)) {
        return hr;
    }
    return finish(core_.buttonUp(name));
}

// ---- 键盘 ----

HRESULT STDMETHODCALLTYPE InputControllerObject::KeyTap(BSTR key) {
    std::string name;
    HRESULT hr = stringArgument(key, name);
    if (FAILED(hr)) {
        return hr;
    }
    return finish(core_.keyTap(name, {}));
}

HRESULT STDMETHODCALLTYPE InputControllerObject::KeyTapWith(BSTR key, SAFEARRAY* modifiers) {
    std::string name;
    HRESULT hr = stringArgument(key, name);
    if (FAILED(hr)) {
        return hr;
    }
    std::vector<std::wstring> modifierNames;
    if (!comlib::readStringArray(modifiers, modifierNames)) {
        return comlib::setError(E_INVALIDARG, kSourceName, IID_IInputController, L"modifiers must be an array of strings");
    }
    std::vector<std::string> names;
    names.reserve(modifierNames.size());
    for (const std::wstring& modifier : modifierNames) {
        std::string utf8;
        if (!comlib::tryNarrow(modifier, utf8)) {
            return comlib::setError(E_INVALIDARG, kSourceName, IID_IInputController,
                                    L"modifiers must be an array of strings");
        }
        names.push_back(std::move(utf8));
    }
    return finish(core_.keyTap(name, names));
}

HRESULT STDMETHODCALLTYPE InputControllerObject::KeyDown(BSTR key) {
    std::string name;
    HRESULT hr = stringArgument(key, name);
    if (FAILED(hr)) {
        return hr;
    }
    return finish(core_.keyDown(name));
}

HRESULT STDMETHODCALLTYPE InputControllerObject::KeyUp(BSTR key) {
    std::string name;
    HRESULT hr = stringArgument(key, name);
    if (FAILED(hr)) {
        return hr;
    }
    return finish(core_.keyUp(name));
}

HRESULT STDMETHODCALLTYPE InputControllerObject::TypeText(BSTR text, LONG* typed) {
    if (!required(typed)) {
        return E_POINTER;
    }
    *typed = 0;
    std::string utf8;
    const HRESULT hr = stringArgument(text, utf8);
    if (FAILED(hr)) {
        return hr;
    }
    const testbox::InputResult result = core_.typeText(utf8);
    if (result.code == testbox::InputCode::Ok) {
        *typed = result.typed;
    }
    return finish(result);
}

// ---- 内部 ----

HRESULT InputControllerObject::finish(const testbox::InputResult& result) {
    if (result.code == testbox::InputCode::Ok) {
        comlib::clearError();
        if (result.released) {
            return S_OK;
        }
        // 动作完成了，但之后的释放没有得到确认（例如动作执行期间收到了中止）。
        return comlib::setError(INPUT_E_RELEASE_UNCONFIRMED, kSourceName, IID_IInputController,
                                L"the action finished, but releasing the held keys and buttons could not be confirmed");
    }
    std::wstring description = comlib::widen(result.message);
    if (result.code == testbox::InputCode::MoveFailed) {
        description += L" (cursor at " + std::to_wstring(result.x) + L", " + std::to_wstring(result.y) + L")";
    } else if (result.code == testbox::InputCode::Aborted && result.typed > 0) {
        description += L" (" + std::to_wstring(result.typed) + L" characters were typed)";
    }
    if (!result.released) {
        description += L"; releasing the held keys and buttons could not be confirmed";
    }
    return comlib::setError(hresultFor(result.code), kSourceName, IID_IInputController, description);
}

HRESULT InputControllerObject::stringArgument(BSTR value, std::string& out) {
    out.clear();
    if (value == nullptr) {
        return S_OK;  // 空指针按空串处理，由核心按“未知名称”拒绝
    }
    if (!comlib::tryNarrow(comlib::bstrToString(value), out)) {
        return comlib::setError(E_INVALIDARG, kSourceName, IID_IInputController,
                                L"the string argument is not valid UTF-16");
    }
    return S_OK;
}

HRESULT InputControllerObject::stringArray(const std::vector<std::string>& names, SAFEARRAY** value) const {
    if (!required(value)) {
        return E_POINTER;
    }
    *value = nullptr;
    std::vector<std::wstring> items;
    items.reserve(names.size());
    for (const std::string& name : names) {
        items.push_back(comlib::widen(name));
    }
    *value = comlib::createStringArray(items);
    return *value != nullptr ? S_OK : E_OUTOFMEMORY;
}
