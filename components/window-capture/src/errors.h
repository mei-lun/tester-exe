#pragma once

// 组件自己的错误码。FACILITY_ITF 里 0x0000–0x01FF 被系统定义占用，自定义错误码从 0x0300 起
// （0x02xx 是输入组件的）。参数不合法一律用系统的 E_INVALIDARG；原因说明通过 IErrorInfo 返回。
// 改动这里的编号时同步 README 的“错误码”一节。

#include <windows.h>

constexpr HRESULT MAKE_CAPTURE_ERROR(int code) {
    return static_cast<HRESULT>(0x80040000u | static_cast<unsigned>(0x0300 + code));
}

constexpr HRESULT CAPTURE_E_UNSUPPORTED_BACKEND = MAKE_CAPTURE_ERROR(0);  // 0x80040300 不认识的截图后端
constexpr HRESULT CAPTURE_E_UNSUPPORTED_AREA = MAKE_CAPTURE_ERROR(1);     // 0x80040301 该后端不支持这个区域
constexpr HRESULT CAPTURE_E_WINDOW_LOST = MAKE_CAPTURE_ERROR(2);          // 0x80040302 窗口句柄已失效，或已属于别的进程
constexpr HRESULT CAPTURE_E_NOT_CAPTURABLE = MAKE_CAPTURE_ERROR(3);       // 0x80040303 窗口当前不可截取
constexpr HRESULT CAPTURE_E_FAILED = MAKE_CAPTURE_ERROR(4);               // 0x80040304 截图失败
constexpr HRESULT CAPTURE_E_INVALID_IMAGE = MAKE_CAPTURE_ERROR(5);        // 0x80040305 得到的图像不合法
