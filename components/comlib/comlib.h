#pragma once

// 两个 COM 组件共用的样板：模块状态、类工厂、基于类型库的 IDispatch、错误信息和注册表登记。
// 每个组件构建时把它和自己的源码一起编进各自的 DLL；这里不向 COM 暴露任何接口。

#ifndef WIN32_LEAN_AND_MEAN
#define WIN32_LEAN_AND_MEAN
#endif
#ifndef NOMINMAX
#define NOMINMAX
#endif
#include <windows.h>
#include <objbase.h>
#include <oaidl.h>
#include <olectl.h>
#include <oleauto.h>

#include <cstdint>
#include <string>
#include <string_view>
#include <vector>

namespace comlib {

// ---- COM 指针与 BSTR ----

// 只移动的 COM 智能指针；放不进容器的场合直接用 detach()/put()。
template <typename T>
class ComPtr {
public:
    ComPtr() = default;
    explicit ComPtr(T* ptr) : ptr_(ptr) {}
    ComPtr(const ComPtr&) = delete;
    ComPtr& operator=(const ComPtr&) = delete;
    ComPtr(ComPtr&& other) noexcept : ptr_(other.detach()) {}
    ComPtr& operator=(ComPtr&& other) noexcept {
        if (this != &other) {
            reset();
            ptr_ = other.detach();
        }
        return *this;
    }
    ~ComPtr() { reset(); }

    T* get() const { return ptr_; }
    T* operator->() const { return ptr_; }
    // 交给会 AddRef 的输出参数：先放掉原来持有的引用。
    T** put() {
        reset();
        return &ptr_;
    }
    void** putVoid() { return reinterpret_cast<void**>(put()); }
    explicit operator bool() const { return ptr_ != nullptr; }

    void reset() {
        if (ptr_ != nullptr) {
            ptr_->Release();
            ptr_ = nullptr;
        }
    }

    T* detach() {
        T* ptr = ptr_;
        ptr_ = nullptr;
        return ptr;
    }

private:
    T* ptr_ = nullptr;
};

// BSTR 的 RAII 封装。
class Bstr {
public:
    Bstr() = default;
    explicit Bstr(const std::wstring& value) : value_(::SysAllocStringLen(value.data(), static_cast<UINT>(value.size()))) {}
    Bstr(const Bstr&) = delete;
    Bstr& operator=(const Bstr&) = delete;
    ~Bstr() { ::SysFreeString(value_); }

