#pragma once

#include <stdbool.h>
#include <stddef.h>
#include <stdint.h>

#include "esp_err.h"

#define SPECTRUM_SAMPLE_RATE 16000
#define SPECTRUM_HOP 256

typedef struct {
    uint8_t red;
    uint8_t green;
    uint8_t blue;
} spectrum_rgb_t;

/* One capture task owns the sample history and FFT workspace. */
esp_err_t spectrum_init(void);
void spectrum_reset(void);
bool spectrum_push(const int16_t *samples, size_t count, int rate, spectrum_rgb_t *color);
