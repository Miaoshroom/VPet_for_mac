#include "btrack_bridge.h"

#include "BTrack.h"

#include <algorithm>
#include <atomic>
#include <cmath>
#include <cstring>
#include <memory>
#include <vector>

namespace {

constexpr double kSampleRate = 44100.0;
constexpr int kHopSize = 512;
constexpr int kFrameSize = 1024;
constexpr int kIbiWindowSize = 6;
constexpr double kDefaultNsPerFrame = 20833.33;

}  // namespace

struct BtAudioRing {
    size_t capacity = 0;
    size_t mask = 0;
    std::vector<float> storage;

    alignas(64) std::atomic<uint64_t> write_idx{0};
    alignas(64) std::atomic<uint64_t> read_idx{0};

    std::atomic<uint64_t> ts_seq{0};
    std::atomic<uint64_t> anchor_write_pos{0};
    std::atomic<uint64_t> anchor_end_ns{0};
    std::atomic<double> ns_per_frame{kDefaultNsPerFrame};

    double ns_per_frame_prod = kDefaultNsPerFrame;
    uint64_t prev_end_ns = 0;
};

struct BTrackBridgeContext {
    std::unique_ptr<BTrack> tracker;
    double hop_buf[kHopSize] = {};
    int pending = 0;

    int beats_seen = 0;
    int samples_since_beat = 0;
    double ibi_ring[kIbiWindowSize] = {};
    int ibi_pos = 0;
    int ibi_count = 0;

    double current_bpm = 0.0;

    void reset() {
        tracker = std::make_unique<BTrack>(kHopSize, kFrameSize);
        std::memset(hop_buf, 0, sizeof(hop_buf));
        pending = 0;
        beats_seen = 0;
        samples_since_beat = 0;
        ibi_pos = 0;
        ibi_count = 0;
        current_bpm = 0.0;
    }

    double refined_bpm(double bt_bpm) {
        if (ibi_count >= 2) {
            double sum = 0.0;
            for (int i = 0; i < ibi_count; ++i) {
                sum += ibi_ring[i];
            }
            const double mean_ibi = sum / static_cast<double>(ibi_count);
            if (mean_ibi > 0.0) {
                const double ibi_bpm = 60.0 * kSampleRate / mean_ibi;
                if (std::abs(ibi_bpm - bt_bpm) / bt_bpm <= 0.10) {
                    return ibi_bpm;
                }
                ibi_pos = 0;
                ibi_count = 0;
            }
        }
        return bt_bpm;
    }

    void process_hop(bool& batch_had_beat) {
        // shortcut: hop-level beat timestamp (±5.8ms, <1.5ms after PLL), add low-band onset refinement only if slow acoustic tracks show jitter
        tracker->processAudioFrame(hop_buf);
        const bool beat_due = tracker->beatDueInCurrentFrame();

        if (beats_seen > 0) {
            samples_since_beat += kHopSize;
        }

        if (beat_due) {
            const double bt_bpm = tracker->getCurrentTempoEstimate();
            if (beats_seen > 0 && samples_since_beat > 0 && bt_bpm > 1.0) {
                const double inst_bpm = 60.0 * kSampleRate / static_cast<double>(samples_since_beat);
                if (std::abs(inst_bpm - bt_bpm) / bt_bpm <= 0.15) {
                    ibi_ring[ibi_pos] = static_cast<double>(samples_since_beat);
                    ibi_pos = (ibi_pos + 1) % kIbiWindowSize;
                    if (ibi_count < kIbiWindowSize) {
                        ibi_count += 1;
                    }
                }
            }

            beats_seen += 1;
            samples_since_beat = 0;
            if (bt_bpm > 1.0) {
                current_bpm = refined_bpm(bt_bpm);
            }
            if (beats_seen >= 2) {
                batch_had_beat = true;
            }
        }
    }
};

