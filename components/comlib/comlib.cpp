#include "comlib.h"

#include <atomic>
#include <cstring>
#include <limits>
#include <mutex>
#include <new>
#include <utility>

namespace comlib {
namespace {

std::atomic<LONG> g_objectCount{0};
std::atomic<LONG> g_lockCount{0};
HINSTANCE g_instance = nullptr;

std::mutex g_typeInfoMutex;
// 缓存的是裸指针，引用只在 canUnloadNow() 里放掉。带析构的智能指针不能挂在这里：
// DLL 被卸载时（DllMain 和静态析构，都拿着加载器锁）调用 COM 会死锁。
ITypeLib* g_typeLib = nullptr;
std::vector<std::pair<IID, ITypeInfo*>> g_typeInfos;

// 类型库作为资源嵌在本模块里（res\*.rc 的 1 TYPELIB）。
ComPtr<ITypeLib> loadTypeLibFromModule() {
    ComPtr<ITypeLib> typeLib;
    ::LoadTypeLibEx(modulePath().c_str(), REGKIND_NONE, typeLib.put());
    return typeLib;
}

std::wstring guidString(REFGUID guid) {
    wchar_t buffer[40] = {};
    ::StringFromGUID2(guid, buffer, 40);
    return buffer;
}

// 注册表键的 RAII 封装，只做组件登记用到的几个操作。
class RegKey {
public:
    RegKey() = default;
    RegKey(const RegKey&) = delete;
    RegKey& operator=(const RegKey&) = delete;
    ~RegKey() { close(); }

    // 中间各级键不存在时一并创建。
    LSTATUS create(HKEY root, const std::wstring& path) {
        close();
        return ::RegCreateKeyExW(root, path.c_str(), 0, nullptr, 0, KEY_SET_VALUE | KEY_CREATE_SUB_KEY, nullptr, &key_,
                                nullptr);
    }

    // 键不存在时返回 ERROR_FILE_NOT_FOUND，键保持关闭。
    LSTATUS open(HKEY root, const std::wstring& path, REGSAM access) {
        close();
        return ::RegOpenKeyExW(root, path.c_str(), 0, access, &key_);
    }

    void close() {
        if (key_ != nullptr) {
            ::RegCloseKey(key_);
            key_ = nullptr;
        }
    }

    HKEY get() const { return key_; }

    LSTATUS setString(const wchar_t* name, const std::wstring& value) {
        const BYTE* data = reinterpret_cast<const BYTE*>(value.c_str());
        const DWORD bytes = static_cast<DWORD>((value.size() + 1) * sizeof(wchar_t));
        return ::RegSetValueExW(key_, name, 0, REG_SZ, data, bytes);
    }

    // 读字符串值；读不到时返回 false，value 为空。
    bool queryString(const wchar_t* name, std::wstring& value) {
        value.clear();
        DWORD type = 0;
        DWORD bytes = 0;
        LSTATUS status = ::RegQueryValueExW(key_, name, nullptr, &type, nullptr, &bytes);
        if (status != ERROR_SUCCESS || (type != REG_SZ && type != REG_EXPAND_SZ) || bytes < sizeof(wchar_t)) {
            return false;
        }
        std::wstring buffer(bytes / sizeof(wchar_t), L'\0');
        status = ::RegQueryValueExW(key_, name, nullptr, &type, reinterpret_cast<LPBYTE>(buffer.data()), &bytes);
        if (status != ERROR_SUCCESS) {
            return false;
        }
        const std::size_t length = buffer.find(L'\0');
        value = length == std::wstring::npos ? buffer : buffer.substr(0, length);
        return true;
    }

private:
    HKEY key_ = nullptr;
};

class ClassFactory final : public IClassFactory {
public:
    explicit ClassFactory(const ClassEntry& entry) : entry_(entry) {}
    ClassFactory(const ClassFactory&) = delete;
    ClassFactory& operator=(const ClassFactory&) = delete;

    HRESULT STDMETHODCALLTYPE QueryInterface(REFIID riid, void** ppv) override {
        if (ppv == nullptr) {
            return E_POINTER;
        }
        *ppv = nullptr;
        if (::IsEqualIID(riid, IID_IUnknown) || ::IsEqualIID(riid, IID_IClassFactory)) {
            *ppv = static_cast<IClassFactory*>(this);
            AddRef();
            return S_OK;
        }
        return E_NOINTERFACE;
    }

