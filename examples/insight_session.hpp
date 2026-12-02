#pragma once
#include <cstdint>
#include <cymcp/insight.hpp>
#if CYMCP_INSIGHT_ENABLED
#include <CyInsightLib/CyInsight.hpp>
#include <cstdlib>
#include <iostream>
#include <memory>
#endif

namespace cymcp_example {
// Application-owned, declared before producers so it stops after their destruction.
// No capture is started unless the host explicitly sets CYMCP_TRACE_FILE (UTF-8).
class InsightSession {
#if CYMCP_INSIGHT_ENABLED
    std::unique_ptr<cyi::Session> session_;
#endif
  public:
    InsightSession() noexcept {
#if CYMCP_INSIGHT_ENABLED
        try {
            const auto* file = std::getenv("CYMCP_TRACE_FILE");
            if (!file || !*file)
                return;
            auto session = std::make_unique<cyi::Session>();
            cyi::Config config;
            config.file = file;
            config.live = false; // examples write captures; the host can use Read() for an overlay
            config.max_threads = 128;
            config.events_per_thread = 4096;
            std::string error;
            if (session->Start(config, error))
                session_ = std::move(session);
            else
                std::cerr << "CyInsightLib: " << error << '\n';
        } catch (...) {
            std::cerr << "CyInsightLib: capture could not start\n";
        }
#endif
    }
    ~InsightSession() {
#if CYMCP_INSIGHT_ENABLED
        if (session_) {
            session_->Stop();
            try {
                const auto snapshot = session_->Read();
                if (!snapshot.error.empty())
                    std::cerr << "CyInsightLib: " << snapshot.error << '\n';
            } catch (...) {
            }
        }
#endif
    }
    InsightSession(const InsightSession&) = delete;
    InsightSession& operator=(const InsightSession&) = delete;
};

// Close even when a frame exits through break, continue, return or an exception.
class InsightFrame {
  public:
    explicit InsightFrame([[maybe_unused]] std::uint64_t frame) noexcept {
        CYMCP_INSIGHT_FRAME_BEGIN(frame);
    }
    ~InsightFrame() {
        CYMCP_INSIGHT_FRAME_END();
    }
    InsightFrame(const InsightFrame&) = delete;
    InsightFrame& operator=(const InsightFrame&) = delete;
};
} // namespace cymcp_example
