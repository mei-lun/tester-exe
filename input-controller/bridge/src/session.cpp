#include "session.h"

#include <optional>
#include <utility>

namespace hidbridge {

BridgeSession::BridgeSession(LineIo& io, std::shared_ptr<InputBackend> backend, const BridgeConfig& config,
                             AbortCheck abortCheck)
    : io_(io) {
    core_ = std::make_unique<BridgeCore>(
        std::move(backend), config, [this](const std::string& line) { writeLine(line); },
        std::move(abortCheck));
}

BridgeSession::~BridgeSession() {
    core_->shutdown();
}

void BridgeSession::writeLine(const std::string& line) {
    std::lock_guard<std::mutex> lock(writeMutex_);
    io_.writeLine(line);
}

int BridgeSession::run() {
    writeLine(core_->readyLine());
    std::string line;
    for (;;) {
        const LineStatus status = io_.readLine(line, kMaxLineBytes);
        if (status == LineStatus::Eof) {
            // stdin 关闭意味着对端已经断开：释放全部输入后退出。
            core_->shutdown();
            return 0;
        }
        if (status == LineStatus::TooLong) {
            writeLine(formatErrorLine(std::nullopt, "LINE_TOO_LONG",
                                      "a request line must not exceed " + std::to_string(kMaxLineBytes) + " bytes"));
            continue;
        }
        if (!line.empty() && line.back() == '\r') {
            line.pop_back();  // 容忍 CRLF
        }
        const ParseResult parsed = parseRequestLine(line);
        if (!parsed.ok) {
            // 读不出 id 的请求无法与任何命令对应，id 写 null，调用方不能把它当作当前命令的结果。
            const std::optional<std::int64_t> id = parsed.hasId ? std::optional<std::int64_t>(parsed.id) : std::nullopt;
            writeLine(formatErrorLine(id, parsed.code, parsed.message));
            continue;
        }
        writeLine(core_->handle(parsed.request));
        if (core_->fatal()) {
            return kExitFatal;
        }
        if (core_->shuttingDown()) {
            return 0;
        }
    }
}

}  // namespace hidbridge
