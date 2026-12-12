#pragma once

#include <stdbool.h>
#include <stddef.h>
#include <stdint.h>

#include "esp_err.h"

typedef bool (*usb_voice_pcm_fn)(const uint8_t *data, size_t bytes, void *context);

esp_err_t usb_voice_init(void);
bool usb_voice_ready(void);
bool usb_voice_memory_active(void);
void usb_voice_report_status(unsigned status);
int usb_voice_ask(const uint8_t *wav, size_t length, bool followup, bool button,
                  bool (*confirm)(void), void (*accepted)(void),
                  usb_voice_pcm_fn pcm, void *context);
int usb_voice_xdis_status(void);
void usb_voice_played(uint32_t first_audio_ms, unsigned refills);
void usb_voice_interrupted(void);
