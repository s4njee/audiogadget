#include "realtime_direct.h"

#include <stdio.h>
#include <stdatomic.h>
#include <stdlib.h>
#include <string.h>
#include <time.h>

#include "cJSON.h"
#include "esp_crt_bundle.h"
#include "esp_event.h"
#include "esp_heap_caps.h"
#include "esp_log.h"
#include "esp_netif_sntp.h"
#include "esp_timer.h"
#include "esp_websocket_client.h"
#include "freertos/FreeRTOS.h"
#include "freertos/event_groups.h"
#include "freertos/queue.h"
#include "freertos/stream_buffer.h"
#include "freertos/semphr.h"
#include "freertos/task.h"
#include "mbedtls/base64.h"

#define REALTIME_URL "wss://api.openai.com/v1/realtime?model=gpt-realtime-2.1-mini"
#define MESSAGE_LIMIT (128 * 1024)
#if CONFIG_AUDIOGADGET_WIFI_CALL
/* Each 60 ms audio event, including JSON, fits a single 4 KiB WebSocket frame. */
#define INPUT_SAMPLES 960
#else
#define INPUT_SAMPLES 3200
#endif
#define CONNECTED_BIT BIT0
#define FAILED_BIT BIT1

static const char *TAG = "direct_realtime";

typedef struct {
    EventGroupHandle_t events;
    QueueHandle_t messages;
    char *frame;
    size_t used;
    size_t capacity;
    char *header;
} session_t;

/* The websocket client can split a JSON event over many callbacks and frames.
   Do not parse or print audio or credentials in the event callback. */
static void websocket_event(void *arg, esp_event_base_t base, int32_t id, void *data)
{
    session_t *session = arg;
    esp_websocket_event_data_t *event = data;
    if (id == WEBSOCKET_EVENT_CONNECTED) {
        xEventGroupSetBits(session->events, CONNECTED_BIT);
    } else if (id == WEBSOCKET_EVENT_DISCONNECTED || id == WEBSOCKET_EVENT_ERROR ||
               id == WEBSOCKET_EVENT_CLOSED) {
        xEventGroupSetBits(session->events, FAILED_BIT);
    } else if (id == WEBSOCKET_EVENT_DATA && (event->op_code == 1 || event->op_code == 0)) {
        if (event->op_code == 1 && event->payload_offset == 0) {
            session->used = 0;
        }
        size_t required = session->used + (size_t)event->data_len + 1;
        if (required > MESSAGE_LIMIT) {
            xEventGroupSetBits(session->events, FAILED_BIT);
            return;
        }
        if (required > session->capacity) {
            size_t capacity = required + 4096;
            if (capacity > MESSAGE_LIMIT) capacity = MESSAGE_LIMIT;
            char *next = heap_caps_realloc(session->frame, capacity, MALLOC_CAP_SPIRAM | MALLOC_CAP_8BIT);
            if (!next) {
                xEventGroupSetBits(session->events, FAILED_BIT);
                return;
            }
            session->frame = next;
            session->capacity = capacity;
        }
        memcpy(session->frame + session->used, event->data_ptr, event->data_len);
        session->used += event->data_len;
        if (event->fin && event->payload_offset + event->data_len == event->payload_len) {
            session->frame[session->used] = 0;
            char *message = session->frame;
            session->frame = NULL;
            session->used = 0;
            session->capacity = 0;
            if (xQueueSend(session->messages, &message, pdMS_TO_TICKS(5000)) != pdTRUE) {
                free(message);
                xEventGroupSetBits(session->events, FAILED_BIT);
            }
        }
    }
}

static esp_err_t send_json(esp_websocket_client_handle_t client, const char *json)
{
    int size = strlen(json);
    return esp_websocket_client_send_text(client, json, size, pdMS_TO_TICKS(10000)) == size
               ? ESP_OK : ESP_FAIL;
}

static esp_err_t wait_for_event(session_t *session, const char *expected, TickType_t timeout)
{
    TickType_t deadline = xTaskGetTickCount() + timeout;
    while ((int32_t)(deadline - xTaskGetTickCount()) > 0) {
        char *message = NULL;
        if (xQueueReceive(session->messages, &message, pdMS_TO_TICKS(100)) != pdTRUE) {
            if (xEventGroupGetBits(session->events) & FAILED_BIT) return ESP_FAIL;
            continue;
        }
        cJSON *event = cJSON_Parse(message);
        free(message);
        const cJSON *type = cJSON_GetObjectItemCaseSensitive(event, "type");
        bool match = cJSON_IsString(type) && strcmp(type->valuestring, expected) == 0;
        bool failed = cJSON_IsString(type) && strcmp(type->valuestring, "error") == 0;
        cJSON_Delete(event);
        if (failed) return ESP_FAIL;
        if (match) return ESP_OK;
    }
    return ESP_ERR_TIMEOUT;
}

