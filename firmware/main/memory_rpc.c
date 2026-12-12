#include "sdkconfig.h"
#if CONFIG_AUDIOGADGET_USB_VOICE
#include <stdbool.h>
#include <stdlib.h>
#include <string.h>

#include "esp_heap_caps.h"
#include "memory_card.h"
#include "memory_rpc.h"

#define RECORD_LIMIT (16 * 1024)
#define ID_LENGTH 32
#define HEADER_LENGTH 4

enum memory_operation {
    MEMORY_HEAD = 1,
    MEMORY_GET = 2,
    MEMORY_BEGIN = 3,
    MEMORY_CHUNK = 4,
    MEMORY_COMMIT = 5,
    MEMORY_ADVANCE = 6,
    MEMORY_ABORT = 7,
};

typedef struct {
    char id[ID_LENGTH + 1];
    uint8_t *data;
    size_t length;
    size_t received;
} upload_t;

static upload_t upload;

static uint16_t read_u16(const uint8_t *value)
{
    return value[0] | ((uint16_t)value[1] << 8);
}

static void reset_upload(void)
{
    free(upload.data);
    memset(&upload, 0, sizeof(upload));
}

static void copy_id(char id[ID_LENGTH + 1], const uint8_t *source)
{
    memcpy(id, source, ID_LENGTH);
    id[ID_LENGTH] = '\0';
}

size_t memory_rpc_execute(const uint8_t *request, size_t request_length,
                          uint8_t *reply, size_t reply_capacity)
{
    if (!reply || reply_capacity < HEADER_LENGTH) return 0;
    esp_err_t result = ESP_ERR_INVALID_ARG;
    size_t payload_length = 0;
    if (!request || request_length == 0) goto done;
    const uint8_t *payload = request + 1;
    size_t length = request_length - 1;

    switch (request[0]) {
    case MEMORY_HEAD: {
        if (length) break;
        char id[ID_LENGTH + 1];
        result = memory_card_head(id);
        if (result == ESP_OK) {
            payload_length = strlen(id);
            if (payload_length > reply_capacity - HEADER_LENGTH) {
                result = ESP_ERR_INVALID_SIZE;
                payload_length = 0;
            } else {
                memcpy(reply + HEADER_LENGTH, id, payload_length);
            }
        }
        break;
    }
    case MEMORY_GET: {
        if (length != ID_LENGTH + 4) break;
        char id[ID_LENGTH + 1];
        copy_id(id, payload);
        uint16_t offset = read_u16(payload + ID_LENGTH);
        uint16_t count = read_u16(payload + ID_LENGTH + 2);
        if (!count || count > reply_capacity - HEADER_LENGTH) break;
        result = memory_card_get(id, offset, reply + HEADER_LENGTH, count, &payload_length);
        if (result != ESP_OK) payload_length = 0;
        break;
    }
    case MEMORY_BEGIN: {
        if (length != ID_LENGTH + 2) break;
        uint16_t size = read_u16(payload + ID_LENGTH);
        if (!size || size > RECORD_LIMIT) break;
        /* Allocate before dropping the old upload so a low-memory failure
           cannot accidentally commit a partial new record. */
        uint8_t *buffer = heap_caps_malloc(size, MALLOC_CAP_SPIRAM | MALLOC_CAP_8BIT);
        if (!buffer) {
            result = ESP_ERR_NO_MEM;
            break;
        }
        reset_upload();
        upload.data = buffer;
        upload.length = size;
        copy_id(upload.id, payload);
        result = ESP_OK;
        break;
    }
    case MEMORY_CHUNK: {
        if (!upload.data || length <= 2) break;
        size_t offset = read_u16(payload);
        size_t count = length - 2;
        if (offset > upload.received || count > upload.length - offset) break;
        if (offset < upload.received) {
            if (count > upload.received - offset ||
                memcmp(upload.data + offset, payload + 2, count)) {
                result = ESP_ERR_INVALID_STATE;
                break;
            }
        } else {
            memcpy(upload.data + offset, payload + 2, count);
            upload.received += count;
        }
        result = ESP_OK;
        break;
    }
    case MEMORY_COMMIT:
        if (length || !upload.data || upload.received != upload.length) break;
        result = memory_card_put(upload.id, upload.data, upload.length);
        if (result == ESP_OK) reset_upload();
        break;
    case MEMORY_ADVANCE: {
        if (length != ID_LENGTH * 2) break;
        char expected[ID_LENGTH + 1], next[ID_LENGTH + 1];
        copy_id(expected, payload);
        copy_id(next, payload + ID_LENGTH);
        if (expected[0] == '\0') {
            for (size_t i = 1; i < ID_LENGTH; i++) {
                if (expected[i] != '\0') goto done;
            }
        }
        result = memory_card_advance(expected, next);
        break;
    }
    case MEMORY_ABORT:
        if (length) break;
        reset_upload();
        result = ESP_OK;
        break;
    }

done:
    uint32_t code = (uint32_t)result;
    reply[0] = code & 0xff;
    reply[1] = (code >> 8) & 0xff;
    reply[2] = (code >> 16) & 0xff;
    reply[3] = (code >> 24) & 0xff;
    return HEADER_LENGTH + payload_length;
}
#endif
