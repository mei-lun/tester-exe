// HIDDriverBridge：通过 stdin/stdout 的 JSON Lines 协议把一个输入后端暴露给 Python。
// 本文件只负责进程级设置（二进制 stdio、DPI 感知、单实例）和把各部分接起来；
// 协议、状态机和设备适配分别在 protocol.cpp、bridge_core.cpp、sendinput_backend.cpp、hiddriver_backend.cpp。
// 默认后端是 SendInput，不依赖驱动；--backend hiddriver 才去用 HIDDriver 的虚拟设备。

#include <fcntl.h>
#include <io.h>
#include <windows.h>

#include <cstddef>
#include <cstdint>
#include <cstdio>
#include <cstdlib>
#include <cstring>
#include <exception>
#include <limits>
#include <memory>
#include <string>

#include "bridge_core.h"
#include "hiddriver_backend.h"
#include "sendinput_backend.h"
#include "session.h"
#include "version.h"

namespace {

using hidbridge::AbortCheck;
using hidbridge::BridgeConfig;
using hidbridge::BridgeSession;
using hidbridge::HidDriverBackend;
using hidbridge::InputBackend;
using hidbridge::LineIo;
using hidbridge::LineStatus;
using hidbridge::SendInputBackend;

// stdin/stdout 的行读写。全部走二进制模式，避免 CRT 做换行转换。
class StdioIo final : public LineIo {
public:
    LineStatus readLine(std::string& line, std::size_t maxBytes) override {
        line.clear();
        bool overLimit = false;
        for (;;) {
            const int ch = std::fgetc(stdin);
            if (ch == EOF) {
                // 没有换行就结束的最后一行不完整，直接按 EOF 处理。
                return LineStatus::Eof;
            }
            if (ch == '\n') {
                return overLimit ? LineStatus::TooLong : LineStatus::Ok;
            }
            if (line.size() < maxBytes) {
                line.push_back(static_cast<char>(ch));
            } else {
                // 超长的行读完即弃，不把无界数据留在内存里。
                overLimit = true;
            }
        }
    }

    void writeLine(const std::string& line) override {
        std::fwrite(line.data(), 1, line.size(), stdout);
        std::fputc('\n', stdout);
        std::fflush(stdout);
    }
};

// stdin 是管道且写端已经关闭时返回 true。控制台或重定向的文件不做判断。
bool stdinClosed() {
    const HANDLE handle = GetStdHandle(STD_INPUT_HANDLE);
    if (handle == nullptr || handle == INVALID_HANDLE_VALUE) {
        return false;
    }
    DWORD pipeFlags = 0;
    if (!GetNamedPipeInfo(handle, nullptr, nullptr, nullptr, &pipeFlags)) {
        return false;
    }
    return PeekNamedPipe(handle, nullptr, 0, nullptr, nullptr, nullptr) == FALSE;
}

struct Options {
    bool stdio = false;
    // 默认的 SendInput 不依赖驱动；HIDDriver 后端需要那台机器上装了它的测试签名驱动。
    std::string backend = "sendinput";
    BridgeConfig config;
    std::string error;
};

bool parseNumber(const char* text, std::int32_t& out) {
    if (text == nullptr || *text == '\0') {
        return false;
    }
    char* end = nullptr;
    const long value = std::strtol(text, &end, 10);
    if (end == text || end == nullptr || *end != '\0') {
        return false;
    }
    if (value < static_cast<long>((std::numeric_limits<std::int32_t>::min)()) ||
        value > static_cast<long>((std::numeric_limits<std::int32_t>::max)())) {
        return false;
    }
    out = static_cast<std::int32_t>(value);
    return true;
}

Options parseOptions(int argc, char** argv) {
    Options options;
    for (int i = 1; i < argc; ++i) {
        const std::string arg = argv[i];
        if (arg == "--stdio") {
            options.stdio = true;
            continue;
        }
        if (arg == "--enable-move-to") {
            options.config.moveToEnabled = true;
            continue;
        }
        if (arg == "--backend") {
            const bool known = i + 1 < argc &&
                               (std::strcmp(argv[i + 1], "sendinput") == 0 || std::strcmp(argv[i + 1], "hiddriver") == 0);
            if (!known) {
                options.error = "--backend requires \"sendinput\" or \"hiddriver\"";
                return options;
            }
            options.backend = argv[i + 1];
            ++i;
            continue;
        }
        std::int32_t* target = nullptr;
        if (arg == "--max-text-length") {
            target = &options.config.maxTextLength;
        } else if (arg == "--max-hold-ms") {
            target = &options.config.maxHoldMs;
        } else if (arg == "--press-delay-ms") {
            target = &options.config.pressDelayMs;
        } else if (arg == "--type-char-delay-ms") {
            target = &options.config.typeCharDelayMs;
        } else if (arg == "--move-timeout-ms") {
            target = &options.config.moveTimeoutMs;
        } else if (arg == "--watchdog-tick-ms") {
            target = &options.config.watchdogTickMs;
        }
        if (target == nullptr) {
            options.error = "unknown argument: " + arg;
            return options;
        }
        if (i + 1 >= argc || !parseNumber(argv[i + 1], *target)) {
            options.error = arg + " requires an integer argument";
            return options;
        }
        ++i;
    }
    const std::string problem = hidbridge::validateConfig(options.config);
    if (!problem.empty()) {
        options.error = problem;
    }
    return options;
}

void printUsage() {
    const BridgeConfig defaults;
    std::fprintf(stderr, "HIDDriverBridge %s (protocol %d)\n", HIDBRIDGE_VERSION, HIDBRIDGE_PROTOCOL_VERSION);
    std::fputs("usage: HIDDriverBridge.exe --stdio [options]\n", stderr);
    std::fputs("  --stdio                  speak the JSON Lines protocol on stdin/stdout (required)\n", stderr);
    std::fprintf(stderr, "  --max-text-length N      max characters per type_text, 1..%d (default %d)\n",
                 hidbridge::kHardMaxTextLength, defaults.maxTextLength);
    std::fprintf(stderr, "  --max-hold-ms N          auto-release a held key or button after N ms, 1..%d (default %d)\n",
                 hidbridge::kHardMaxHoldMs, defaults.maxHoldMs);
    std::fprintf(stderr, "  --press-delay-ms N       delay between press and release, 0..%d (default %d)\n",
                 hidbridge::kHardMaxPressDelayMs, defaults.pressDelayMs);
    std::fprintf(stderr, "  --type-char-delay-ms N   extra gap between typed characters, 0..%d (default %d)\n",
                 hidbridge::kHardMaxTypeCharDelayMs, defaults.typeCharDelayMs);
    std::fprintf(stderr, "  --move-timeout-ms N      deadline for a closed-loop move, 10..%d (default %d)\n",
                 hidbridge::kHardMaxMoveTimeoutMs, defaults.moveTimeoutMs);
    std::fprintf(stderr, "  --watchdog-tick-ms N     hold watchdog period, %d..%d (default %d)\n",
                 hidbridge::kMinWatchdogTickMs, hidbridge::kHardMaxWatchdogTickMs, defaults.watchdogTickMs);
    std::fputs("  --enable-move-to         allow move_to and click with coordinates (off by default)\n", stderr);
    std::fputs("  --backend NAME           sendinput (default, needs no driver) or hiddriver (needs the HIDDriver driver)\n",
               stderr);
}

}  // namespace

