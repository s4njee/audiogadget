#include "spectrum.h"

#include <math.h>
#include <string.h>

#include "dsps_fft2r.h"
#include "dsps_wind_hann.h"

#define FFT_SIZE (2 * SPECTRUM_HOP)
#define MAX_BRIGHTNESS 96.0f
#define NOISE_FLOOR_DBFS (-52.0f)
#define BRIGHTNESS_RANGE_DB 36.0f

static int16_t s_pcm[FFT_SIZE];
static float s_window[FFT_SIZE];
static float s_fft[2 * FFT_SIZE] __attribute__((aligned(16)));
static float s_twiddles[FFT_SIZE] __attribute__((aligned(16)));
static float s_levels[3];
static size_t s_next_sample;
static bool s_buffer_full;

esp_err_t spectrum_init(void)
{
    esp_err_t err = dsps_fft2r_init_fc32(s_twiddles, FFT_SIZE);
    if (err == ESP_OK) {
        dsps_wind_hann_f32(s_window, FFT_SIZE);
    }
    return err;
}

void spectrum_reset(void)
{
    memset(s_pcm, 0, sizeof(s_pcm));
    memset(s_levels, 0, sizeof(s_levels));
    s_next_sample = 0;
    s_buffer_full = false;
}

static spectrum_rgb_t spectrum_color(int rate)
{
    for (size_t i = 0; i < FFT_SIZE; i++) {
        float sample = s_pcm[(s_next_sample + i) % FFT_SIZE] / 32768.0f;
        s_fft[2 * i] = sample * s_window[i];
        s_fft[2 * i + 1] = 0.0f;
    }
    dsps_fft2r_fc32(s_fft, FFT_SIZE);
    dsps_bit_rev_fc32(s_fft, FFT_SIZE);

    /* Ignore DC and sub-60 Hz rumble. Each band is the summed FFT power
       corrected for a one-sided spectrum and Hann window energy. */
    const int edges[] = { 63 * FFT_SIZE / rate, 250 * FFT_SIZE / rate,
                          2000 * FFT_SIZE / rate, FFT_SIZE / 2 };
    const float power_scale = 16.0f / (3.0f * FFT_SIZE * FFT_SIZE);
    uint8_t rgb[3];
    for (int band = 0; band < 3; band++) {
        float power = 0.0f;
        for (int bin = edges[band]; bin < edges[band + 1]; bin++) {
            float re = s_fft[2 * bin];
            float im = s_fft[2 * bin + 1];
            power += re * re + im * im;
        }

        float db = 10.0f * log10f(fmaxf(power * power_scale, 1e-12f));
        float level = fminf(1.0f, fmaxf(0.0f, (db - NOISE_FLOOR_DBFS) / BRIGHTNESS_RANGE_DB));
        /* Fast attack and slower decay make short transients visible. */
        float response = level > s_levels[band] ? 0.55f : 0.15f;
        s_levels[band] += response * (level - s_levels[band]);
        rgb[band] = (uint8_t)(s_levels[band] * MAX_BRIGHTNESS + 0.5f);
    }
    return (spectrum_rgb_t){ .red = rgb[0], .green = rgb[1], .blue = rgb[2] };
}

bool spectrum_push(const int16_t *samples, size_t count, int rate, spectrum_rgb_t *color)
{
    bool updated = false;
    while (count) {
        size_t to_boundary = SPECTRUM_HOP - s_next_sample % SPECTRUM_HOP;
        size_t batch = count < to_boundary ? count : to_boundary;
        memcpy(s_pcm + s_next_sample, samples, batch * sizeof(*samples));
        s_next_sample = (s_next_sample + batch) % FFT_SIZE;
        s_buffer_full |= s_next_sample == 0;
        if (s_buffer_full && s_next_sample % SPECTRUM_HOP == 0) {
            *color = spectrum_color(rate);
            updated = true;
        }
        samples += batch;
        count -= batch;
    }
    return updated;
}