    ULONG STDMETHODCALLTYPE AddRef() override { return ++ref_; }

    ULONG STDMETHODCALLTYPE Release() override {
        const ULONG remaining = --ref_;
        if (remaining == 0) {
            delete this;
        }
        return remaining;
    }

    HRESULT STDMETHODCALLTYPE CreateInstance(IUnknown* outer, REFIID riid, void** ppv) override {
        if (ppv == nullptr) {
            return E_POINTER;
        }
        *ppv = nullptr;
        if (outer != nullptr) {
            return CLASS_E_NOAGGREGATION;
        }
        return entry_.create(riid, ppv);
    }

    HRESULT STDMETHODCALLTYPE LockServer(BOOL lock) override {
        if (lock) {
            ++g_lockCount;
        } else {
            --g_lockCount;
        }
        return S_OK;
    }

private:
    ~ClassFactory() = default;
    // 调用方可能一直拿着类工厂（CoGetClassObject 之后不马上释放）：它活着时 DLL 同样不能卸载。
    ObjectToken token_;
    std::atomic<ULONG> ref_{1};
    const ClassEntry& entry_;
};

// 登记一个类：CLSID、InprocServer32、ProgID 和不带版本号的 ProgID。
bool writeClass(const ClassEntry& entry, HKEY root, const std::wstring& classesRoot, const std::wstring& module) {
    const std::wstring clsid = guidString(*entry.clsid);
    const std::wstring clsidPath = classesRoot + L"\\CLSID\\" + clsid;
    const std::wstring progIdPath = classesRoot + L"\\" + entry.progId;
    RegKey key;
    if (key.create(root, clsidPath) != ERROR_SUCCESS || key.setString(nullptr, entry.displayName) != ERROR_SUCCESS) {
        return false;
    }
    if (key.create(root, clsidPath + L"\\InprocServer32") != ERROR_SUCCESS ||
        key.setString(nullptr, module) != ERROR_SUCCESS || key.setString(L"ThreadingModel", L"Both") != ERROR_SUCCESS) {
        return false;
    }
    if (key.create(root, clsidPath + L"\\ProgID") != ERROR_SUCCESS || key.setString(nullptr, entry.progId) != ERROR_SUCCESS) {
        return false;
    }
    if (key.create(root, progIdPath) != ERROR_SUCCESS || key.setString(nullptr, entry.displayName) != ERROR_SUCCESS) {
        return false;
    }
    if (key.create(root, progIdPath + L"\\CLSID") != ERROR_SUCCESS || key.setString(nullptr, clsid) != ERROR_SUCCESS) {
        return false;
    }
    // 不带版本号的 ProgID 已经指向别的 CLSID 时不改写。
    const std::wstring independentPath = classesRoot + L"\\" + entry.versionIndependentProgId;
    RegKey independent;
    if (independent.open(root, independentPath, KEY_READ) == ERROR_SUCCESS) {
        std::wstring owner;
        independent.queryString(L"CLSID", owner);
        independent.close();
        if (!owner.empty() && _wcsicmp(owner.c_str(), clsid.c_str()) != 0) {
            return true;
        }
    }
    if (independent.create(root, independentPath) != ERROR_SUCCESS ||
        independent.setString(nullptr, entry.displayName) != ERROR_SUCCESS ||
        independent.setString(L"CurVer", entry.progId) != ERROR_SUCCESS) {
        return false;
    }
    return independent.create(root, independentPath + L"\\CLSID") == ERROR_SUCCESS &&
           independent.setString(nullptr, clsid) == ERROR_SUCCESS;
}

// 删除一个类。只删除指向本组件的 ProgID，避免误删别的版本登记的名称。
bool removeClass(const ClassEntry& entry, HKEY root, const std::wstring& classesRoot) {
    const std::wstring clsid = guidString(*entry.clsid);
    const std::wstring clsidPath = classesRoot + L"\\CLSID\\" + clsid;
    RegKey key;
    if (key.open(root, clsidPath, KEY_ALL_ACCESS) == ERROR_SUCCESS) {
        const LSTATUS status = ::RegDeleteTreeW(key.get(), nullptr);
        key.close();
        if (status != ERROR_SUCCESS) {
            return false;
        }
        ::RegDeleteKeyW(root, clsidPath.c_str());
    }

    const auto removeProgId = [&](const wchar_t* progId, bool versionIndependent) {
        const std::wstring path = classesRoot + L"\\" + progId;
        if (key.open(root, path, KEY_ALL_ACCESS) != ERROR_SUCCESS) {
            return true;  // 没有登记过
        }
        std::wstring owner;
        key.queryString(L"CLSID", owner);
        if (!owner.empty() && _wcsicmp(owner.c_str(), clsid.c_str()) != 0) {
            key.close();
            return true;  // 属于别的版本
        }
        if (versionIndependent) {
            // 不带版本号的名称下面可能还有别的版本留下的内容，只删自己写过的两项。
            std::wstring currentVersion;
            if (key.queryString(L"CurVer", currentVersion) && _wcsicmp(currentVersion.c_str(), entry.progId) == 0) {
                ::RegDeleteValueW(key.get(), L"CurVer");
            }
            key.close();
            const std::wstring childPath = path + L"\\CLSID";
            RegKey child;
            if (child.open(root, childPath, KEY_ALL_ACCESS) == ERROR_SUCCESS) {
                child.close();
                ::RegDeleteKeyW(root, childPath.c_str());
            }
            // 别的版本的内容也没有了（最多只剩显示名）时整个键删掉，不留空壳。
            if (key.open(root, path, KEY_ALL_ACCESS) == ERROR_SUCCESS) {
                DWORD subKeys = 0;
                ::RegQueryInfoKeyW(key.get(), nullptr, nullptr, nullptr, &subKeys, nullptr, nullptr, nullptr, nullptr,
                                   nullptr, nullptr, nullptr);
                bool onlyDisplayName = true;
                // 逐个枚举值：有带名字的值（默认值之外）就是别的版本留下的内容，这个键要留着。
                wchar_t name[256];
                for (DWORD index = 0;; ++index) {
                    DWORD length = 256;
                    const LSTATUS status =
                        ::RegEnumValueW(key.get(), index, name, &length, nullptr, nullptr, nullptr, nullptr);
                    if (status == ERROR_NO_MORE_ITEMS) {
                        break;
                    }
                    if (status != ERROR_SUCCESS || length > 0) {
                        onlyDisplayName = false;
                        break;
                    }
                }
                key.close();
                if (onlyDisplayName && subKeys == 0) {
                    ::RegDeleteKeyW(root, path.c_str());
                }
            }
            return true;
        }
        const LSTATUS status = ::RegDeleteTreeW(key.get(), nullptr);
        key.close();
        if (status != ERROR_SUCCESS) {
            return false;
        }
        ::RegDeleteKeyW(root, path.c_str());
        return true;
    };
    return removeProgId(entry.progId, false) && removeProgId(entry.versionIndependentProgId, true);
}

}  // namespace

// ---- 字符串 ----

bool tryWiden(std::string_view utf8, std::wstring& out) {
    out.clear();
    if (utf8.empty()) {
        return true;
    }
    if (utf8.size() > static_cast<std::size_t>((std::numeric_limits<int>::max)())) {
        return false;
    }
    const int size = static_cast<int>(utf8.size());
    const int needed = ::MultiByteToWideChar(CP_UTF8, MB_ERR_INVALID_CHARS, utf8.data(), size, nullptr, 0);
    if (needed <= 0) {
        return false;
    }
    out.resize(static_cast<std::size_t>(needed));
    if (::MultiByteToWideChar(CP_UTF8, MB_ERR_INVALID_CHARS, utf8.data(), size, out.data(), needed) != needed) {
        out.clear();
        return false;
    }
    return true;
}

std::wstring widen(std::string_view utf8) {
    std::wstring out;
    tryWiden(utf8, out);
    return out;
}

bool tryNarrow(std::wstring_view utf16, std::string& out) {
    out.clear();
    if (utf16.empty()) {
        return true;
    }
    if (utf16.size() > static_cast<std::size_t>((std::numeric_limits<int>::max)())) {
        return false;
    }
    const int size = static_cast<int>(utf16.size());
    // WC_ERR_INVALID_CHARS：不成对的代理项算错误，而不是被悄悄替换。
    const int needed =
        ::WideCharToMultiByte(CP_UTF8, WC_ERR_INVALID_CHARS, utf16.data(), size, nullptr, 0, nullptr, nullptr);
    if (needed <= 0) {
        return false;
    }
    out.resize(static_cast<std::size_t>(needed), '\0');
    if (::WideCharToMultiByte(CP_UTF8, WC_ERR_INVALID_CHARS, utf16.data(), size, out.data(), needed, nullptr, nullptr) !=
        needed) {
        out.clear();
        return false;
    }
    return true;
}

std::string narrow(std::wstring_view utf16) {
    std::string out;
    if (tryNarrow(utf16, out)) {
        return out;
    }
    // 含有不成对的代理项时退回尽力转换，结果只能用来写日志。
    const int size = static_cast<int>(utf16.size());
    const int needed = ::WideCharToMultiByte(CP_UTF8, 0, utf16.data(), size, nullptr, 0, nullptr, nullptr);
    if (needed <= 0) {
        return {};
    }
    out.resize(static_cast<std::size_t>(needed), '\0');
    ::WideCharToMultiByte(CP_UTF8, 0, utf16.data(), size, out.data(), needed, nullptr, nullptr);
    return out;
}

// ---- SAFEARRAY ----

namespace {

// 逐个访问一维数组的元素；不是一维数组时返回 false。
template <typename Visit>
bool forEachElement(SAFEARRAY* array, Visit&& visit) {
    if (array == nullptr) {
        return true;
    }
    LONG lower = 0;
    LONG upper = -1;
    if (::SafeArrayGetDim(array) != 1 || FAILED(::SafeArrayGetLBound(array, 1, &lower)) ||
        FAILED(::SafeArrayGetUBound(array, 1, &upper))) {
        return false;
    }
    for (LONG index = lower; index <= upper; ++index) {
        if (!visit(array, index)) {
            return false;
        }
    }
    return true;
}

// 数组的元素类型；不是数组时为 VT_EMPTY。
// SafeArrayGetVartype 对个别数组不给结果，这时退回看数组的特征位。
VARTYPE elementType(SAFEARRAY* array) {
    if (array == nullptr) {
        return VT_EMPTY;
    }
    VARTYPE type = VT_EMPTY;
    if (::SafeArrayGetVartype(array, &type) == S_OK) {
        return type;
    }
    const USHORT features = array->fFeatures;
    if ((features & FADF_BSTR) != 0) {
        return VT_BSTR;
    }
    if ((features & FADF_VARIANT) != 0) {
        return VT_VARIANT;
    }
    return VT_EMPTY;
}

}  // namespace

SAFEARRAY* createStringArray(const std::vector<std::wstring>& items) {
    SAFEARRAY* array = ::SafeArrayCreateVector(VT_BSTR, 0, static_cast<ULONG>(items.size()));
    if (array == nullptr) {
        return nullptr;
    }
    for (LONG index = 0; index < static_cast<LONG>(items.size()); ++index) {
        Bstr element(items[static_cast<std::size_t>(index)]);
        if (element.get() == nullptr || FAILED(::SafeArrayPutElement(array, &index, element.get()))) {
            ::SafeArrayDestroy(array);
            return nullptr;
        }
    }
    return array;
}

SAFEARRAY* createObjectArray(IDispatch* const* items, std::size_t count) {
    SAFEARRAY* array = ::SafeArrayCreateVector(VT_VARIANT, 0, static_cast<ULONG>(count));
    if (array == nullptr) {
        return nullptr;
    }
    for (LONG index = 0; index < static_cast<LONG>(count); ++index) {
        IDispatch* item = items[static_cast<std::size_t>(index)];
        VARIANT element;
        ::VariantInit(&element);
        element.vt = VT_DISPATCH;
        element.pdispVal = item;
        // SAFEARRAY 的 VARIANT 数组里，元素按值传给 SafeArrayPutElement，数组自己会 AddRef。
        const HRESULT put = item != nullptr ? ::SafeArrayPutElement(array, &index, &element) : E_POINTER;
        if (item != nullptr) {
            item->Release();
        }
        if (FAILED(put)) {
            ::SafeArrayDestroy(array);
            return nullptr;
        }
    }
    return array;
}

SAFEARRAY* createLongArray(const std::int32_t* data, std::size_t count) {
    SAFEARRAY* array = ::SafeArrayCreateVector(VT_I4, 0, static_cast<ULONG>(count));
    if (array == nullptr) {
        return nullptr;
    }
    for (LONG index = 0; index < static_cast<LONG>(count); ++index) {
        std::int32_t value = data[static_cast<std::size_t>(index)];
        if (FAILED(::SafeArrayPutElement(array, &index, &value))) {
            ::SafeArrayDestroy(array);
            return nullptr;
        }
    }
    return array;
}

SAFEARRAY* createByteArray(const std::uint8_t* data, std::size_t size) {
    SAFEARRAY* array = ::SafeArrayCreateVector(VT_UI1, 0, static_cast<ULONG>(size));
    if (array == nullptr) {
        return nullptr;
    }
    void* target = nullptr;
    if (FAILED(::SafeArrayAccessData(array, &target))) {
        ::SafeArrayDestroy(array);
        return nullptr;
    }
    if (size != 0) {
        std::memcpy(target, data, size);
    }
    ::SafeArrayUnaccessData(array);
    return array;
}

bool readStringArray(SAFEARRAY* array, std::vector<std::wstring>& items) {
    items.clear();
    const VARTYPE type = elementType(array);
    // 空指针表示“没有传数组”，和空数组一样对待。
    const bool strings = type == VT_BSTR || (array == nullptr);
    const bool variants = type == VT_VARIANT;
    if (!strings && !variants) {
        return false;
    }
    return forEachElement(array, [&](SAFEARRAY* a, LONG index) {
        if (strings) {
            BSTR element = nullptr;
            if (FAILED(::SafeArrayGetElement(a, &index, &element)) || element == nullptr) {
                return false;
            }
            items.push_back(bstrToString(element));
            ::SysFreeString(element);
            return true;
        }
        VARIANT element;
        ::VariantInit(&element);
        if (FAILED(::SafeArrayGetElement(a, &index, &element))) {
            return false;
        }
        const bool isString = element.vt == VT_BSTR && element.bstrVal != nullptr;
        if (isString) {
            items.push_back(bstrToString(element.bstrVal));
        }
        ::VariantClear(&element);
        return isString;
    });
}

bool readLongArray(SAFEARRAY* array, std::vector<std::int32_t>& items) {
    items.clear();
    if (array != nullptr && elementType(array) != VT_I4) {
        return false;
    }
    return forEachElement(array, [&](SAFEARRAY* a, LONG index) {
        std::int32_t value = 0;
        if (FAILED(::SafeArrayGetElement(a, &index, &value))) {
            return false;
        }
        items.push_back(value);
        return true;
    });
}

// ---- 模块状态 ----

HINSTANCE moduleInstance() {
    return g_instance;
}

void setModuleInstance(HINSTANCE instance) {
    g_instance = instance;
}

std::wstring modulePath() {
    std::wstring path(MAX_PATH, L'\0');
    for (;;) {
        const DWORD length = ::GetModuleFileNameW(g_instance, path.data(), static_cast<DWORD>(path.size()));
        if (length == 0) {
            return {};
        }
        if (length < path.size()) {
            path.resize(length);
            return path;
        }
        path.resize(path.size() * 2);
    }
}

void pinModule() {
    HMODULE self = nullptr;
    // 参数是本模块里的一个地址：加载器据此找到模块并给它加一个引用，不改变那个地址的内容。
    ::GetModuleHandleExW(GET_MODULE_HANDLE_EX_FLAG_FROM_ADDRESS, reinterpret_cast<LPCWSTR>(&pinModule), &self);
}

void objectCreated() {
    ++g_objectCount;
}

void objectDestroyed() {
    --g_objectCount;
}

HRESULT canUnloadNow() {
    if (g_objectCount.load() != 0 || g_lockCount.load() != 0) {
        return S_FALSE;
    }
    // 回答“可以卸载”之前先放掉缓存：COM 随后会 FreeLibrary，而 DllMain 里不能调用 COM。
    // 实测：在 DLL_PROCESS_DETACH 里 Release 类型信息对象会卡死在 oleaut32 里。
    releaseCaches();
    return S_OK;
}

void releaseCaches() {
    std::lock_guard<std::mutex> lock(g_typeInfoMutex);
    for (auto& cached : g_typeInfos) {
        cached.second->Release();
    }
    g_typeInfos.clear();
    if (g_typeLib != nullptr) {
        g_typeLib->Release();
        g_typeLib = nullptr;
    }
}

// ---- 类型库与 IDispatch ----

namespace {

// 双接口的 dispinterface 部分，定义在 getTypeInfo 之后。不是双接口时返回空。
ComPtr<ITypeInfo> dispinterfacePart(ITypeInfo* typeInfo);

}  // namespace

HRESULT getTypeInfo(REFIID interfaceIid, ITypeInfo** info) {
    if (info == nullptr) {
        return E_POINTER;
    }
    *info = nullptr;
    std::lock_guard<std::mutex> lock(g_typeInfoMutex);
    if (g_typeLib == nullptr) {
        ComPtr<ITypeLib> typeLib = loadTypeLibFromModule();
        if (!typeLib) {
            return TYPE_E_CANTLOADLIBRARY;
        }
        g_typeLib = typeLib.detach();
    }
    for (auto& cached : g_typeInfos) {
        if (::IsEqualIID(cached.first, interfaceIid)) {
            *info = cached.second;
            (*info)->AddRef();
            return S_OK;
        }
    }
    ComPtr<ITypeInfo> typeInfo;
    HRESULT hr = g_typeLib->GetTypeInfoOfGuid(interfaceIid, typeInfo.put());
    if (FAILED(hr)) {
        return hr;
    }
    // 晚绑定只认 dispinterface：双接口要换成它的 dispinterface 那一半。
    ComPtr<ITypeInfo> dispatchInfo = dispinterfacePart(typeInfo.get());
    // 缓存和调用方各持一个引用。
    ITypeInfo* cached = (dispatchInfo ? dispatchInfo : typeInfo).detach();
    g_typeInfos.emplace_back(interfaceIid, cached);
    cached->AddRef();
    *info = cached;
    return S_OK;
}

namespace {

// 双接口的 dispinterface 部分。ITypeInfo 的 GetIDsOfNames 和 Invoke 只在 dispinterface 上可用，
ComPtr<ITypeInfo> dispinterfacePart(ITypeInfo* typeInfo) {
    TYPEATTR* attributes = nullptr;
    if (FAILED(typeInfo->GetTypeAttr(&attributes))) {
        return {};
    }
    const bool dual = attributes->typekind == TKIND_DISPATCH && (attributes->wTypeFlags & TYPEFLAG_FDUAL) != 0;
    typeInfo->ReleaseTypeAttr(attributes);
    if (!dual) {
        return {};
    }
    // 实现类型 -1 指双接口自己的 dispinterface 那一半。
    HREFTYPE reference = 0;
    if (FAILED(typeInfo->GetRefTypeOfImplType(static_cast<UINT>(-1), &reference))) {
        return {};
    }
    ComPtr<ITypeInfo> part;
    if (FAILED(typeInfo->GetRefTypeInfo(reference, part.put()))) {
        return {};
    }
    return part;
}

}  // namespace

HRESULT TypeLibDispatch::getTypeInfoCount(UINT* count) {
    if (count == nullptr) {
        return E_POINTER;
    }
    *count = 1;
    return S_OK;
}

HRESULT TypeLibDispatch::getTypeInfo(REFIID interfaceIid, UINT index, LCID /*lcid*/, ITypeInfo** info) {
    if (info == nullptr) {
        return E_POINTER;
    }
    *info = nullptr;
    if (index != 0) {
        return DISP_E_BADINDEX;
    }
    return comlib::getTypeInfo(interfaceIid, info);
}

HRESULT TypeLibDispatch::getIdsOfNames(REFIID interfaceIid, REFIID riid, LPOLESTR* names, UINT nameCount,
                                       LCID /*lcid*/, DISPID* ids) {
    if (::IsEqualIID(riid, IID_NULL) == FALSE) {
        return DISP_E_UNKNOWNINTERFACE;
    }
    ComPtr<ITypeInfo> typeInfo;
    HRESULT hr = comlib::getTypeInfo(interfaceIid, typeInfo.put());
    if (FAILED(hr)) {
        return hr;
    }
    return typeInfo->GetIDsOfNames(names, nameCount, ids);
}

HRESULT TypeLibDispatch::invoke(void* self, REFIID interfaceIid, DISPID memberId, REFIID riid, LCID /*lcid*/,
                                WORD flags, DISPPARAMS* params, VARIANT* result, EXCEPINFO* excepInfo,
                                UINT* argError) {
    if (::IsEqualIID(riid, IID_NULL) == FALSE) {
        return DISP_E_UNKNOWNINTERFACE;
    }
    ComPtr<ITypeInfo> typeInfo;
    HRESULT hr = comlib::getTypeInfo(interfaceIid, typeInfo.put());
    if (FAILED(hr)) {
        return hr;
    }
    return typeInfo->Invoke(self, memberId, flags, params, result, excepInfo, argError);
}

// ---- 错误信息 ----

HRESULT setError(HRESULT hresult, const wchar_t* source, REFIID interfaceIid, const std::wstring& description) {
    ComPtr<ICreateErrorInfo> creator;
    if (SUCCEEDED(::CreateErrorInfo(creator.put())) && creator) {
        creator->SetSource(const_cast<LPOLESTR>(source));
        creator->SetDescription(const_cast<LPOLESTR>(description.c_str()));
        creator->SetGUID(interfaceIid);
        ComPtr<IErrorInfo> info;
        if (SUCCEEDED(creator->QueryInterface(IID_IErrorInfo, info.putVoid())) && info) {
            ::SetErrorInfo(0, info.get());
        }
    }
    return hresult;
}

// ---- DLL 导出 ----

HRESULT getClassObject(const Server& server, REFCLSID clsid, REFIID riid, void** ppv) {
    if (ppv == nullptr) {
        return E_POINTER;
    }
    *ppv = nullptr;
    if (::IsEqualIID(riid, IID_IUnknown) == FALSE && ::IsEqualIID(riid, IID_IClassFactory) == FALSE) {
        return E_NOINTERFACE;
    }
    for (std::size_t i = 0; i < server.classCount; ++i) {
        if (::IsEqualCLSID(*server.classes[i].clsid, clsid)) {
            auto* factory = new (std::nothrow) ClassFactory(server.classes[i]);
            *ppv = factory;
            return factory != nullptr ? S_OK : E_OUTOFMEMORY;
        }
    }
    return CLASS_E_CLASSNOTAVAILABLE;
}

HRESULT registerServer(const Server& server, bool install, bool perUser) {
    // 登记到当前用户（HKCU\Software\Classes）不需要管理员；登记到本机要管理员权限。
    const HKEY root = perUser ? HKEY_CURRENT_USER : HKEY_LOCAL_MACHINE;
    const std::wstring classesRoot = L"Software\\Classes";
    std::wstring module = modulePath();
    if (module.empty()) {
        return E_FAIL;
    }

    // 类型库：晚绑定（IDispatch）和跨单元调用靠它取接口定义。
    if (install) {
        ComPtr<ITypeLib> typeLib = loadTypeLibFromModule();
        if (!typeLib) {
            return SELFREG_E_TYPELIB;
        }
        // 登记到当前用户的 API 要可写路径，实际上不会修改它。
        std::vector<wchar_t> writablePath(module.begin(), module.end());
        writablePath.push_back(L'\0');
        const HRESULT hr = perUser ? ::RegisterTypeLibForUser(typeLib.get(), writablePath.data(), nullptr)
                                   : ::RegisterTypeLib(typeLib.get(), module.c_str(), nullptr);
        if (FAILED(hr)) {
            return hr;
        }
    } else {
        // 类型库没有登记过时，UnRegisterTypeLib 报的是 TYPE_E_REGISTRYACCESS（实测），和权限不足分不开。
        // 所以先看登记在不在：不在就跳过，反复卸载不会有副作用。
        RegKey typeLibKey;
        const bool registered =
            typeLibKey.open(root, classesRoot + L"\\TypeLib\\" + guidString(*server.typelibId), KEY_READ) == ERROR_SUCCESS;
        typeLibKey.close();
        if (registered) {
            const HRESULT hr = perUser
                                   ? ::UnRegisterTypeLibForUser(*server.typelibId, server.typelibMajorVersion,
                                                                server.typelibMinorVersion, LOCALE_NEUTRAL, SYS_WIN64)
                                   : ::UnRegisterTypeLib(*server.typelibId, server.typelibMajorVersion,
                                                         server.typelibMinorVersion, LOCALE_NEUTRAL, SYS_WIN64);
            if (FAILED(hr)) {
                return hr;
            }
        }
    }

    for (std::size_t i = 0; i < server.classCount; ++i) {
        const ClassEntry& entry = server.classes[i];
        const bool ok = install ? writeClass(entry, root, classesRoot, module)
                                : removeClass(entry, root, classesRoot);
        if (!ok) {
            return SELFREG_E_CLASS;
        }
    }
    return S_OK;
}

}  // namespace comlib