int main(int argc, char** argv) {
    // 后台组件不弹任何系统对话框：设备错误和崩溃报告都不走 UI。
    SetErrorMode(SEM_FAILCRITICALERRORS | SEM_NOGPFAULTERRORBOX | SEM_NOOPENFILEERRORBOX);
    _setmode(_fileno(stdin), _O_BINARY);
    _setmode(_fileno(stdout), _O_BINARY);
    _setmode(_fileno(stderr), _O_BINARY);

    const Options options = parseOptions(argc, argv);
    if (!options.error.empty()) {
        std::fprintf(stderr, "HIDDriverBridge: %s\n", options.error.c_str());
        printUsage();
        return 2;
    }
    if (!options.stdio) {
        printUsage();
        return 2;
    }

    // 坐标统一按物理像素：SendInput 的绝对坐标按虚拟桌面归一化，GetCursorPos 和 SetCursorPos 读写像素
    // （HIDDriver 后端的 moveCursor 也用 GetCursorPos 做闭环反馈）；
    // 进程不声明 DPI 感知时拿到的是被系统缩放过的虚拟坐标。
    if (!SetProcessDpiAwarenessContext(DPI_AWARENESS_CONTEXT_PER_MONITOR_AWARE_V2)) {
        std::fputs("HIDDriverBridge: warning: could not declare per-monitor DPI awareness\n", stderr);
    }

    // 同一会话只允许一个桥接进程：两个实例会各自记录按键状态，互相覆盖对方的释放操作。
    // 对象名里的反斜杠是对象目录的路径分隔符（不是转义符），Local\ 之后直接跟名字。
    SetLastError(ERROR_SUCCESS);
    HANDLE instance = CreateMutexW(nullptr, TRUE, L"Local\\HIDDriverBridge.InputController");
    const DWORD mutexError = GetLastError();
    if (instance == nullptr) {
        std::fprintf(stderr, "HIDDriverBridge: could not create the instance mutex (error %lu)\n",
                     static_cast<unsigned long>(mutexError));
        return 4;
    }
    if (mutexError == ERROR_ALREADY_EXISTS) {
        std::fputs("HIDDriverBridge: another bridge instance is already running in this session\n", stderr);
        return 4;
    }

    int exitCode = 3;
    try {
        std::shared_ptr<InputBackend> backend;
        if (options.backend == "hiddriver") {
            backend = std::make_shared<HidDriverBackend>();
        } else {
            backend = std::make_shared<SendInputBackend>();
        }
        StdioIo io;
        BridgeSession session(io, backend, options.config, &stdinClosed);
        exitCode = session.run();
    } catch (const std::exception& e) {
        std::fprintf(stderr, "HIDDriverBridge: fatal error: %s\n", e.what());
        exitCode = 3;
    }
    if (exitCode == BridgeSession::kExitFatal) {
        // 设备调用卡死：不能销毁仍被占用的对象，响应已经 flush，直接结束进程。
        std::_Exit(exitCode);
    }
    if (instance != nullptr) {
        CloseHandle(instance);
    }
    return exitCode;
}
