#pragma once

// 组件自己的错误码。FACILITY_ITF 里 0x0000–0x01FF 被系统定义占用，自定义错误码从 0x0200 起。
// 参数不合法一律用系统的 E_INVALIDARG；原因说明通过 IErrorInfo 返回。
// 改动这里的编号时同步 README 的“错误码”一节。

#include <windows.h>

constexpr HRESULT MAKE_INPUT_ERROR(int code) {
    return static_cast<HRESULT>(0x80040000u | static_cast<unsigned>(0x0200 + code));
}

constexpr HRESULT INPUT_E_NOT_ARMED = MAKE_INPUT_ERROR(0);              // 0x80040200 还没有 Arm()
constexpr HRESULT INPUT_E_DRIVER_UNAVAILABLE = MAKE_INPUT_ERROR(1);     // 0x80040201 输入后端不可用
constexpr HRESULT INPUT_E_DRIVER_ERROR = MAKE_INPUT_ERROR(2);           // 0x80040202 系统拒绝了输入（常见原因是 UIPI）
constexpr HRESULT INPUT_E_MOVE_FAILED = MAKE_INPUT_ERROR(3);            // 0x80040203 光标到不了目标位置
constexpr HRESULT INPUT_E_UNSUPPORTED_OPERATION = MAKE_INPUT_ERROR(4);  // 0x80040204 绝对移动还没有启用
constexpr HRESULT INPUT_E_ROLLOVER_FULL = MAKE_INPUT_ERROR(5);          // 0x80040205 同时按住的键超过 6 个
constexpr HRESULT INPUT_E_INVALID_STATE = MAKE_INPUT_ERROR(6);          // 0x80040206 当前按住的状态不允许这个动作
constexpr HRESULT INPUT_E_UNSUPPORTED_CHARACTER = MAKE_INPUT_ERROR(7);  // 0x80040207 文本里有无法键入的字符
constexpr HRESULT INPUT_E_SHUTTING_DOWN = MAKE_INPUT_ERROR(8);          // 0x80040208 对象已经 Shutdown()
constexpr HRESULT INPUT_E_ABORTED = MAKE_INPUT_ERROR(9);                // 0x80040209 动作被 Abort() 中止
constexpr HRESULT INPUT_E_RELEASE_UNCONFIRMED = MAKE_INPUT_ERROR(10);  // 0x8004020A 无法确认按键已经全部释放
constexpr HRESULT INPUT_E_INTERNAL_ERROR = MAKE_INPUT_ERROR(11);        // 0x8004020B 组件内部的未预期错误
