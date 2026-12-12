#include "sdkconfig.h"

#if CONFIG_AUDIOGADGET_USB_VOICE
#include <stdatomic.h>
#include <string.h>

#include "driver/usb_serial_jtag.h"
#include "esp_random.h"
#include "freertos/semphr.h"
#include "usb_voice.h"
#include "memory_card.h"
#include "memory_rpc.h"

#define USB_AUDIO_BLOCK 1920
#define USB_COMMAND_FOLLOWUP 1
#define USB_COMMAND_BUTTON 2
#define USB_COMMAND_XDIS 4
#define USB_COMMAND_PLAYED 8
#define USB_COMMAND_ACK 16
#define USB_COMMAND_ABORT 32
#define USB_COMMAND_PROVISIONAL 64
#define USB_COMMAND_STATUS 128
#define USB_COMMAND_CARD 129
#define USB_COMMAND_MEMORY_RESULT 130
#define USB_COMMAND_INTERRUPTED 131
#define USB_MEMORY_COMMAND 0x4000
#define USB_WAKE_UNAVAILABLE 0x8000

/* The ESP32 and the bridge use little-endian integers on the wire. */
typedef struct __attribute__((packed)) {
    char magic[4];
    uint32_t id;
    uint32_t length;
    uint8_t flags;
} usb_request_t;

typedef struct __attribute__((packed)) {
    char magic[4];
    uint32_t id;
    uint16_t status;
    uint16_t length;
} usb_reply_t;

static SemaphoreHandle_t link_lock;
static atomic_bool wake_available;
static atomic_uint last_wake_status;
static atomic_uint last_memory_status;
static atomic_bool memory_started;

bool usb_voice_memory_active(void)
{
    return atomic_load(&memory_started) &&
           xTaskGetTickCount() - atomic_load(&last_memory_status) < pdMS_TO_TICKS(500);
}

bool usb_voice_ready(void)
{
    TickType_t last = atomic_load(&last_wake_status);
    return atomic_load(&wake_available) &&
           xTaskGetTickCount() - last < pdMS_TO_TICKS(10000);
}

esp_err_t usb_voice_init(void)
{
    link_lock = xSemaphoreCreateMutex();
    if (!link_lock) {
        return ESP_ERR_NO_MEM;
    }
    usb_serial_jtag_driver_config_t config = { .tx_buffer_size = 4096, .rx_buffer_size = 4096 };
#if !CONFIG_AUDIOGADGET_XDIS_ALERT
    atomic_store(&wake_available, true);
#endif
    return usb_serial_jtag_driver_install(&config);
}

static bool write_request(uint8_t flags, const uint8_t *data, size_t length, uint32_t id)
{
    const usb_request_t request = { .magic = "AGQ1", .id = id, .length = length, .flags = flags };
    const TickType_t timeout = pdMS_TO_TICKS(500);
    if (usb_serial_jtag_write_bytes(&request, sizeof(request), timeout) != sizeof(request)) {
        return false;
    }
    while (length) {
        size_t block = length > 1024 ? 1024 : length;
        if (usb_serial_jtag_write_bytes(data, block, timeout) != (int)block) {
            return false;
        }
        length -= block;
        data += block;
    }
    return true;
}

void usb_voice_report_status(unsigned status)
{
    static unsigned last_status = 0;
    if (status != last_status && xSemaphoreTake(link_lock, 0)) {
        if (write_request(USB_COMMAND_STATUS, NULL, 0, status)) {
            last_status = status;
        }
        xSemaphoreGive(link_lock);
    }
}

static bool read_exact(void *dest, size_t length, TickType_t deadline)
{
    uint8_t *next = dest;
    while (length) {
        int32_t remaining = (int32_t)(deadline - xTaskGetTickCount());
        if (remaining <= 0) {
            return false;
        }
        int count = usb_serial_jtag_read_bytes(next, length, remaining);
        if (count <= 0) {
            return false;
        }
        next += count;
        length -= count;
    }
    return true;
}

static bool read_reply(usb_reply_t *reply, uint32_t id, TickType_t deadline)
{
    static const char magic[] = "AGR1";
    size_t matched = 0;
    uint8_t byte;
    while (read_exact(&byte, 1, deadline)) {
        if (byte == magic[matched]) {
            matched++;
        } else {
            matched = byte == magic[0] ? 1 : 0;
        }
        if (matched == sizeof(reply->magic)) {
            if (!read_exact(&reply->id, sizeof(*reply) - sizeof(reply->magic), deadline)) {
                return false;
            }
            if (reply->id == id) {
                return true;
            }
            matched = 0;
        }
    }
    return false;
}

