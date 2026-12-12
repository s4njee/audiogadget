#pragma once

#include <stddef.h>
#include <stdint.h>

/* Called by the serialized USB owner. Replies start with a little-endian
   esp_err_t, followed by operation-specific bytes. */
size_t memory_rpc_execute(const uint8_t *request, size_t request_length,
                          uint8_t *reply, size_t reply_capacity);
