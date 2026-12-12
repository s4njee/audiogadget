#pragma once

#include <stdbool.h>
#include <stddef.h>
#include <stdint.h>

#include "spectrum.h"

#define WAKE_FRAME_SAMPLES (SPECTRUM_SAMPLE_RATE * 30 / 1000)
#define WAKE_HISTORY_FRAMES 10
#define WAKE_MAX_SAMPLES (12 * SPECTRUM_SAMPLE_RATE)

typedef struct {
    int16_t history[WAKE_HISTORY_FRAMES][WAKE_FRAME_SAMPLES];
    size_t next_frame;
    size_t history_count;
    size_t used;
    size_t last_voice;
    unsigned end_silence_frames;
    unsigned voiced_frames;
    float noise_rms;
} wake_audio_t;

void wake_audio_reset(wake_audio_t *audio);
void wake_audio_remember(wake_audio_t *audio, const int16_t frame[WAKE_FRAME_SAMPLES]);
bool wake_audio_push(wake_audio_t *audio, const int16_t frame[WAKE_FRAME_SAMPLES],
                     int16_t *utterance);
