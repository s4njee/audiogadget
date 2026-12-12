#include "wake_audio.h"
#ifdef ESP_PLATFORM
#include "sdkconfig.h"
#endif

#include <math.h>
#include <string.h>

#define TRAILING_FRAMES 5
#define MIN_VOICE_FRAMES 4

void wake_audio_reset(wake_audio_t *audio)
{
    audio->next_frame = 0;
    audio->history_count = 0;
    audio->used = 0;
    audio->last_voice = 0;
    audio->voiced_frames = 0;
}

void wake_audio_remember(wake_audio_t *audio, const int16_t frame[WAKE_FRAME_SAMPLES])
{
    memcpy(audio->history[audio->next_frame], frame, sizeof(audio->history[0]));
    audio->next_frame = (audio->next_frame + 1) % WAKE_HISTORY_FRAMES;
    if (audio->history_count < WAKE_HISTORY_FRAMES) {
        audio->history_count++;
    }
}

bool wake_audio_push(wake_audio_t *audio, const int16_t frame[WAKE_FRAME_SAMPLES],
                     int16_t *utterance)
{
    float sum = 0.0f, squares = 0.0f;
    for (size_t i = 0; i < WAKE_FRAME_SAMPLES; i++) {
        float sample = frame[i];
        sum += sample;
        squares += sample * sample;
    }
    float mean = sum / WAKE_FRAME_SAMPLES;
    float rms = sqrtf(fmaxf(0.0f, squares / WAKE_FRAME_SAMPLES - mean * mean));
    bool voiced = rms > fmaxf(180.0f, audio->noise_rms * 2.8f);

    if (audio->used == 0) {
        wake_audio_remember(audio, frame);
        audio->voiced_frames = voiced ? audio->voiced_frames + 1 : 0;
        if (!voiced) {
            audio->noise_rms += 0.05f * (rms - audio->noise_rms);
        }
        if (audio->voiced_frames < 2) {
            return false;
        }

        size_t oldest = (audio->next_frame + WAKE_HISTORY_FRAMES - audio->history_count)
                        % WAKE_HISTORY_FRAMES;
        for (size_t i = 0; i < audio->history_count; i++) {
            size_t index = (oldest + i) % WAKE_HISTORY_FRAMES;
            memcpy(utterance + audio->used, audio->history[index], sizeof(audio->history[0]));
            audio->used += WAKE_FRAME_SAMPLES;
        }
        audio->last_voice = audio->used;
        return false;
    }

    memcpy(utterance + audio->used, frame, sizeof(audio->history[0]));
    audio->used += WAKE_FRAME_SAMPLES;
    if (voiced) {
        audio->last_voice = audio->used;
        audio->voiced_frames++;
    }
    size_t silence_frames = 26;  /* 780 ms on the original Wi-Fi path */
#if CONFIG_AUDIOGADGET_USB_VOICE
    /* Allow a natural pause after "Sarah" before the rest of the question. */
    silence_frames = audio->last_voice < SPECTRUM_SAMPLE_RATE ? 16 : 7;
#endif
    if (audio->used < WAKE_MAX_SAMPLES &&
        audio->used - audio->last_voice < silence_frames * WAKE_FRAME_SAMPLES) {
        return false;
    }
    if (audio->voiced_frames < MIN_VOICE_FRAMES) {
        wake_audio_reset(audio);
        return false;
    }
    audio->end_silence_frames = (audio->used - audio->last_voice) / WAKE_FRAME_SAMPLES;
    const size_t trimmed = audio->last_voice + TRAILING_FRAMES * WAKE_FRAME_SAMPLES;
    if (audio->used > trimmed) {
        audio->used = trimmed;
    }
    return true;
}