extern "C" {

BtAudioRing* bt_ring_create(size_t power_of_two_capacity) {
    if (power_of_two_capacity < 2 || (power_of_two_capacity & (power_of_two_capacity - 1)) != 0) {
        return nullptr;
    }
    auto* ring = new BtAudioRing();
    ring->capacity = power_of_two_capacity;
    ring->mask = power_of_two_capacity - 1;
    ring->storage.assign(power_of_two_capacity, 0.0f);
    return ring;
}

void bt_ring_destroy(BtAudioRing* ring) {
    delete ring;
}

void bt_ring_clear(BtAudioRing* ring) {
    if (!ring) {
        return;
    }
    ring->read_idx.store(0, std::memory_order_relaxed);
    ring->write_idx.store(0, std::memory_order_relaxed);
    ring->ts_seq.store(0, std::memory_order_relaxed);
    ring->anchor_write_pos.store(0, std::memory_order_relaxed);
    ring->anchor_end_ns.store(0, std::memory_order_relaxed);
    ring->ns_per_frame.store(kDefaultNsPerFrame, std::memory_order_relaxed);
    ring->ns_per_frame_prod = kDefaultNsPerFrame;
    ring->prev_end_ns = 0;
}

void bt_ring_write_interleaved(
    BtAudioRing* ring,
    const float* interleaved,
    size_t frame_count,
    size_t channels,
    uint64_t end_host_ns
) {
    if (!ring || !interleaved || frame_count == 0 || channels == 0) {
        return;
    }

    const uint64_t w = ring->write_idx.load(std::memory_order_relaxed);
    const uint64_t r = ring->read_idx.load(std::memory_order_acquire);
    const uint64_t used = (w >= r) ? (w - r) : static_cast<uint64_t>(ring->capacity);
    const uint64_t space = (used < ring->capacity) ? (ring->capacity - used) : 0;
    const size_t to_write = static_cast<size_t>(std::min<uint64_t>(frame_count, space));
    if (to_write == 0) {
        ring->prev_end_ns = 0;
        return;
    }

    if (channels == 1) {
        for (size_t i = 0; i < to_write; ++i) {
            const float s = interleaved[i];
            ring->storage[(w + i) & ring->mask] = std::isfinite(s) ? s : 0.0f;
        }
    } else {
        const float inv_ch = 1.0f / static_cast<float>(channels);
        for (size_t i = 0; i < to_write; ++i) {
            float sum = 0.0f;
            const size_t base = i * channels;
            for (size_t ch = 0; ch < channels; ++ch) {
                const float s = interleaved[base + ch];
                sum += std::isfinite(s) ? s : 0.0f;
            }
            ring->storage[(w + i) & ring->mask] = sum * inv_ch;
        }
    }

    uint64_t written_end_ns = 0;
    if (to_write == frame_count && end_host_ns > 0) {
        if (ring->prev_end_ns > 0 && end_host_ns > ring->prev_end_ns) {
            const double inst = static_cast<double>(end_host_ns - ring->prev_end_ns) /
                                static_cast<double>(frame_count);
            if (inst >= 2000.0 && inst <= 150000.0) {
                ring->ns_per_frame_prod = 0.8 * ring->ns_per_frame_prod + 0.2 * inst;
            }
        }
        ring->prev_end_ns = end_host_ns;
        written_end_ns = end_host_ns;
    } else {
        ring->prev_end_ns = 0;
        if (end_host_ns > 0) {
            const uint64_t trim = static_cast<uint64_t>(
                std::llround(static_cast<double>(frame_count - to_write) * ring->ns_per_frame_prod)
            );
            written_end_ns = (end_host_ns > trim) ? (end_host_ns - trim) : 0;
        }
    }

    const uint64_t w1 = w + to_write;
    const uint64_t seq = ring->ts_seq.load(std::memory_order_relaxed);
    ring->ts_seq.store(seq + 1, std::memory_order_relaxed);
    std::atomic_thread_fence(std::memory_order_release);
    ring->anchor_write_pos.store(w1, std::memory_order_relaxed);
    ring->anchor_end_ns.store(written_end_ns, std::memory_order_relaxed);
    ring->ns_per_frame.store(ring->ns_per_frame_prod, std::memory_order_relaxed);
    ring->ts_seq.store(seq + 2, std::memory_order_release);

    ring->write_idx.store(w1, std::memory_order_release);
}

size_t bt_ring_drain(
    BtAudioRing* ring,
    float* dst,
    size_t dst_capacity,
    uint64_t* out_end_host_ns
) {
    if (!ring || (!dst && dst_capacity > 0) || dst_capacity == 0) {
        if (out_end_host_ns) *out_end_host_ns = 0;
        return 0;
    }

    const uint64_t w = ring->write_idx.load(std::memory_order_acquire);
    uint64_t r = ring->read_idx.load(std::memory_order_relaxed);
    uint64_t avail = (w >= r) ? (w - r) : 0;
    if (avail > ring->capacity) {
        r = w - ring->capacity;
        avail = ring->capacity;
    }

    const size_t to_read = static_cast<size_t>(std::min<uint64_t>(avail, dst_capacity));
    if (to_read == 0) {
        if (out_end_host_ns) *out_end_host_ns = 0;
        return 0;
    }

    for (size_t i = 0; i < to_read; ++i) {
        dst[i] = ring->storage[(r + i) & ring->mask];
    }
    const uint64_t end_read_pos = r + to_read;
    ring->read_idx.store(end_read_pos, std::memory_order_release);

    if (out_end_host_ns) {
        uint64_t anchor_pos = 0;
        uint64_t anchor_ns = 0;
        double frame_ns = kDefaultNsPerFrame;
        bool valid = false;
        for (int attempt = 0; attempt < 64; ++attempt) {
            const uint64_t s1 = ring->ts_seq.load(std::memory_order_acquire);
            if (s1 & 1ULL) {
                continue;
            }
            anchor_pos = ring->anchor_write_pos.load(std::memory_order_relaxed);
            anchor_ns = ring->anchor_end_ns.load(std::memory_order_relaxed);
            frame_ns = ring->ns_per_frame.load(std::memory_order_relaxed);
            std::atomic_thread_fence(std::memory_order_acquire);
            const uint64_t s2 = ring->ts_seq.load(std::memory_order_relaxed);
            if (s1 == s2) {
                valid = true;
                break;
            }
        }

        if (!valid || anchor_ns == 0) {
            *out_end_host_ns = 0;
        } else if (anchor_pos == end_read_pos) {
            *out_end_host_ns = anchor_ns;
        } else if (anchor_pos > end_read_pos) {
            const double back = static_cast<double>(anchor_pos - end_read_pos) * frame_ns;
            const uint64_t delta = static_cast<uint64_t>(std::llround(back));
            *out_end_host_ns = (anchor_ns > delta) ? (anchor_ns - delta) : 0;
        } else {
            const double fwd = static_cast<double>(end_read_pos - anchor_pos) * frame_ns;
            *out_end_host_ns = anchor_ns + static_cast<uint64_t>(std::llround(fwd));
        }
    }

    return to_read;
}

BTrackBridgeContext* bt_create(void) {
    auto* ctx = new BTrackBridgeContext();
    ctx->reset();
    return ctx;
}

void bt_destroy(BTrackBridgeContext* ctx) {
    delete ctx;
}

void bt_reset(BTrackBridgeContext* ctx) {
    if (ctx) {
        ctx->reset();
    }
}

void bt_push(
    BTrackBridgeContext* ctx,
    const float* pcm_44100,
    size_t count,
    double* out_bpm,
    int* out_beat_event,
    double* out_beat_age_samples
) {
    if (!ctx) {
        if (out_bpm) *out_bpm = 0.0;
        if (out_beat_event) *out_beat_event = 0;
        if (out_beat_age_samples) *out_beat_age_samples = 0.0;
        return;
    }

    bool batch_had_beat = false;
    if (pcm_44100 && count > 0) {
        for (size_t i = 0; i < count; ++i) {
            const float raw = pcm_44100[i];
            ctx->hop_buf[ctx->pending] = std::isfinite(raw) ? static_cast<double>(raw) : 0.0;
            ctx->pending += 1;
            if (ctx->pending == kHopSize) {
                ctx->process_hop(batch_had_beat);
                ctx->pending = 0;
            }
        }
    }

    if (out_bpm) *out_bpm = (ctx->beats_seen >= 2) ? ctx->current_bpm : 0.0;
    if (out_beat_event) *out_beat_event = batch_had_beat ? 1 : 0;
    if (out_beat_age_samples) {
        *out_beat_age_samples = batch_had_beat
            ? (512.0 + static_cast<double>(ctx->samples_since_beat + ctx->pending))
            : 0.0;
    }
}

}  // extern "C"