static esp_err_t send_input(esp_websocket_client_handle_t client,
                            const int16_t *samples, size_t count)
{
    const size_t pcm_size = INPUT_SAMPLES * 3 / 2 * sizeof(int16_t);
    const size_t encoded_capacity = pcm_size * 4 / 3 + 8;
    int16_t *pcm = heap_caps_malloc(pcm_size, MALLOC_CAP_SPIRAM | MALLOC_CAP_8BIT);
    unsigned char *encoded = heap_caps_malloc(encoded_capacity, MALLOC_CAP_SPIRAM | MALLOC_CAP_8BIT);
    char *message = heap_caps_malloc(encoded_capacity + 80, MALLOC_CAP_SPIRAM | MALLOC_CAP_8BIT);
    if (!pcm || !encoded || !message) {
        free(pcm);
        free(encoded);
        free(message);
        return ESP_ERR_NO_MEM;
    }
    esp_err_t result = ESP_OK;
    for (size_t offset = 0; offset < count && result == ESP_OK;) {
        size_t size = count - offset;
        if (size > INPUT_SAMPLES) size = INPUT_SAMPLES;
        /* Duplicate with linear interpolation for 16 kHz -> 24 kHz. Keep
           boundaries on pairs of samples so the phase stays consistent. */
        size_t out = 0;
        for (size_t i = 0; i < size; i += 2) {
            int32_t a = samples[offset + i];
            int32_t b = i + 1 < size ? samples[offset + i + 1] : a;
            int32_t c = offset + i + 2 < count ? samples[offset + i + 2] : b;
            pcm[out++] = (int16_t)a;
            pcm[out++] = (int16_t)((a + 2 * b) / 3);
            pcm[out++] = (int16_t)((2 * b + c) / 3);
        }
        size_t encoded_size = 0;
        if (mbedtls_base64_encode(encoded, encoded_capacity, &encoded_size,
                                  (const unsigned char *)pcm, out * sizeof(int16_t)) != 0) {
            result = ESP_FAIL;
            break;
        }
        encoded[encoded_size] = 0;
        int length = snprintf(message, encoded_capacity + 80,
                              "{\"type\":\"input_audio_buffer.append\",\"audio\":\"%s\"}", encoded);
        if (length <= 0 || (size_t)length >= encoded_capacity + 80) result = ESP_FAIL;
        else result = send_json(client, message);
        offset += size;
    }
    free(message);
    free(encoded);
    free(pcm);
    return result;
}

static bool end_requested;
static atomic_bool interrupted;

void realtime_stream_interrupt(void)
{
    atomic_store(&interrupted, true);
}

bool realtime_stream_end_requested(void)
{
    return end_requested;
}

static esp_err_t receive_audio(session_t *session, realtime_audio_sink_t sink, void *context)
{
    TickType_t deadline = xTaskGetTickCount() + pdMS_TO_TICKS(40000);
    bool heard_audio = false;
    while ((int32_t)(deadline - xTaskGetTickCount()) > 0) {
        if (atomic_load(&interrupted)) return ESP_FAIL;
        char *message = NULL;
        if (xQueueReceive(session->messages, &message, pdMS_TO_TICKS(100)) != pdTRUE) {
            if (xEventGroupGetBits(session->events) & FAILED_BIT) return ESP_FAIL;
            continue;
        }
        cJSON *event = cJSON_Parse(message);
        free(message);
        const cJSON *type = cJSON_GetObjectItemCaseSensitive(event, "type");
        esp_err_t result = ESP_OK;
        bool done = false;
        if (cJSON_IsString(type) && strcmp(type->valuestring, "response.output_audio.delta") == 0) {
            const cJSON *delta = cJSON_GetObjectItemCaseSensitive(event, "delta");
            if (!cJSON_IsString(delta)) {
                result = ESP_FAIL;
            } else {
                size_t length = strlen(delta->valuestring);
                size_t capacity = (length / 4) * 3 + 3;
                uint8_t *pcm = heap_caps_malloc(capacity, MALLOC_CAP_SPIRAM | MALLOC_CAP_8BIT);
                size_t actual = 0;
                if (!pcm) result = ESP_ERR_NO_MEM;
                else if (mbedtls_base64_decode(pcm, capacity, &actual,
                         (const unsigned char *)delta->valuestring, length) != 0 || actual % 2) {
                    result = ESP_FAIL;
                } else if (actual) {
                    heard_audio = true;
                    result = sink(pcm, actual, context);
                }
                free(pcm);
            }
        } else if (cJSON_IsString(type) && strcmp(type->valuestring, "response.done") == 0) {
            const cJSON *response = cJSON_GetObjectItemCaseSensitive(event, "response");
            const cJSON *status = cJSON_GetObjectItemCaseSensitive(response, "status");
            const cJSON *item;
            cJSON_ArrayForEach(item, cJSON_GetObjectItemCaseSensitive(response, "output")) {
                const char *kind = cJSON_GetStringValue(cJSON_GetObjectItemCaseSensitive(item, "type"));
                const char *name = cJSON_GetStringValue(cJSON_GetObjectItemCaseSensitive(item, "name"));
                if (kind && !strcmp(kind, "function_call") && name && !strcmp(name, "end_call")) {
                    end_requested = true;
                }
            }
            done = true;
            if (!cJSON_IsString(status) || strcmp(status->valuestring, "completed") != 0 || (!heard_audio && !end_requested)) {
                result = ESP_FAIL;
            }
        } else if (cJSON_IsString(type) && strcmp(type->valuestring, "error") == 0) {
            result = ESP_FAIL;
        }
        cJSON_Delete(event);
        if (result != ESP_OK) return result;
        if (done) return ESP_OK;
    }
    return ESP_ERR_TIMEOUT;
}

