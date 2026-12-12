#pragma once

#include <cstddef>
#include <memory>
#include <mutex>
#include <string>

#include "bridge_core.h"
#include "input_backend.h"
#include "protocol.h"

namespace hidbridge {

enum class LineStatus { Ok, TooLong, Eof };

// 会话循环依赖的行读写接口。真实实现是 stdin/stdout，单元测试用内存实现。
class LineIo {
public:
    virtual ~LineIo() = default;
    // 读到换行为止，换行符不放入 line。单行超过 maxBytes 时丢弃多余部分并返回 TooLong。
    virtual LineStatus readLine(std::string& line, std::size_t maxBytes) = 0;
    virtual void writeLine(const std::string& line) = 0;
};

// 桥接进程的主循环：先发 ready 握手，再逐行处理请求，直到对端关闭 stdin 或收到 shutdown。
class BridgeSession {
public:
    BridgeSession(LineIo& io, std::shared_ptr<InputBackend> backend, const BridgeConfig& config,
                  AbortCheck abortCheck);
    ~BridgeSession();
    BridgeSession(const BridgeSession&) = delete;
    BridgeSession& operator=(const BridgeSession&) = delete;

    // 返回进程退出码：0 正常结束，kExitFatal 是设备调用卡死后的强制退出。
    int run();

    static constexpr int kExitFatal = 3;

private:
    // 主线程与看门狗线程都会写 stdout，写入必须串行。
    void writeLine(const std::string& line);

    LineIo& io_;
    std::mutex writeMutex_;
    std::unique_ptr<BridgeCore> core_;
};

}  // namespace hidbridge
