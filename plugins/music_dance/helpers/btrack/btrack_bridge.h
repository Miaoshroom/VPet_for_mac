#ifndef VPET_BTRACK_BRIDGE_H
#define VPET_BTRACK_BRIDGE_H

#include <stddef.h>
#include <stdint.h>

#ifdef __cplusplus
extern "C" {
#endif

typedef struct BtAudioRing BtAudioRing;
typedef struct BTrackBridgeContext BTrackBridgeContext;

BtAudioRing* bt_ring_create(size_t power_of_two_capacity);
void bt_ring_destroy(BtAudioRing* ring);
void bt_ring_clear(BtAudioRing* ring);
void bt_ring_write_interleaved(
    BtAudioRing* ring,
    const float* interleaved,
    size_t frame_count,
    size_t channels,
    uint64_t end_host_ns
);
size_t bt_ring_drain(
    BtAudioRing* ring,
    float* dst,
    size_t dst_capacity,
    uint64_t* out_end_host_ns
);

BTrackBridgeContext* bt_create(void);
void bt_destroy(BTrackBridgeContext* ctx);
void bt_reset(BTrackBridgeContext* ctx);
void bt_push(
    BTrackBridgeContext* ctx,
    const float* pcm_44100,
    size_t count,
    double* out_bpm,
    int* out_beat_event,
    double* out_beat_age_samples
);

#ifdef __cplusplus
}
#endif

#endif