/* A single network task owns the websocket and consumes the microphone FIFO.
   The FIFO can hold a full 30 second recording, so network stalls never make
   the capture task stop reading I2S. A failed send aborts the whole turn. */
#define STREAM_READY BIT0
#define STREAM_TURN BIT1
#define STREAM_END BIT2
#define STREAM_CANCEL BIT3
#define STREAM_DONE BIT4
#define STREAM_CLOSE BIT5
#define STREAM_FIFO_BYTES (30 * 16000 * 2 + 4096)

static struct {
    EventGroupHandle_t events;
    SemaphoreHandle_t lock;
    StreamBufferHandle_t fifo;
    StaticStreamBuffer_t fifo_control;
    uint8_t *fifo_memory;
    char key[256];
    realtime_audio_sink_t sink;
    void *sink_context;
    esp_err_t result;
    int64_t released_at;
} s_stream;

static esp_err_t stream_connect(session_t *session, esp_websocket_client_handle_t *out)
{
    *out = NULL;
    if (time(NULL) < 1700000000) {
        esp_sntp_config_t clock = ESP_NETIF_SNTP_DEFAULT_CONFIG("pool.ntp.org");
        esp_err_t err = esp_netif_sntp_init(&clock);
        if (err != ESP_OK && err != ESP_ERR_INVALID_STATE) return err;
        if (esp_netif_sntp_sync_wait(pdMS_TO_TICKS(10000)) != ESP_OK) return ESP_ERR_TIMEOUT;
    }
    size_t header_size = strlen(s_stream.key) + sizeof("Authorization: Bearer \r\n");
    char *header = malloc(header_size);
    if (!header) return ESP_ERR_NO_MEM;
    snprintf(header, header_size, "Authorization: Bearer %s\r\n", s_stream.key);
    esp_websocket_client_config_t config = {
        .uri = REALTIME_URL, .headers = header, .crt_bundle_attach = esp_crt_bundle_attach,
        .disable_auto_reconnect = true, .network_timeout_ms = 20000,
        .task_stack = 8192, .buffer_size = 4096,
    };
    esp_websocket_client_handle_t client = esp_websocket_client_init(&config);
    /* Keep the source header alive through shutdown, as in the original path. */
    session->header = header;
    if (!client) return ESP_ERR_NO_MEM;
    *out = client;
    esp_err_t result = esp_websocket_register_events(client, WEBSOCKET_EVENT_ANY, websocket_event, session);
    if (result == ESP_OK) result = esp_websocket_client_start(client);
    if (result == ESP_OK) {
        EventBits_t bits = xEventGroupWaitBits(session->events, CONNECTED_BIT | FAILED_BIT,
                                              pdFALSE, pdFALSE, pdMS_TO_TICKS(12000));
        if (!(bits & CONNECTED_BIT) || (bits & FAILED_BIT)) result = ESP_FAIL;
    }
    if (result == ESP_OK) result = wait_for_event(session, "session.created", pdMS_TO_TICKS(10000));
    if (result == ESP_OK) result = send_json(client,
        "{\"type\":\"session.update\",\"session\":{\"type\":\"realtime\","
        "\"output_modalities\":[\"audio\"],"
#if CONFIG_AUDIOGADGET_WIFI_CALL
        "\"instructions\":\"You are Sarah. Answer briefly and clearly. On a request to end the call, including Sarah end call, call end_call immediately without speaking.\","
        "\"tools\":[{\"type\":\"function\",\"name\":\"end_call\",\"description\":\"Hang up on an explicit request to end this call.\","
        "\"parameters\":{\"type\":\"object\",\"properties\":{}}}],"
#else
        "\"instructions\":\"You are Sarah. Answer briefly and clearly.\","
#endif
        "\"audio\":{\"input\":{\"format\":{\"type\":\"audio/pcm\",\"rate\":24000},\"turn_detection\":null},"
        "\"output\":{\"format\":{\"type\":\"audio/pcm\",\"rate\":24000},\"voice\":\"marin\"}}}}");
    if (result == ESP_OK) result = wait_for_event(session, "session.updated", pdMS_TO_TICKS(10000));
    return result;
}

