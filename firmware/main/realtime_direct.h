#pragma once

#include <stdbool.h>
#include <stddef.h>
#include <stdint.h>
#include "esp_err.h"

/* Captured input is mono signed PCM16 at 16 kHz. Output is PCM16 at 24 kHz.
   The sink must consume each buffer before returning. */
typedef esp_err_t (*realtime_audio_sink_t)(const uint8_t *pcm, size_t bytes, void *context);

/* Persistent audio stream. One producer owns each turn. */
esp_err_t realtime_stream_start(const char *api_key);
esp_err_t realtime_stream_begin(realtime_audio_sink_t sink, void *context);
esp_err_t realtime_stream_write(const int16_t *samples, size_t count);
esp_err_t realtime_stream_finish(bool cancel);

bool realtime_stream_ready(void);
void realtime_stream_disconnect(void);
bool realtime_stream_end_requested(void);
void realtime_stream_interrupt(void);
