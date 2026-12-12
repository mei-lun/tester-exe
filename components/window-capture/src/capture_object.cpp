// COM 门面的实现：把 capturecore 的结果换成 COM 的类型，把它抛出的 Error 换成 HRESULT 和 IErrorInfo。

#include "capture_object.h"

#include <cmath>
#include <new>
#include <utility>
#include <vector>

#include "errors.h"
#include "version.h"

#include "dpi.h"

namespace capturecom {

namespace {

const wchar_t kSource[] = L"TestBox.WindowCapture";

using testbox::capture::Area;
using testbox::capture::Backend;
using testbox::capture::Code;
using testbox::capture::Error;
using testbox::capture::Frame;
using testbox::capture::ProcessRecord;
using testbox::capture::Rect;
using testbox::capture::WindowRecord;

HWND toWindow(hyper handle) {
    return reinterpret_cast<HWND>(static_cast<INT_PTR>(handle));
}

template <typename Number, typename Value>
HRESULT read(Number* out, Value value) {
    if (out == nullptr) {
        return E_POINTER;
    }
    *out = static_cast<Number>(value);
    return S_OK;
}

HRESULT read(BSTR* out, const std::wstring& text) {
    if (out == nullptr) {
        return E_POINTER;
    }
    *out = nullptr;
    comlib::Bstr copy(text);
    if (copy.get() == nullptr) {
        return E_OUTOFMEMORY;
    }
    *out = copy.detach();
    return S_OK;
}

HRESULT finish(const Error& error, REFIID interfaceIid) {
    HRESULT hr = CAPTURE_E_INVALID_IMAGE;
    switch (error.code()) {
        case Code::UnsupportedBackend: hr = CAPTURE_E_UNSUPPORTED_BACKEND; break;
        case Code::UnsupportedArea: hr = CAPTURE_E_UNSUPPORTED_AREA; break;
        case Code::WindowLost: hr = CAPTURE_E_WINDOW_LOST; break;
        case Code::NotCapturable: hr = CAPTURE_E_NOT_CAPTURABLE; break;
        case Code::Failed: hr = CAPTURE_E_FAILED; break;
        case Code::InvalidImage: break;
    }
    return comlib::setError(hr, kSource, interfaceIid, error.message());
}

// COM 的边界上不能让异常穿出去：核心的 Error 换成 HRESULT 和错误说明，其余的按内存不足处理。
template <typename Action>
HRESULT guarded(REFIID interfaceIid, Action&& action) {
    comlib::clearError();
    try {
        return action();
    } catch (const Error& error) {
        return finish(error, interfaceIid);
    } catch (const std::bad_alloc&) {
        return E_OUTOFMEMORY;
    }
}

// 把记录逐个包成值对象，装进数组。中途失败或者抛异常时，已经造出来的对象由 held 放掉。
template <typename Value, typename Record>
HRESULT objectArray(const std::vector<Record>& records, SAFEARRAY** out) {
    struct Held {
        std::vector<IDispatch*> items;
        ~Held() {
            for (IDispatch* item : items) {
                item->Release();
            }
        }
    } held;
    for (const Record& record : records) {
        IDispatch* item = nullptr;
        const HRESULT hr = makeValue<Value>(IID_IDispatch, reinterpret_cast<void**>(&item), record);
        if (FAILED(hr)) {
            return hr;
        }
        held.items.push_back(item);
    }
    // createObjectArray 接管这些引用：成功时数组自己持有，失败时它放掉。
    SAFEARRAY* array = comlib::createObjectArray(held.items.data(), held.items.size());
    held.items.clear();
    if (array == nullptr) {
        return E_OUTOFMEMORY;
    }
    *out = array;
    return S_OK;
}

HRESULT longArray(const std::vector<std::int32_t>& values, SAFEARRAY** out) {
    SAFEARRAY* array = comlib::createLongArray(values.data(), values.size());
    if (array == nullptr) {
        return E_OUTOFMEMORY;
    }
    *out = array;
    return S_OK;
}

// 把帧写成 24 位的 BMP 文件：文件里的行自下而上，每行补齐到 4 字节（和内存里的排法一致）。
void writeBitmap(const Frame& frame, const std::wstring& path) {
    const testbox::capture::Image& image = frame.image;
    const DWORD bytes = static_cast<DWORD>(image.stride) * static_cast<DWORD>(image.height);
    BITMAPFILEHEADER header = {};
    BITMAPINFOHEADER info = {};
    info.biSize = sizeof(info);
    info.biWidth = image.width;
    info.biHeight = image.height;
    info.biPlanes = 1;
    info.biBitCount = 24;
    info.biCompression = BI_RGB;
    info.biSizeImage = bytes;
    header.bfType = 0x4D42;  // "BM"
    header.bfOffBits = sizeof(header) + sizeof(info);
    header.bfSize = header.bfOffBits + bytes;
    const HANDLE file = ::CreateFileW(path.c_str(), GENERIC_WRITE, 0, nullptr, CREATE_ALWAYS, FILE_ATTRIBUTE_NORMAL, nullptr);
    if (file == INVALID_HANDLE_VALUE) {
        throw Error(Code::Failed, L"创建不了文件 " + path + L"：GetLastError=" + std::to_wstring(::GetLastError()));
    }
    const auto write = [&](const void* data, DWORD size) {
        DWORD written = 0;
        return ::WriteFile(file, data, size, &written, nullptr) && written == size;
    };
    bool ok = write(&header, static_cast<DWORD>(sizeof(header))) && write(&info, static_cast<DWORD>(sizeof(info)));
    for (LONG y = image.height - 1; ok && y >= 0; --y) {
        ok = write(image.pixels.data() + static_cast<std::size_t>(y) * static_cast<std::size_t>(image.stride),
                   static_cast<DWORD>(image.stride));
    }
    ::CloseHandle(file);
    if (!ok) {
        throw Error(Code::Failed, L"写入文件失败: " + path);
    }
}

}  // namespace

// ---- WindowInfoObject ----

HRESULT WindowInfoObject::get_Handle(hyper* value) { return read(value, static_cast<hyper>(reinterpret_cast<INT_PTR>(record_.handle))); }
HRESULT WindowInfoObject::get_Pid(LONG* value) { return read(value, static_cast<LONG>(record_.pid)); }
HRESULT WindowInfoObject::get_Title(BSTR* value) { return read(value, record_.title); }
HRESULT WindowInfoObject::get_ClassName(BSTR* value) { return read(value, record_.className); }
HRESULT WindowInfoObject::get_Left(LONG* value) { return read(value, record_.rect.left); }
HRESULT WindowInfoObject::get_Top(LONG* value) { return read(value, record_.rect.top); }
HRESULT WindowInfoObject::get_Right(LONG* value) { return read(value, record_.rect.right); }
HRESULT WindowInfoObject::get_Bottom(LONG* value) { return read(value, record_.rect.bottom); }
HRESULT WindowInfoObject::get_Width(LONG* value) { return read(value, record_.rect.width()); }
HRESULT WindowInfoObject::get_Height(LONG* value) { return read(value, record_.rect.height()); }

HRESULT WindowInfoObject::get_DisplayTitle(BSTR* value) {
    // 标题为空时用窗口类名和句柄代替。
    const std::wstring text = !record_.title.empty() ? record_.title : record_.className + L" (hwnd=" + std::to_wstring(reinterpret_cast<UINT_PTR>(record_.handle)) + L")";
    return read(value, text);
}

// ---- ProcessInfoObject ----

HRESULT ProcessInfoObject::get_Pid(LONG* value) { return read(value, static_cast<LONG>(record_.pid)); }
HRESULT ProcessInfoObject::get_Name(BSTR* value) { return read(value, record_.name); }
HRESULT ProcessInfoObject::get_WindowCount(LONG* value) { return read(value, record_.windowCount); }

// ---- WindowTargetObject ----

HRESULT WindowTargetObject::get_Handle(hyper* value) { return read(value, static_cast<hyper>(reinterpret_cast<INT_PTR>(handle_))); }
HRESULT WindowTargetObject::get_Pid(LONG* value) { return read(value, static_cast<LONG>(pid_)); }
HRESULT WindowTargetObject::get_CreateTime(DOUBLE* value) { return read(value, createTime_); }

HRESULT WindowTargetObject::Validate() {
    return guarded(IID_IWindowTarget, [&]() -> HRESULT {
        testbox::capture::validateWindowHandle(handle_, pid_);
        // 读不到创建时间（目标进程以更高权限运行）时只核对句柄和 PID。
        if (createTime_ == 0) {
            return S_OK;
        }
        const double current = testbox::capture::processCreateTime(pid_);
        if (current == 0 || std::fabs(current - createTime_) > 0.01) {
            throw Error(Code::WindowLost, L"PID " + std::to_wstring(pid_) + L" 已不是当初选定的进程实例（进程已重启或 PID 被复用）");
        }
        return S_OK;
    });
}

// ---- FrameObject ----

HRESULT FrameObject::get_Width(LONG* value) { return read(value, frame_.image.width); }
HRESULT FrameObject::get_Height(LONG* value) { return read(value, frame_.image.height); }
HRESULT FrameObject::get_Stride(LONG* value) { return read(value, frame_.image.stride); }
HRESULT FrameObject::get_Left(LONG* value) { return read(value, frame_.rect.left); }
HRESULT FrameObject::get_Top(LONG* value) { return read(value, frame_.rect.top); }
HRESULT FrameObject::get_Right(LONG* value) { return read(value, frame_.rect.right); }
HRESULT FrameObject::get_Bottom(LONG* value) { return read(value, frame_.rect.bottom); }
HRESULT FrameObject::get_Backend(BSTR* value) { return read(value, std::wstring(testbox::capture::backendName(frame_.backend))); }
HRESULT FrameObject::get_Area(BSTR* value) { return read(value, std::wstring(testbox::capture::areaName(frame_.area))); }

HRESULT FrameObject::get_Pixels(SAFEARRAY** value) {
    if (value == nullptr) {
        return E_POINTER;
    }
    *value = comlib::createByteArray(frame_.image.pixels.data(), frame_.image.pixels.size());
    return *value != nullptr ? S_OK : E_OUTOFMEMORY;
}

HRESULT FrameObject::SaveAsBmp(BSTR path) {
    return guarded(IID_ICapturedFrame, [&]() -> HRESULT {
        const std::wstring file = comlib::bstrToString(path);
        if (file.empty()) {
            return E_INVALIDARG;
        }
        writeBitmap(frame_, file);
        return S_OK;
    });
}

// ---- WindowCaptureObject ----

HRESULT WindowCaptureObject::create(REFIID riid, void** ppv) {
    if (ppv == nullptr) {
        return E_POINTER;
    }
    *ppv = nullptr;
    // 进程内组件不能在加载器锁里做事，所以放在创建对象时：矩形和截图都按物理像素工作。
    comlib::ensureProcessDpiAwareness();
    auto* object = new (std::nothrow) WindowCaptureObject();
    return object != nullptr ? object->handOver(riid, ppv) : E_OUTOFMEMORY;
}

HRESULT WindowCaptureObject::get_Version(BSTR* value) { return read(value, std::wstring(L"" TESTBOX_CAPTURE_VERSION)); }

HRESULT WindowCaptureObject::get_DesktopRect(SAFEARRAY** value) {
    if (value == nullptr) {
        return E_POINTER;
    }
    *value = nullptr;
    return guarded(IID_IWindowCapture, [&] {
        const Rect desktop = testbox::capture::desktopRect();
        return longArray({static_cast<std::int32_t>(desktop.left), static_cast<std::int32_t>(desktop.top),
                          static_cast<std::int32_t>(desktop.right), static_cast<std::int32_t>(desktop.bottom)},
                         value);
    });
}

HRESULT WindowCaptureObject::ListWindowsForPid(LONG pid, SAFEARRAY** windows) {
    if (windows == nullptr) {
        return E_POINTER;
    }
    *windows = nullptr;
    return guarded(IID_IWindowCapture, [&] {
        return objectArray<WindowInfoObject>(testbox::capture::listWindowsForPid(static_cast<DWORD>(pid)), windows);
    });
}

HRESULT WindowCaptureObject::FindWindowsByTitle(LONG pid, BSTR titleContains, SAFEARRAY** windows) {
    if (windows == nullptr) {
        return E_POINTER;
    }
    *windows = nullptr;
    return guarded(IID_IWindowCapture, [&] {
        const std::vector<WindowRecord> found =
            testbox::capture::filterByTitle(testbox::capture::listWindowsForPid(static_cast<DWORD>(pid)), comlib::bstrToString(titleContains));
        return objectArray<WindowInfoObject>(found, windows);
    });
}

HRESULT WindowCaptureObject::GetWindowInfo(hyper handle, IWindowInfo** info) {
    if (info == nullptr) {
        return E_POINTER;
    }
    *info = nullptr;
    return guarded(IID_IWindowCapture, [&] {
        return makeValue<WindowInfoObject>(IID_IWindowInfo, reinterpret_cast<void**>(info), testbox::capture::windowInfo(toWindow(handle)));
    });
}

HRESULT WindowCaptureObject::FindPidsByProcessName(BSTR executableName, SAFEARRAY** pids) {
    if (pids == nullptr) {
        return E_POINTER;
    }
    *pids = nullptr;
    return guarded(IID_IWindowCapture, [&] {
        std::vector<std::int32_t> found;
        for (DWORD pid : testbox::capture::findPidsByProcessName(comlib::bstrToString(executableName))) {
            found.push_back(static_cast<std::int32_t>(pid));
        }
        return longArray(found, pids);
    });
}

HRESULT WindowCaptureObject::ListProcessesWithWindows(SAFEARRAY** processes) {
    if (processes == nullptr) {
        return E_POINTER;
    }
    *processes = nullptr;
    return guarded(IID_IWindowCapture, [&] {
        return objectArray<ProcessInfoObject>(testbox::capture::listProcessesWithWindows(), processes);
    });
}

HRESULT WindowCaptureObject::GetProcessName(LONG pid, BSTR* name) {
    return guarded(IID_IWindowCapture, [&] { return read(name, testbox::capture::processName(static_cast<DWORD>(pid))); });
}

HRESULT WindowCaptureObject::GetProcessCreateTime(LONG pid, DOUBLE* seconds) {
    return guarded(IID_IWindowCapture, [&] { return read(seconds, testbox::capture::processCreateTime(static_cast<DWORD>(pid))); });
}

HRESULT WindowCaptureObject::CreateTarget(hyper handle, LONG pid, IWindowTarget** target) {
    if (target == nullptr) {
        return E_POINTER;
    }
    *target = nullptr;
    return guarded(IID_IWindowCapture, [&]() -> HRESULT {
        const HWND window = toWindow(handle);
        // pid 为 0 时取窗口当前所属的进程；给了 pid 就必须是它，否则这个目标永远核对不过。
        const DWORD owner = testbox::capture::validateWindowHandle(window, static_cast<DWORD>(pid));
        return makeValue<WindowTargetObject>(IID_IWindowTarget, reinterpret_cast<void**>(target), window, owner,
                                             testbox::capture::processCreateTime(owner));
    });
}

HRESULT WindowCaptureObject::ValidateWindow(hyper handle, LONG expectedPid, LONG* pid) {
    return guarded(IID_IWindowCapture, [&] {
        return read(pid, static_cast<LONG>(testbox::capture::validateWindowHandle(toWindow(handle), static_cast<DWORD>(expectedPid))));
    });
}

HRESULT WindowCaptureObject::Capture(hyper handle, BSTR backend, BSTR area, LONG expectedPid, VARIANT_BOOL fullContent,
                                     ICapturedFrame** frame) {
    if (frame == nullptr) {
        return E_POINTER;
    }
    *frame = nullptr;
    return guarded(IID_IWindowCapture, [&]() -> HRESULT {
        const std::wstring backendText = comlib::bstrToString(backend);
        const std::wstring areaText = comlib::bstrToString(area);
        Backend backendId = Backend::WindowDc;
        if (!testbox::capture::parseBackend(backendText, backendId)) {
            throw Error(Code::UnsupportedBackend, L"unsupported capture backend: " + backendText +
                                                      L"；可选 window_dc, print_window, screen_region");
        }
        Area areaId = Area::Window;
        if (!testbox::capture::parseArea(areaText, areaId)) {
            throw Error(Code::UnsupportedArea, L"unsupported capture area: " + areaText + L"；可选 window, client");
        }
        Frame captured = testbox::capture::capture(toWindow(handle), backendId, areaId, static_cast<DWORD>(expectedPid),
                                                   fullContent != VARIANT_FALSE);
        return makeValue<FrameObject>(IID_ICapturedFrame, reinterpret_cast<void**>(frame), std::move(captured));
    });
}

}  // namespace capturecom