int usb_voice_ask(const uint8_t *wav, size_t length, bool followup, bool button,
                  bool (*confirm)(void), void (*accepted)(void),
                  usb_voice_pcm_fn pcm, void *context)
{
    if (!xSemaphoreTake(link_lock, pdMS_TO_TICKS(1500))) {
        return -1;
    }
    const uint32_t id = esp_random();
    uint8_t flags = button ? USB_COMMAND_BUTTON : (followup ? USB_COMMAND_FOLLOWUP : 0);
    if (confirm) {
        flags |= USB_COMMAND_PROVISIONAL;
    }
    usb_reply_t reply;
    int status = -1;
    bool sent = write_request(flags, wav, length, id);
    if (sent && confirm) {
        sent = write_request(confirm() ? USB_COMMAND_ACK : USB_COMMAND_ABORT, NULL, 0, id);
    }
    if (sent &&
        read_reply(&reply, id, xTaskGetTickCount() + pdMS_TO_TICKS(50000)) && !reply.length) {
        status = reply.status;
    }
    if (status == 200) {
        accepted();
        uint8_t audio[USB_AUDIO_BLOCK];
        status = -1;
        for (;;) {
            TickType_t deadline = xTaskGetTickCount() + pdMS_TO_TICKS(50000);
            if (!read_reply(&reply, id, deadline) || reply.status != 200 ||
                reply.length > sizeof(audio) || reply.length % 2) {
                break;
            }
            if (!reply.length) {
                status = 200;
                break;
            }
            if (!read_exact(audio, reply.length, deadline) || !pcm(audio, reply.length, context) ||
                !write_request(USB_COMMAND_ACK, NULL, 0, id)) {
                break;
            }
        }
        if (status != 200) {
            write_request(USB_COMMAND_ABORT, NULL, 0, id);
        }
    }
    if (status == 200 || status == 202 || status == 204 || status == 429) {
        atomic_store(&wake_available, true);
        atomic_store(&last_wake_status, xTaskGetTickCount());
    } else if (status < 0) {
        atomic_store(&wake_available, false);
    }
    xSemaphoreGive(link_lock);
    return status;
}

int usb_voice_xdis_status(void)
{
    if (!xSemaphoreTake(link_lock, 0)) {
        return 0;
    }
    static bool reported;
    static bool was_ready;
    bool card_ready = memory_card_ready();
    if (!reported || card_ready != was_ready) {
        if (write_request(USB_COMMAND_CARD, NULL, 0, card_ready ? 1 : 0)) {
            reported = true;
            was_ready = card_ready;
        }
    }
    uint32_t id = esp_random();
    usb_reply_t reply;
    TickType_t deadline = xTaskGetTickCount() + pdMS_TO_TICKS(900);
    bool answered = write_request(USB_COMMAND_XDIS, NULL, 0, id) &&
                    read_reply(&reply, id, deadline);
    if (answered && (reply.status & USB_MEMORY_COMMAND)) {
        uint8_t request[1024], response[1024];
        answered = reply.length > 0 && reply.length <= sizeof(request) &&
                   read_exact(request, reply.length, deadline);
        if (answered) {
            size_t response_length = memory_rpc_execute(request, reply.length,
                                                         response, sizeof(response));
            answered = response_length > 0 &&
                       write_request(USB_COMMAND_MEMORY_RESULT, response, response_length, id);
            if (answered) {
                atomic_store(&last_memory_status, xTaskGetTickCount());
                atomic_store(&memory_started, true);
            }
        }
    } else if (answered && reply.length) {
        answered = false;
    }
    if (answered) {
        atomic_store(&wake_available, !(reply.status & USB_WAKE_UNAVAILABLE));
        atomic_store(&last_wake_status, xTaskGetTickCount());
    }
    xSemaphoreGive(link_lock);
    return answered ? reply.status & ~(USB_WAKE_UNAVAILABLE | USB_MEMORY_COMMAND) : 0;
}

void usb_voice_played(uint32_t first_audio_ms, unsigned refills)
{
    if (xSemaphoreTake(link_lock, pdMS_TO_TICKS(950))) {
        /* Completion notifications use the ID for timing and underrun counts. */
        uint32_t metrics = (first_audio_ms & 0xffffff) | ((refills & 0xff) << 24);
        write_request(USB_COMMAND_PLAYED, NULL, 0, metrics);
        xSemaphoreGive(link_lock);
    }
}

void usb_voice_interrupted(void)
{
    if (xSemaphoreTake(link_lock, pdMS_TO_TICKS(50))) {
        write_request(USB_COMMAND_INTERRUPTED, NULL, 0, 0);
        xSemaphoreGive(link_lock);
    }
}
#endif