    BSTR get() const { return value_; }
    BSTR* put() {
        ::SysFreeString(value_);
        value_ = nullptr;
        return &value_;
    }
    BSTR detach() {
        BSTR value = value_;
        value_ = nullptr;
        return value;
    }

private:
    BSTR value_ = nullptr;
};

inline std::wstring bstrToString(BSTR value) {
    return value == nullptr ? std::wstring() : std::wstring(value, ::SysStringLen(value));
}

// ---- 字符串转换（UTF-8 与 UTF-16）----
// 输入不是合法的 UTF-8 / UTF-16 时返回 false，out 为空串。
bool tryWiden(std::string_view utf8, std::wstring& out);
bool tryNarrow(std::wstring_view utf16, std::string& out);
// 尽力转换：转换不了时返回空串，只适合写日志。
std::wstring widen(std::string_view utf8);
std::string narrow(std::wstring_view utf16);

// ---- SAFEARRAY ----
// 失败（内存不足）时返回 nullptr。
SAFEARRAY* createStringArray(const std::vector<std::wstring>& items);
SAFEARRAY* createLongArray(const std::int32_t* data, std::size_t count);
SAFEARRAY* createByteArray(const std::uint8_t* data, std::size_t size);
// 一维对象数组，元素是 VT_DISPATCH（脚本语言里就是对象组成的数组）。每个指针带着的一个引用在这里放掉：
// 成功时数组自己持有引用，失败时一并放掉，调用方两种情况都不用管。
SAFEARRAY* createObjectArray(IDispatch* const* items, std::size_t count);
// 读取一维字符串数组（BSTR 数组，或元素都是字符串的 VARIANT 数组）和 I4 数组。
// array 为空指针时 items 为空并返回 true；类型不符时返回 false。
bool readStringArray(SAFEARRAY* array, std::vector<std::wstring>& items);
bool readLongArray(SAFEARRAY* array, std::vector<std::int32_t>& items);

// ---- 模块状态 ----
HINSTANCE moduleInstance();
void setModuleInstance(HINSTANCE instance);
// 给本模块自己加一个引用，进程结束之前卸载不掉。DLL 的 DllMain 在 DLL_PROCESS_ATTACH 里调用。
// 实测（Windows 11 build 26300）：宿主做完进程里最后一次 CoUninitialize 之后，只要有在 COM 存活期间
// 创建的线程退出（比如对象的看门狗线程在析构时结束），COM 就会卸载进程内服务器，不再询问
// DllCanUnloadNow。宿主在这之后才析构对象（Python 解释器退出时的垃圾回收、被异常回溯引用着的对象）
// 的话，析构剩下的代码就执行在已经解除映射的内存里。组件自己挡不住这次卸载，只能让它卸载不掉。
void pinModule();
std::wstring modulePath();
// 对象的构造和析构各调用一次；还有活着的对象时 DLL 不能卸载。
void objectCreated();
void objectDestroyed();

// 把上面的计数挂在一个成员上。声明成对象的第一个数据成员：成员按声明的逆序析构，等对象的其他成员
// （比如对象自己的线程）都结束之后，它才把计数减掉，DllCanUnloadNow 报告的才是真实情况。
class ObjectToken {
public:
    ObjectToken() { objectCreated(); }
    ObjectToken(const ObjectToken&) = delete;
    ObjectToken& operator=(const ObjectToken&) = delete;
    ~ObjectToken() { objectDestroyed(); }
};
// 没有活着的对象和锁时，先放掉缓存的类型信息，再回答 S_OK。
// DllMain 里不要做任何 COM 调用：COM 收到 S_OK 后就卸载 DLL。
HRESULT canUnloadNow();
void releaseCaches();

// ---- 类型库与 IDispatch ----
// 从本模块的资源里取出实现接口 interfaceIid 所需的类型信息，结果已 AddRef。
HRESULT getTypeInfo(REFIID interfaceIid, ITypeInfo** info);

// 双接口的 IDispatch 实现：派生类把 IDispatch 的四个方法转发到这里，并在 invoke 里给出
// “指向派生类所实现的那个接口”的指针，ITypeInfo::Invoke 用它在类型库里找到对应的成员。
class TypeLibDispatch {
protected:
    HRESULT getTypeInfoCount(UINT* count);
    HRESULT getTypeInfo(REFIID interfaceIid, UINT index, LCID lcid, ITypeInfo** info);
    HRESULT getIdsOfNames(REFIID interfaceIid, REFIID riid, LPOLESTR* names, UINT nameCount, LCID lcid, DISPID* ids);
    // 参数顺序与 IDispatch::Invoke 相同，只是多一个 self：实现该双接口的对象指针。
    HRESULT invoke(void* self, REFIID interfaceIid, DISPID memberId, REFIID riid, LCID lcid, WORD flags,
                   DISPPARAMS* params, VARIANT* result, EXCEPINFO* excepInfo, UINT* argError);
};

// ---- 错误信息 ----
// 失败返回之前调用：调用方通过 IErrorInfo（Python 的 com_error、C# 的 COMException）读到来源和原因。
// 返回值就是传给调用方的 hresult。
HRESULT setError(HRESULT hresult, const wchar_t* source, REFIID interfaceIid, const std::wstring& description);
inline void clearError() { ::SetErrorInfo(0, nullptr); }

// ---- DLL 导出 ----
// 创建对象实例；不传聚合用的外部 IUnknown（本项目的组件不支持聚合）。
using InstanceFactory = HRESULT (*)(REFIID riid, void** ppv);

struct ClassEntry {
    const CLSID* clsid;
    const wchar_t* progId;                    // 带版本号的 ProgID，例如 TestBox.InputController.1
    const wchar_t* versionIndependentProgId;  // 例如 TestBox.InputController
    const wchar_t* displayName;               // 写进注册表的组件名称
    InstanceFactory create;
};

struct Server {
    const wchar_t* name;  // 组件名，写进错误信息
    const GUID* typelibId;
    unsigned short typelibMajorVersion;
    unsigned short typelibMinorVersion;
    const ClassEntry* classes;
    std::size_t classCount;
};

// DllGetClassObject / DllRegisterServer / DllUnregisterServer / DllInstall 的通用实现。
// perUser 为 true 时登记到当前用户（HKCU\Software\Classes，不需要管理员）；否则登记到本机（需要管理员）。
HRESULT getClassObject(const Server& server, REFCLSID clsid, REFIID riid, void** ppv);
HRESULT registerServer(const Server& server, bool install, bool perUser);

}  // namespace comlib
