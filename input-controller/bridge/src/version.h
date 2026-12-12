#pragma once

// 桥接程序版本与协议常量。协议或键表有变化时必须递增；
// Python 端 input_controller/protocol.py 保存同一组数值，测试会核对两边一致。
#define HIDBRIDGE_VERSION "0.1.0"
#define HIDBRIDGE_PROTOCOL_VERSION 1
#define HIDBRIDGE_KEY_TABLE_VERSION 1
