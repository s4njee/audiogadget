#pragma once
#include <stdbool.h>
#include <stdint.h>
#include "esp_err.h"

#define CALL_FRAME 512 /* 32 ms at 16 kHz */
typedef enum { CALL_NONE, CALL_START, CALL_END } call_command_t;
typedef struct {
    int16_t *pcm;
    bool speech;
    bool loud;
    call_command_t command;
} call_frame_t;

esp_err_t call_commands_init(void);
void call_commands_reset(void);
bool call_commands_process(const int16_t *mic, call_frame_t *out);