static esp_err_t stream_run_turn(session_t *session, esp_websocket_client_handle_t client)
{
    int16_t pcm[INPUT_SAMPLES];
    size_t sent = 0;
    while (true) {
        EventBits_t flags = xEventGroupGetBits(s_stream.events);
        if (atomic_load(&interrupted)) return ESP_FAIL;
        if (flags & STREAM_CANCEL) return send_json(client, "{\"type\":\"input_audio_buffer.clear\"}");
        if (xEventGroupGetBits(session->events) & FAILED_BIT) return ESP_FAIL;
        size_t avail = xStreamBufferBytesAvailable(s_stream.fifo);
        if (avail >= sizeof(pcm) || ((flags & STREAM_END) && avail)) {
            size_t bytes = xStreamBufferReceive(s_stream.fifo, pcm, sizeof(pcm), 0);
            if (bytes % sizeof(int16_t)) return ESP_FAIL;
            esp_err_t result = send_input(client, pcm, bytes / sizeof(int16_t));
            if (result != ESP_OK) return result;
            sent += bytes;
            continue;
        }
        if ((flags & STREAM_END) && !avail) break;
        vTaskDelay(pdMS_TO_TICKS(10));
    }
    if (!sent) return ESP_ERR_INVALID_SIZE;
    ESP_LOGI(TAG, "stream: sent %u bytes, release to upload complete %.2f s", (unsigned)sent,
             (esp_timer_get_time() - s_stream.released_at) / 1000000.0);
    esp_err_t result = send_json(client, "{\"type\":\"input_audio_buffer.commit\"}");
    if (result == ESP_OK) result = send_json(client, "{\"type\":\"response.create\"}");
    if (result == ESP_OK) result = receive_audio(session, s_stream.sink, s_stream.sink_context);
    ESP_LOGI(TAG, "stream: release to response complete %.2f s (%s)",
             (esp_timer_get_time() - s_stream.released_at) / 1000000.0, esp_err_to_name(result));
    return result;
}

static void stream_task(void *arg)
{
    (void)arg;
    for (;;) {
        session_t session = {0};
        session.events = xEventGroupCreate();
        session.messages = xQueueCreate(8, sizeof(char *));
        esp_websocket_client_handle_t client = NULL;
        esp_err_t result = session.events && session.messages ? stream_connect(&session, &client) : ESP_ERR_NO_MEM;
        if (result == ESP_OK) {
            ESP_LOGI(TAG, "stream: persistent session ready");
            xSemaphoreTake(s_stream.lock, portMAX_DELAY);
            xEventGroupSetBits(s_stream.events, STREAM_READY);
            xSemaphoreGive(s_stream.lock);
            while (!(xEventGroupGetBits(session.events) & FAILED_BIT)) {
                EventBits_t flags = xEventGroupWaitBits(s_stream.events, STREAM_TURN | STREAM_CLOSE,
                                                       pdTRUE, pdFALSE, pdMS_TO_TICKS(100));
                if (flags & STREAM_CLOSE) break;
                if (flags & STREAM_TURN) {
                    result = stream_run_turn(&session, client);
                    s_stream.result = result;
                    if (result != ESP_OK) xEventGroupClearBits(s_stream.events, STREAM_READY);
                    xEventGroupSetBits(s_stream.events, STREAM_DONE);
                    if (result != ESP_OK) break;
                } else {
                    /* Drain benign housekeeping events so an idle session cannot fill the queue. */
                    char *message = NULL;
                    while (xQueueReceive(session.messages, &message, 0) == pdTRUE) free(message);
                }
            }
        }
        xSemaphoreTake(s_stream.lock, portMAX_DELAY);
        EventBits_t outstanding = xEventGroupClearBits(s_stream.events, STREAM_READY | STREAM_TURN | STREAM_CLOSE);
        if (outstanding & STREAM_TURN) {
            s_stream.result = ESP_FAIL;
            xEventGroupSetBits(s_stream.events, STREAM_DONE);
        }
        xSemaphoreGive(s_stream.lock);
        if (client) {
            esp_websocket_client_stop(client);
            esp_websocket_client_destroy(client);
        }
        char *pending = NULL;
        if (session.messages) {
            while (xQueueReceive(session.messages, &pending, 0) == pdTRUE) free(pending);
            vQueueDelete(session.messages);
        }
        free(session.frame);
        free(session.header);
        if (session.events) vEventGroupDelete(session.events);
        if (result != ESP_OK) {
            ESP_LOGW(TAG, "stream: reconnecting (%s)", esp_err_to_name(result));
            vTaskDelay(pdMS_TO_TICKS(2000));
        } else {
            vTaskDelay(pdMS_TO_TICKS(250));
        }
    }
}

