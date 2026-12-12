#pragma once
#include <stdbool.h>
#include <stddef.h>
#include "driver/i2c_master.h"
void memory_card_start(i2c_master_bus_handle_t bus);
bool memory_card_ready(void);
/* IDs are 32 lowercase hexadecimal characters. Records are immutable. */
esp_err_t memory_card_put(const char *id, const void *data, size_t length);
esp_err_t memory_card_get(const char *id, size_t offset, void *data,
                          size_t capacity, size_t *read_bytes);
/* A blank head denotes a new conversation store. */
esp_err_t memory_card_head(char id[33]);
esp_err_t memory_card_advance(const char *expected, const char *next);