esp_err_t realtime_stream_start(const char *api_key)
{
    if (!api_key || !api_key[0] || strlen(api_key) >= sizeof(s_stream.key) ||
        strchr(api_key, '\r') || strchr(api_key, '\n')) return ESP_ERR_INVALID_ARG;
    s_stream.events = xEventGroupCreate();
    s_stream.lock = xSemaphoreCreateMutex();
    s_stream.fifo_memory = heap_caps_malloc(STREAM_FIFO_BYTES + 1, MALLOC_CAP_SPIRAM | MALLOC_CAP_8BIT);
    if (!s_stream.events || !s_stream.lock || !s_stream.fifo_memory) return ESP_ERR_NO_MEM;
    s_stream.fifo = xStreamBufferCreateStatic(STREAM_FIFO_BYTES + 1, 1, s_stream.fifo_memory, &s_stream.fifo_control);
    if (!s_stream.fifo) return ESP_ERR_NO_MEM;
    strcpy(s_stream.key, api_key);
    return xTaskCreate(stream_task, "rt_stream", 12288, NULL, 4, NULL) == pdPASS ? ESP_OK : ESP_ERR_NO_MEM;
}

esp_err_t realtime_stream_begin(realtime_audio_sink_t sink, void *context)
{
    if (!s_stream.events || !sink) return ESP_ERR_INVALID_STATE;
    xSemaphoreTake(s_stream.lock, portMAX_DELAY);
    if (!(xEventGroupGetBits(s_stream.events) & STREAM_READY) ||
        xStreamBufferReset(s_stream.fifo) != pdPASS) {
        xSemaphoreGive(s_stream.lock);
        return ESP_ERR_INVALID_STATE;
    }
    atomic_store(&interrupted, false);
    end_requested = false;
    s_stream.sink = sink;
    s_stream.sink_context = context;
    s_stream.result = ESP_FAIL;
    xEventGroupClearBits(s_stream.events, STREAM_END | STREAM_CANCEL | STREAM_DONE);
    xEventGroupSetBits(s_stream.events, STREAM_TURN);
    xSemaphoreGive(s_stream.lock);
    return ESP_OK;
}

esp_err_t realtime_stream_write(const int16_t *samples, size_t count)
{
    if (!(xEventGroupGetBits(s_stream.events) & STREAM_READY)) return ESP_FAIL;
    size_t bytes = count * sizeof(*samples);
    return xStreamBufferSend(s_stream.fifo, samples, bytes, 0) == bytes ? ESP_OK : ESP_ERR_NO_MEM;
}

esp_err_t realtime_stream_finish(bool cancel)
{
    s_stream.released_at = esp_timer_get_time();
    xEventGroupSetBits(s_stream.events, cancel ? STREAM_CANCEL : STREAM_END);
    xEventGroupWaitBits(s_stream.events, STREAM_DONE, pdFALSE, pdFALSE, portMAX_DELAY);
    return s_stream.result;
}

bool realtime_stream_ready(void)
{
    return s_stream.events && (xEventGroupGetBits(s_stream.events) & STREAM_READY);
}

/* Called by the single producer between turns. A new call must not inherit
   the previous session's audio history. */
void realtime_stream_disconnect(void)
{
    if (!s_stream.lock) return;
    xSemaphoreTake(s_stream.lock, portMAX_DELAY);
    if (realtime_stream_ready()) {
        xEventGroupClearBits(s_stream.events, STREAM_READY);
        xEventGroupSetBits(s_stream.events, STREAM_CLOSE);
    }
    xSemaphoreGive(s_stream.lock);
}
