/*
 * audiogadget firmware — E2: Wi-Fi PCM stream client.
 *
 * Joins the LAN, opens one long-lived HTTP connection to the host's /stream
 * endpoint and copies raw s16le mono PCM straight into the ES8311 through I2S.
 * On any failure it closes, backs off and reconnects, so a host restart or a
 * Wi-Fi blip never requires touching the board.
 *
 * Board: Waveshare ESP32-S3-AUDIO-Board (ESP32-S3R8, 16 MB flash, 8 MB PSRAM)
 *
 * Pin map (Waveshare wiki + xiaozhi-esp32 boards/waveshare/esp32-s3-audio-board):
 *
 *   I2C SCL            10        I2S MCLK    12
 *   I2C SDA            11        I2S BCLK    13
 *   I2S DOUT (-> codec) 16       I2S LRCK/WS 14
 *   I2S DIN  (<- ES7210) 15
 *
 * The speaker amp has no direct GPIO (AUDIO_CODEC_PA_PIN = NC): it is enabled by
 * pin EXIO8 of the TCA9555 I/O expander on the same I2C bus (xiaozhi-esp32
 * boards/waveshare/esp32-s3-audio-board: "enable speaker amplifier"). The
 * expander powers up with every pin as an input, i.e. amp OFF, so this firmware
 * must switch it on; it only "worked" before because the factory firmware had
 * set it and the expander kept that state until the board lost power.
 *
 * Compile-time config lives under `idf.py menuconfig` -> "audiogadget".
 */

#include <math.h>
#include <stdatomic.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>

#include "driver/gpio.h"
#include "driver/i2c_master.h"
#include "driver/i2s_std.h"
#include "esp_check.h"
#include "esp_codec_dev.h"
#include "esp_codec_dev_defaults.h"
#include "esp_event.h"
#include "esp_heap_caps.h"
#include "esp_http_client.h"
#include "esp_log.h"
#include "esp_netif.h"
#include "esp_system.h"
#include "esp_timer.h"
#include "esp_wifi.h"
#include "http_parser.h"
#include "mdns.h"
#include "freertos/FreeRTOS.h"
#include "freertos/event_groups.h"
#include "freertos/queue.h"
#include "freertos/semphr.h"
#include "freertos/stream_buffer.h"
#include "freertos/task.h"
#include "led_strip.h"
#include "nvs_flash.h"
#include "nvs.h"

#include "es7210_adc.h"
#include "es8311_codec.h"
#include "usb_voice.h"
#include "memory_card.h"
#include "spectrum.h"
#include "wake_audio.h"
#include "realtime_direct.h"
#if CONFIG_AUDIOGADGET_WIFI_CALL
#include "call_commands.h"
static atomic_bool s_call_button;
static void call_task(void *arg);
static esp_err_t show_sarah(led_strip_handle_t ring, spectrum_rgb_t color, bool listening);
#endif

#define I2C_SCL_IO 10
#define I2C_SDA_IO 11
#define I2S_MCLK_IO 12
#define I2S_BCLK_IO 13
#define I2S_LRCK_IO 14
#define I2S_DOUT_IO 16
#define I2S_DIN_IO 15   /* ES7210 ADC data out -> mic capture */
#define TCA9555_ADDR 0x20      /* I/O expander, A2..A0 = 000 */
#define TCA9555_OUT_PORT1 0x03 /* output latch, EXIO8..15 */
#define TCA9555_CFG_PORT1 0x07 /* direction, 1 = input (power-on default) */
#define AMP_EN_BIT 0x01        /* EXIO8 = port 1 bit 0 */
#define BTN_GPIO 0      /* BOOT button, push-to-talk */
#define LED_RING_GPIO 38
#define LED_RING_PIXELS 7
#define LED_RING_BLUE 24  /* 0–255 */
#define LED_RING_RED 24
#define LED_STATUS_DIM 5
#define XDIS_ALERT_PORT 8655
#define XDIS_ALERT_POLL_MS 2000
#define XDIS_ALERT_EXPIRE_MS 10000
#define REC_RATE SPECTRUM_SAMPLE_RATE  /* also Whisper's input rate */
#define REC_SECONDS 3   /* fallback without PSRAM, serial 'r', and the self-test */
#define REC_BYTES ((size_t)REC_RATE * 2 * REC_SECONDS)
#define REC_MAX_SECONDS 30 /* hold-to-talk ceiling, buffered in PSRAM (960 KB) */
#define REC_MAX_BYTES ((size_t)REC_RATE * 2 * REC_MAX_SECONDS)
#define REC_TAP_BYTES ((size_t)REC_RATE * 2 * 4 / 10) /* < 0.4 s = a tap: just stop talking */

#define SAMPLE_RATE CONFIG_AUDIOGADGET_SAMPLE_RATE
#define TONE_HZ 1000.0f
#define TONE_AMPLITUDE (32767 * 0.25) /* -12 dBFS */
#define CHUNK_FRAMES 2400 /* 100 ms */
#define FADE_FRAMES 240   /* 10 ms */

#define WIFI_CONNECTED_BIT BIT0
#define STREAM_BUF 4096
#define RECONNECT_MIN_MS 1000
#define RECONNECT_MAX_MS 15000
#define DISCOVER_TIMEOUT_MS 3000
#define SERIAL_STOP_AUDIO BIT0
#define SERIAL_START_WAKE BIT1
#define WAKE_FOLLOWUP_MS 10000
#define WAKE_PCM_BUFFER (128 * 1024)
#define WAKE_PCM_READ_BYTES (SAMPLE_RATE * sizeof(int16_t) / 25) /* 40 ms */
#define WAKE_PCM_PREFILL (SAMPLE_RATE * sizeof(int16_t)) /* 1 second */
#if CONFIG_AUDIOGADGET_USB_VOICE
#define WAKE_PCM_START (SAMPLE_RATE * sizeof(int16_t) * 160 / 1000)
#else
#define WAKE_PCM_START WAKE_PCM_PREFILL
#endif

static const char *TAG = "audio";

static i2s_chan_handle_t s_tx;
static i2s_chan_handle_t s_rx;
static esp_codec_dev_handle_t s_codec;   /* DAC / playback */
static esp_codec_dev_handle_t s_mic;     /* ADC / capture  */
/* Mic capture holds this lock until the shared I2S clocks are back in TX mode. */
static SemaphoreHandle_t s_audio_lock;
static TaskHandle_t s_serial_task;
static bool s_playback_ready;
static EventGroupHandle_t s_wifi_events;

#if CONFIG_AUDIOGADGET_TONE
/* Fade the first and last 10 ms of a phrase so the speaker doesn't thump. */
static void make_sine(int16_t *buf, int frames, double *phase, bool first, bool last)
{
    const double step = 2.0 * M_PI * TONE_HZ / SAMPLE_RATE;
    for (int i = 0; i < frames; i++) {
        double env = 1.0;
        if (first && i < FADE_FRAMES) {
            env = (double)i / FADE_FRAMES;
        } else if (last && i >= frames - FADE_FRAMES) {
            env = (double)(frames - i) / FADE_FRAMES;
        }
        buf[i] = (int16_t)(sin(*phase) * TONE_AMPLITUDE * env);
        *phase += step;
        if (*phase > 2.0 * M_PI) {
            *phase -= 2.0 * M_PI;
        }
    }
}
#endif

/* ------------------------------------------------------------------ audio */

static i2c_master_bus_handle_t s_bus;

static esp_err_t i2c_bus_init(void)
{
    i2c_master_bus_config_t bus_cfg = {
        .i2c_port = I2C_NUM_0,
        .sda_io_num = I2C_SDA_IO,
        .scl_io_num = I2C_SCL_IO,
        .clk_source = I2C_CLK_SRC_DEFAULT,
        .glitch_ignore_cnt = 7,
        .flags.enable_internal_pullup = true,
    };
    return i2c_new_master_bus(&bus_cfg, &s_bus);
}

/* One controller, two directions: playback at 24 kHz, capture at 16 kHz.
   They share MCLK/BCLK/LRCK, so only one direction may be enabled at a time. */
static esp_err_t i2s_bus_init(void)
{
    i2s_chan_config_t chan_cfg = I2S_CHANNEL_DEFAULT_CONFIG(I2S_NUM_0, I2S_ROLE_MASTER);
    chan_cfg.auto_clear = true;
    chan_cfg.dma_desc_num = 8;
    chan_cfg.dma_frame_num = 480;
    ESP_RETURN_ON_ERROR(i2s_new_channel(&chan_cfg, &s_tx, &s_rx), TAG, "i2s channel");

    i2s_std_config_t tx_cfg = {
        .clk_cfg = I2S_STD_CLK_DEFAULT_CONFIG(SAMPLE_RATE),
        .slot_cfg = I2S_STD_PHILIPS_SLOT_DEFAULT_CONFIG(I2S_DATA_BIT_WIDTH_16BIT,
                                                       I2S_SLOT_MODE_STEREO),
        .gpio_cfg = {
            .mclk = I2S_MCLK_IO, .bclk = I2S_BCLK_IO, .ws = I2S_LRCK_IO,
            .dout = I2S_DOUT_IO, .din = -1,
            .invert_flags = {false, false, false},
        },
    };
    ESP_RETURN_ON_ERROR(i2s_channel_init_std_mode(s_tx, &tx_cfg), TAG, "i2s tx init");

    i2s_std_config_t rx_cfg = {
        .clk_cfg = I2S_STD_CLK_DEFAULT_CONFIG(REC_RATE),
        .slot_cfg = I2S_STD_PHILIPS_SLOT_DEFAULT_CONFIG(I2S_DATA_BIT_WIDTH_16BIT,
                                                       I2S_SLOT_MODE_MONO),
        .gpio_cfg = {
            .mclk = I2S_MCLK_IO, .bclk = I2S_BCLK_IO, .ws = I2S_LRCK_IO,
            .dout = -1, .din = I2S_DIN_IO,
            .invert_flags = {false, false, false},
        },
    };
    return i2s_channel_init_std_mode(s_rx, &rx_cfg);
}

/* Drive EXIO8 high and make it an output. Read-modify-write so the other
   expander pins (LCD/touch reset, camera) keep whatever state they have. */
static esp_err_t amp_enable(void)
{
    i2c_device_config_t dev_cfg = {
        .dev_addr_length = I2C_ADDR_BIT_LEN_7,
        .device_address = TCA9555_ADDR,
        .scl_speed_hz = 100000,
    };
    i2c_master_dev_handle_t dev;
    ESP_RETURN_ON_ERROR(i2c_master_bus_add_device(s_bus, &dev_cfg, &dev), TAG, "tca9555 add");

    uint8_t reg, out = 0, cfg = 0xff;
    esp_err_t err;
    reg = TCA9555_OUT_PORT1;
    err = i2c_master_transmit_receive(dev, &reg, 1, &out, 1, 100);
    if (err == ESP_OK) {
        uint8_t w[2] = { TCA9555_OUT_PORT1, (uint8_t)(out | AMP_EN_BIT) };
        err = i2c_master_transmit(dev, w, 2, 100);  /* latch high first: no glitch */
    }
    if (err == ESP_OK) {
        reg = TCA9555_CFG_PORT1;
        err = i2c_master_transmit_receive(dev, &reg, 1, &cfg, 1, 100);
    }
    if (err == ESP_OK) {
        uint8_t w[2] = { TCA9555_CFG_PORT1, (uint8_t)(cfg & ~AMP_EN_BIT) };
        err = i2c_master_transmit(dev, w, 2, 100);
    }
    i2c_master_bus_rm_device(dev);
    if (err == ESP_OK) {
        ESP_LOGI(TAG, "speaker amp enabled (TCA9555 EXIO8; was %s, %s)",
                 (cfg & AMP_EN_BIT) ? "input" : "output", (out & AMP_EN_BIT) ? "high" : "low");
    }
    return err;
}

static esp_err_t audio_out_init(void)
{
    ESP_RETURN_ON_ERROR(i2c_bus_init(), TAG, "i2c bus");
    esp_err_t amp = amp_enable();
    if (amp != ESP_OK) {
        /* Keep going: a board without the expander still gets line-level audio. */
        ESP_LOGW(TAG, "speaker amp enable failed: %s (no sound likely)", esp_err_to_name(amp));
    }
    ESP_RETURN_ON_ERROR(i2s_bus_init(), TAG, "i2s bus");
    ESP_RETURN_ON_ERROR(i2s_channel_enable(s_tx), TAG, "i2s enable");

    audio_codec_i2s_cfg_t i2s_codec_cfg = {
        .port = I2S_NUM_0, .rx_handle = NULL, .tx_handle = s_tx, .clk_src = 0,
    };
    const audio_codec_data_if_t *data_if = audio_codec_new_i2s_data(&i2s_codec_cfg);
    ESP_RETURN_ON_FALSE(data_if, ESP_FAIL, TAG, "i2s data_if");

    audio_codec_i2c_cfg_t i2c_codec_cfg = {
        .port = I2C_NUM_0, .addr = ES8311_CODEC_DEFAULT_ADDR,
        .bus_handle = s_bus, .clock_speed_hz = 100000,
    };
    const audio_codec_ctrl_if_t *ctrl_if = audio_codec_new_i2c_ctrl(&i2c_codec_cfg);
    ESP_RETURN_ON_FALSE(ctrl_if, ESP_FAIL, TAG, "i2c ctrl_if");

    es8311_codec_cfg_t es_cfg = {
        .ctrl_if = ctrl_if, .gpio_if = NULL,
        .codec_mode = ESP_CODEC_DEV_WORK_MODE_DAC,
        .pa_pin = -1, .pa_reverted = false, .master_mode = false,
        .use_mclk = true, .digital_mic = false,
        .invert_mclk = false, .invert_sclk = false,
        .hw_gain = { .pa_voltage = 5.0f, .codec_dac_voltage = 3.3f, .pa_gain = 0.0f },
        .mclk_div = 256,
    };
    const audio_codec_if_t *codec_if = es8311_codec_new(&es_cfg);
    ESP_RETURN_ON_FALSE(codec_if, ESP_FAIL, TAG, "es8311 new");

    esp_codec_dev_cfg_t dev_cfg = {
        .dev_type = ESP_CODEC_DEV_TYPE_OUT, .codec_if = codec_if, .data_if = data_if,
    };
    s_codec = esp_codec_dev_new(&dev_cfg);
    ESP_RETURN_ON_FALSE(s_codec, ESP_FAIL, TAG, "codec_dev_new");

    esp_codec_dev_sample_info_t fs = {
        .bits_per_sample = 16, .channel = 1, .channel_mask = 0,
        .sample_rate = SAMPLE_RATE, .mclk_multiple = 256,
    };
    ESP_RETURN_ON_FALSE(esp_codec_dev_open(s_codec, &fs) == ESP_CODEC_DEV_OK,
                        ESP_FAIL, TAG, "codec open");
    ESP_RETURN_ON_FALSE(
        esp_codec_dev_set_out_vol(s_codec, CONFIG_AUDIOGADGET_VOLUME) == ESP_CODEC_DEV_OK,
        ESP_FAIL, TAG, "set volume");
    ESP_LOGI(TAG, "codec open: %d Hz mono s16le, volume %d",
             SAMPLE_RATE, CONFIG_AUDIOGADGET_VOLUME);
    return ESP_OK;
}

/* Capture path: ES7210 ADC only. Kept separate from playback so a TDM mistake
   cannot hide behind a working speaker. */
static esp_err_t mic_init(void)
{
    if (s_bus == NULL) {
        ESP_RETURN_ON_ERROR(i2c_bus_init(), TAG, "i2c bus");
    }
    if (s_rx == NULL) {
        ESP_RETURN_ON_ERROR(i2s_bus_init(), TAG, "i2s bus");
    }

    audio_codec_i2s_cfg_t in_cfg = {
        .port = I2S_NUM_0, .rx_handle = s_rx, .tx_handle = NULL, .clk_src = 0,
    };
    const audio_codec_data_if_t *in_data = audio_codec_new_i2s_data(&in_cfg);
    ESP_RETURN_ON_FALSE(in_data, ESP_FAIL, TAG, "mic i2s data_if");

    audio_codec_i2c_cfg_t in_ctrl_cfg = {
        .port = I2C_NUM_0, .addr = ES7210_CODEC_DEFAULT_ADDR,
        .bus_handle = s_bus, .clock_speed_hz = 100000,
    };
    const audio_codec_ctrl_if_t *in_ctrl = audio_codec_new_i2c_ctrl(&in_ctrl_cfg);
    ESP_RETURN_ON_FALSE(in_ctrl, ESP_FAIL, TAG, "mic i2c ctrl_if");

    es7210_codec_cfg_t mic_cfg = {
        .ctrl_if = in_ctrl,
        .master_mode = false,
        .mic_selected = (uint8_t)CONFIG_AUDIOGADGET_MIC_MASK,
        .mclk_src = ES7210_MCLK_FROM_PAD,
        .mclk_div = 256,
    };
    const audio_codec_if_t *mic_if = es7210_codec_new(&mic_cfg);
    ESP_RETURN_ON_FALSE(mic_if, ESP_FAIL, TAG, "es7210 new");

    esp_codec_dev_cfg_t dev_cfg = {
        .dev_type = ESP_CODEC_DEV_TYPE_IN, .codec_if = mic_if, .data_if = in_data,
    };
    s_mic = esp_codec_dev_new(&dev_cfg);
    ESP_RETURN_ON_FALSE(s_mic, ESP_FAIL, TAG, "mic dev_new");
    return ESP_OK;
}

static esp_err_t mic_open(void)
{
    ESP_RETURN_ON_FALSE(s_mic, ESP_ERR_INVALID_STATE, TAG, "microphone unavailable");
    esp_codec_dev_sample_info_t fs = {
        .bits_per_sample = 16, .channel = 1, .channel_mask = 0,
        .sample_rate = REC_RATE, .mclk_multiple = 256,
    };
    if (esp_codec_dev_open(s_mic, &fs) != ESP_CODEC_DEV_OK) {
        ESP_LOGE(TAG, "mic open failed");
        return ESP_FAIL;
    }
    /* Opening configures the RX channel but does not start it. Without this the
       reads return 0 bytes forever (in_enable: 0 in the driver log). */
    esp_err_t en = i2s_channel_enable(s_rx);
    if (en != ESP_OK && en != ESP_ERR_INVALID_STATE) {
        ESP_LOGW(TAG, "rx enable: %s", esp_err_to_name(en));
        esp_codec_dev_close(s_mic);
        return en;
    }
    esp_err_t gerr = esp_codec_dev_set_in_gain(s_mic, (float)CONFIG_AUDIOGADGET_MIC_GAIN_DB);
    ESP_LOGI(TAG, "mic gain %d dB (set: %s), mask 0x%02x",
             CONFIG_AUDIOGADGET_MIC_GAIN_DB, esp_err_to_name(gerr),
             CONFIG_AUDIOGADGET_MIC_MASK);
    return ESP_OK;
}

static void mic_close(void)
{
    i2s_channel_disable(s_rx);
    esp_codec_dev_close(s_mic);
}

/* Stop condition polled between 50 ms reads; NULL records until the buffer is full. */
typedef bool (*keep_recording_fn)(void);

static size_t record_pcm(int16_t *buf, size_t max_bytes, keep_recording_fn keep)
{
    size_t got = 0;
    int stalls = 0;
    while (got < max_bytes) {
        if (keep && !keep()) {
            break;
        }
        size_t want = max_bytes - got;
        if (want > 1600) {
            want = 1600; /* 50 ms at 16 kHz */
        }
        int rc = esp_codec_dev_read(s_mic, (uint8_t *)buf + got, (int)want);
        if (rc == ESP_CODEC_DEV_OK) {
            got += want;
            stalls = 0;
        } else if (rc == ESP_CODEC_DEV_DRV_ERR && ++stalls < 5) {
            continue; /* transient I2S timeout, keep filling */
        } else {
            ESP_LOGW(TAG, "mic read failed: %d (after %u bytes)", rc, (unsigned)got);
            break;
        }
    }
    return got;
}

static size_t record_once(int16_t *buf, size_t max_bytes, keep_recording_fn keep)
{
    if (mic_open() != ESP_OK) {
        return 0;
    }
    size_t got = record_pcm(buf, max_bytes, keep);
    mic_close();
    return got;
}

static size_t wav_wrap(const int16_t *pcm, size_t pcm_bytes, uint8_t *out)
{
    const uint32_t rate = REC_RATE;
    uint32_t data = (uint32_t)pcm_bytes;
    memcpy(out, "RIFF", 4);
    uint32_t chunk = 36 + data;
    memcpy(out + 4, &chunk, 4);
    memcpy(out + 8, "WAVEfmt ", 8);
    uint32_t sub1 = 16;       memcpy(out + 16, &sub1, 4);
    uint16_t fmt = 1;         memcpy(out + 20, &fmt, 2);
    uint16_t ch = 1;          memcpy(out + 22, &ch, 2);
    memcpy(out + 24, &rate, 4);
    uint32_t byte_rate = rate * 2; memcpy(out + 28, &byte_rate, 4);
    uint16_t align = 2;       memcpy(out + 32, &align, 2);
    uint16_t bits = 16;       memcpy(out + 34, &bits, 2);
    memcpy(out + 36, "data", 4);
    memcpy(out + 40, &data, 4);
    if (out + 44 != (const uint8_t *)pcm) {
        memcpy(out + 44, pcm, pcm_bytes);
    }
    return 44 + pcm_bytes;
}

/* ------------------------------------------------------- host discovery */
/* The host announces itself over Bonjour as _audiogadget._tcp (host/main.py).
   Looking it up by service name means a new DHCP address for the Mac no longer
   needs a reflash. The flashed URLs stay as the fallback when nothing answers.
   mDNS is link-local: the Mac and the board must share a Wi-Fi network. */
static portMUX_TYPE s_base_lock = portMUX_INITIALIZER_UNLOCKED;
static char s_base[48];        /* "http://a.b.c.d:port", "" = not discovered */

static void host_url(char *out, size_t n, const char *path, const char *fallback)
{
    char base[sizeof(s_base)];
    taskENTER_CRITICAL(&s_base_lock);
    memcpy(base, s_base, sizeof(base));
    taskEXIT_CRITICAL(&s_base_lock);
    if (base[0]) {
        snprintf(out, n, "%s%s", base, path);
    } else {
        snprintf(out, n, "%s", fallback);
    }
}

#if CONFIG_AUDIOGADGET_DISCOVER
static bool discover_host(void)
{
    static bool started;
    if (!started) {
        esp_err_t err = mdns_init();
        if (err != ESP_OK) {
            ESP_LOGW(TAG, "mdns init failed: %s", esp_err_to_name(err));
            return false;
        }
        mdns_hostname_set("audiogadget");
        started = true;
    }
    mdns_result_t *results = NULL;
    esp_err_t err = mdns_query_ptr("_audiogadget", "_tcp", DISCOVER_TIMEOUT_MS, 4, &results);
    if (err != ESP_OK || !results) {
        ESP_LOGW(TAG, "discover: no _audiogadget._tcp host answered; using %s",
                 CONFIG_AUDIOGADGET_STREAM_URL);
        mdns_query_results_free(results);
        return false;
    }
    char found[sizeof(s_base)] = "";
    for (mdns_result_t *r = results; r && !found[0]; r = r->next) {
        for (mdns_ip_addr_t *a = r->addr; a; a = a->next) {
            if (a->addr.type == ESP_IPADDR_TYPE_V4 && r->port) {
                snprintf(found, sizeof(found), "http://" IPSTR ":%u",
                         IP2STR(&a->addr.u_addr.ip4), (unsigned)r->port);
                break;
            }
        }
        if (!found[0] && r->hostname && r->port) {
            /* PTR answer without an address record: resolve the name. */
            esp_ip4_addr_t ip = { 0 };
            if (mdns_query_a(r->hostname, DISCOVER_TIMEOUT_MS, &ip) == ESP_OK) {
                snprintf(found, sizeof(found), "http://" IPSTR ":%u", IP2STR(&ip),
                         (unsigned)r->port);
            }
        }
    }
    mdns_query_results_free(results);
    if (!found[0]) {
        ESP_LOGW(TAG, "discover: host answered without a usable IPv4 address");
        return false;
    }
    bool changed;
    taskENTER_CRITICAL(&s_base_lock);
    changed = strcmp(s_base, found) != 0;
    memcpy(s_base, found, sizeof(s_base));
    taskEXIT_CRITICAL(&s_base_lock);
    if (changed) {
        ESP_LOGI(TAG, "discover: host is %s", found);
    }
    return true;
}
#else
static bool discover_host(void) { return false; }
#endif

static int upload_wav(const uint8_t *wav, size_t len)
{
    char url[96];
    host_url(url, sizeof(url), "/ask", CONFIG_AUDIOGADGET_ASK_URL);
    esp_http_client_config_t cfg = {
        .url = url,
        .method = HTTP_METHOD_POST,
        .timeout_ms = 30000,
    };
    esp_http_client_handle_t http = esp_http_client_init(&cfg);
    if (!http) {
        return -1;
    }
    esp_http_client_set_header(http, "Content-Type", "audio/wav");
    if (CONFIG_AUDIOGADGET_STREAM_TOKEN[0]) {
        esp_http_client_set_header(http, "X-Token", CONFIG_AUDIOGADGET_STREAM_TOKEN);
    }
    esp_http_client_set_post_field(http, (const char *)wav, (int)len);
    esp_err_t err = esp_http_client_perform(http);
    int status = err == ESP_OK ? esp_http_client_get_status_code(http) : -1;
    ESP_LOGI(TAG, "upload: %d bytes -> HTTP %d (%s)", (int)len, status,
             esp_err_to_name(err));
    esp_http_client_cleanup(http);
    return status;
}

/* M5 harness: record a fixed clip and upload it, no button required.
   One buffer only: the WAV header is written into the front of it and PCM is
   captured at +44. Two separate buffers cost 320 KB and don't fit in heap. */
static void capture_selftest(void)
{
    const size_t pcm_bytes = REC_BYTES;
    uint8_t *wav = malloc(pcm_bytes + 44);
    if (!wav) {
        ESP_LOGE(TAG, "no memory for capture: need %u, heap %u",
                 (unsigned)(pcm_bytes + 44), (unsigned)esp_get_free_heap_size());
        return;
    }
    ESP_LOGI(TAG, "capture buffer ok (%u bytes), heap %u",
             (unsigned)(pcm_bytes + 44), (unsigned)esp_get_free_heap_size());

    vTaskDelay(pdMS_TO_TICKS(2500));
    ESP_LOGI(TAG, "recording %d s at %d Hz (ES7210 MIC1|MIC2)", REC_SECONDS, REC_RATE);
    size_t got = record_once((int16_t *)(wav + 44), pcm_bytes, NULL);
    ESP_LOGI(TAG, "captured %u bytes (%.2f s)", (unsigned)got,
             (double)got / (REC_RATE * 2));
    if (got > 0) {
        const int16_t *pcm = (const int16_t *)(wav + 44);
        int16_t peak = 0;
        double sumsq = 0;
        size_t n = got / 2;
        for (size_t i = 0; i < n; i++) {
            int32_t v = pcm[i];
            int32_t a = v < 0 ? -v : v;
            if (a > peak) peak = (int16_t)a;
            sumsq += (double)v * v;
        }
        ESP_LOGI(TAG, "peak %d, rms %.0f", peak, n ? sqrt(sumsq / n) : 0.0);
        size_t total = wav_wrap((const int16_t *)(wav + 44), got, wav);
        upload_wav(wav, total);
    }
    free(wav);
}

/* Tell the host to abandon the answer it is currently speaking. Best effort:
   a failed cancel must not stop us from recording the new question. */
static void request_interrupt_now(void)
{
    char url[96];
    host_url(url, sizeof(url), "/interrupt", CONFIG_AUDIOGADGET_INTERRUPT_URL);
    esp_http_client_config_t cfg = {
        .url = url,
        .method = HTTP_METHOD_POST,
        .timeout_ms = 3000,
    };
    esp_http_client_handle_t http = esp_http_client_init(&cfg);
    if (!http) {
        return;
    }
    if (CONFIG_AUDIOGADGET_STREAM_TOKEN[0]) {
        esp_http_client_set_header(http, "X-Token", CONFIG_AUDIOGADGET_STREAM_TOKEN);
    }
    esp_http_client_set_post_field(http, "", 0);
    esp_err_t err = esp_http_client_perform(http);
    ESP_LOGI(TAG, "interrupt: %s", esp_err_to_name(err));
    esp_http_client_cleanup(http);
}

static void interrupt_task(void *arg)
{
    (void)arg;
    request_interrupt_now();
    vTaskDelete(NULL);
}

/* Runs alongside the recording: waiting for HTTP before opening the mic
   would cut off the first word. The local playback codec is already closed. */
static void request_interrupt(void)
{
    if (xTaskCreate(interrupt_task, "interrupt", 4096, NULL, 4, NULL) != pdPASS) {
        request_interrupt_now();
    }
}

/* Hold-to-talk: true while BOOT is held. Two consecutive "up" polls (~100 ms)
   count as a release, so contact bounce doesn't end the recording early. */
static int s_up_polls;

static bool button_held(void)
{
    if (gpio_get_level(BTN_GPIO) == 0) {
        s_up_polls = 0;
        return true;
    }
    return ++s_up_polls < 2;
}

/* Called while holding s_audio_lock. */
static void playback_suspend(void)
{
    s_playback_ready = false;
    esp_codec_dev_close(s_codec);
}

static void playback_restore(void)
{
    esp_codec_dev_sample_info_t fs = {
        .bits_per_sample = 16, .channel = 1, .channel_mask = 0,
        .sample_rate = SAMPLE_RATE, .mclk_multiple = 256,
    };
    s_playback_ready = esp_codec_dev_open(s_codec, &fs) == ESP_CODEC_DEV_OK;
    if (s_playback_ready) {
        esp_codec_dev_set_out_vol(s_codec, CONFIG_AUDIOGADGET_VOLUME);
        ESP_LOGI(TAG, "playback restored at %d Hz", SAMPLE_RATE);
    } else {
        ESP_LOGE(TAG, "failed to reopen playback");
    }
}

#if CONFIG_AUDIOGADGET_DIRECT_REALTIME
typedef struct {
    StreamBufferHandle_t buffer;
    StaticStreamBuffer_t storage;
    uint8_t *bytes;
    atomic_bool complete;
    atomic_bool playback_failed;
    SemaphoreHandle_t finished;
    led_strip_handle_t ring;
    unsigned refills;
    int64_t released_at;
    bool first_logged;
    bool started;
} direct_playback_t;

static void direct_playback_task(void *arg)
{
    direct_playback_t *playback = arg;
    bool priming = true;
    TickType_t next_audio = xTaskGetTickCount();
    uint8_t pcm[SAMPLE_RATE * sizeof(int16_t) / 50];
    while (true) {
        bool complete = atomic_load(&playback->complete);
        size_t available = xStreamBufferBytesAvailable(playback->buffer);
#if CONFIG_AUDIOGADGET_WIFI_CALL
        if (atomic_load(&s_call_button)) {
            atomic_store(&playback->playback_failed, true);
            break;
        }
#endif
        if (complete && available == 0) break;
        if (!complete && available < sizeof(pcm) && !priming) {
            playback->refills++;
            priming = true;
        }
        if (!complete && priming && available < WAKE_PCM_PREFILL) {
            next_audio = xTaskGetTickCount();
            vTaskDelay(pdMS_TO_TICKS(5));
            continue;
        }
        priming = false;
        vTaskDelayUntil(&next_audio, pdMS_TO_TICKS(20));
        size_t count = xStreamBufferReceive(playback->buffer, pcm, sizeof(pcm), 0);
#if CONFIG_AUDIOGADGET_WIFI_CALL
        spectrum_rgb_t color;
        if (playback->ring && spectrum_push((const int16_t *)pcm, count / 2, SAMPLE_RATE, &color))
            show_sarah(playback->ring, color, false);
#endif
        if (count && esp_codec_dev_write(s_codec, pcm, count) != ESP_CODEC_DEV_OK) {
            atomic_store(&playback->playback_failed, true);
            break;
        }
    }
    vTaskDelay(pdMS_TO_TICKS(40));
    xSemaphoreGive(playback->finished);
    vTaskDelete(NULL);
}

static esp_err_t direct_play_audio(const uint8_t *pcm, size_t bytes, void *context)
{
    direct_playback_t *playback = context;
    if (!playback->first_logged && playback->released_at) {
        ESP_LOGI(TAG, "direct: first audio after %.2f s", (esp_timer_get_time() - playback->released_at) / 1000000.0);
        playback->first_logged = true;
    }
    size_t offset = 0;
    while (offset < bytes) {
        if (atomic_load(&playback->playback_failed)) return ESP_FAIL;
        size_t count = xStreamBufferSend(playback->buffer, pcm + offset, bytes - offset,
                                         pdMS_TO_TICKS(100));
        offset += count;
    }
    return ESP_OK;
}

/* Provisioned over the USB console. Do not print the value. */
static void provision_direct_key(void)
{
    char key[256] = {0};
    size_t used = 0;
    bool complete = false;
    TickType_t until = xTaskGetTickCount() + pdMS_TO_TICKS(15000);
    while ((int32_t)(until - xTaskGetTickCount()) > 0 && used + 1 < sizeof(key)) {
        int c = fgetc(stdin);
        if (c == '\n') {
            complete = true;
            break;
        }
        if (c == EOF) {
            clearerr(stdin);
            vTaskDelay(pdMS_TO_TICKS(10));
        } else if (c >= 33 && c <= 126) {
            key[used++] = (char)c;
        } else {
            used = 0;
            break;
        }
    }
    nvs_handle_t nvs;
    esp_err_t err = complete && used && used + 1 < sizeof(key)
                        ? nvs_open("direct", NVS_READWRITE, &nvs) : ESP_ERR_INVALID_ARG;
    if (err == ESP_OK) {
        err = nvs_set_str(nvs, "openai_key", key);
        if (err == ESP_OK) err = nvs_commit(nvs);
        nvs_close(nvs);
    }
    memset(key, 0, sizeof(key));
    ESP_LOGI(TAG, "direct key provisioning: %s", esp_err_to_name(err));
}

static void direct_start(void)
{
    char key[256] = {0};
    size_t length = sizeof(key);
    nvs_handle_t nvs;
    esp_err_t err = nvs_open("direct", NVS_READONLY, &nvs);
    if (err == ESP_OK) {
        err = nvs_get_str(nvs, "openai_key", key, &length);
        nvs_close(nvs);
    }
    if (err == ESP_OK) err = realtime_stream_start(key);
    memset(key, 0, sizeof(key));
    ESP_LOGI(TAG, "direct: background connection start: %s", esp_err_to_name(err));
}

static esp_err_t direct_begin(direct_playback_t *playback)
{
    playback->bytes = heap_caps_malloc(WAKE_PCM_BUFFER, MALLOC_CAP_SPIRAM | MALLOC_CAP_8BIT);
    playback->finished = xSemaphoreCreateBinary();
    if (playback->bytes && playback->finished)
        playback->buffer = xStreamBufferCreateStatic(WAKE_PCM_BUFFER, 1, playback->bytes, &playback->storage);
    playback->started = playback->buffer && xTaskCreate(direct_playback_task, "direct_audio", 4096,
                                      playback, 3, NULL) == pdPASS;
    return playback->started ? realtime_stream_begin(direct_play_audio, playback) : ESP_ERR_NO_MEM;
}

static esp_err_t direct_drain(direct_playback_t *playback, esp_err_t err)
{
    if (playback->started) {
        atomic_store(&playback->complete, true);
        xSemaphoreTake(playback->finished, portMAX_DELAY);
        if (err == ESP_OK && atomic_load(&playback->playback_failed)) err = ESP_FAIL;
        ESP_LOGI(TAG, "direct: playback refills %u", playback->refills);
    }
    if (playback->buffer) vStreamBufferDelete(playback->buffer);
    if (playback->finished) vSemaphoreDelete(playback->finished);
    free(playback->bytes);
    return err;
}

static void direct_capture(bool hold)
{
    xSemaphoreTake(s_audio_lock, portMAX_DELAY);
    direct_playback_t playback = {0};
    esp_err_t err = direct_begin(&playback);
    bool turn_started = err == ESP_OK;
    size_t captured = 0;
    if (turn_started) {
        playback_suspend();
        err = mic_open();
        if (err == ESP_OK) {
            int16_t frame[800]; /* 50 ms; the network task batches these asynchronously. */
            s_up_polls = 0;
            size_t max_bytes = hold ? REC_MAX_BYTES : REC_BYTES;
            while (captured < max_bytes && (!hold || button_held())) {
                int rc = esp_codec_dev_read(s_mic, frame, sizeof(frame));
                if (rc != ESP_CODEC_DEV_OK) { err = ESP_FAIL; break; }
                err = realtime_stream_write(frame, sizeof(frame) / sizeof(frame[0]));
                if (err != ESP_OK) break;
                captured += sizeof(frame);
            }
            mic_close();
        }
        playback_restore();
        ESP_LOGI(TAG, "direct: captured %u bytes", (unsigned)captured);
        bool cancel = err != ESP_OK || (hold && captured < REC_TAP_BYTES);
        playback.released_at = esp_timer_get_time();
        esp_err_t result = realtime_stream_finish(cancel);
        if (err == ESP_OK) err = result;
    }
    err = direct_drain(&playback, err);
    xSemaphoreGive(s_audio_lock);
    ESP_LOGI(TAG, "direct: streamed turn finished: %s", esp_err_to_name(err));
}

#endif

/* Half-duplex capture: playback and capture share the I2S clocks, so TX is
   released before the mic is opened and restored immediately afterwards.
   hold=true records while BOOT is held (up to 30 s in PSRAM); hold=false
   records a fixed 3 s (serial 'r' trigger). */
static void capture_and_send(bool hold)
{
#if CONFIG_AUDIOGADGET_DIRECT_REALTIME
    direct_capture(hold);
    return;
#else
    xSemaphoreTake(s_audio_lock, portMAX_DELAY);
    ESP_LOGI(TAG, "capture: releasing playback");
    playback_suspend();
    request_interrupt();

    size_t max_bytes = hold ? REC_MAX_BYTES : REC_BYTES;
    uint8_t *wav = heap_caps_malloc(max_bytes + 44, MALLOC_CAP_SPIRAM | MALLOC_CAP_8BIT);
    if (!wav) {
        /* No PSRAM: fall back to the old 3 s buffer in internal RAM. */
        max_bytes = REC_BYTES;
        wav = malloc(max_bytes + 44);
    }
    if (!wav) {
        ESP_LOGE(TAG, "capture: no memory (%u needed, %u free)",
                 (unsigned)(max_bytes + 44), (unsigned)esp_get_free_heap_size());
    }
    size_t got = 0;
    if (wav) {
        s_up_polls = 0;
        ESP_LOGI(TAG, "capture: recording %s (max %u s) at %d Hz",
                 hold ? "while BOOT is held" : "fixed clip",
                 (unsigned)(max_bytes / (REC_RATE * 2)), REC_RATE);
        got = record_once((int16_t *)(wav + 44), max_bytes, hold ? button_held : NULL);
    }

    /* Restore playback BEFORE uploading. The host speaks its answer while
       handling /ask, so the reply audio arrives while the POST is still in
       flight; restoring afterwards discards it on a closed codec. */
    playback_restore();
    xSemaphoreGive(s_audio_lock);

    if (!wav) {
        return;
    }
    if (hold && got < REC_TAP_BYTES) {
        /* A quick tap: the interrupt already stopped the answer; nothing to ask. */
        ESP_LOGI(TAG, "capture: tap (%.2f s), answer stopped, nothing uploaded",
                 (double)got / (REC_RATE * 2));
    } else if (got > 0) {
        const int16_t *pcm = (const int16_t *)(wav + 44);
        int peak = 0;
        for (size_t i = 0; i < got / 2; i++) {
            int v = pcm[i] < 0 ? -pcm[i] : pcm[i];
            if (v > peak) peak = v;
        }
        ESP_LOGI(TAG, "capture: %u bytes (%.1f s), peak %d", (unsigned)got,
                 (double)got / (REC_RATE * 2), peak);
        size_t total = wav_wrap(pcm, got, wav);
        upload_wav(wav, total);
    } else {
        ESP_LOGW(TAG, "capture: nothing recorded");
    }
    heap_caps_free(wav);
#endif /* non-direct capture */
}

/* Push-to-talk: BOOT button is active low with a pull-up. */
static void button_task(void *arg)
{
    (void)arg;
    gpio_config_t io = {
        .pin_bit_mask = 1ULL << BTN_GPIO,
        .mode = GPIO_MODE_INPUT,
        .pull_up_en = GPIO_PULLUP_ENABLE,
        .pull_down_en = GPIO_PULLDOWN_DISABLE,
        .intr_type = GPIO_INTR_DISABLE,
    };
    gpio_config(&io);
#if CONFIG_AUDIOGADGET_WIFI_CALL
    ESP_LOGI(TAG, "call: BOOT toggles call mode");
#else
    ESP_LOGI(TAG, "hold-to-talk ready on GPIO%d (tap = stop talking; 'r' over serial = 3 s clip); "
                  "PSRAM free %u bytes", BTN_GPIO,
             (unsigned)heap_caps_get_free_size(MALLOC_CAP_SPIRAM));
#endif

    bool was_down = false;
    while (true) {
        bool down = gpio_get_level(BTN_GPIO) == 0;
        if (down && !was_down) {
#if CONFIG_AUDIOGADGET_WIFI_CALL
            atomic_store(&s_call_button, true);
            realtime_stream_interrupt();
#else
            xTaskNotify(s_serial_task, SERIAL_STOP_AUDIO, eSetBits);
#if CONFIG_AUDIOGADGET_DIRECT_REALTIME
            capture_and_send(true); /* returns after release (or 30 s) and upload */
            down = gpio_get_level(BTN_GPIO) == 0;
#endif
#endif
        }
        was_down = down;
        vTaskDelay(pdMS_TO_TICKS(50));
    }
}

static const spectrum_rgb_t s_ring_off = {0};
static const spectrum_rgb_t s_ring_blue = { .blue = LED_RING_BLUE };

typedef struct {
    spectrum_rgb_t color;
    spectrum_rgb_t status;
} ring_frame_t;

static esp_err_t write_led_ring(led_strip_handle_t ring, ring_frame_t frame)
{
    ESP_RETURN_ON_FALSE(ring, ESP_ERR_INVALID_STATE, TAG, "LED ring unavailable");
    spectrum_rgb_t color = frame.color;
    bool has_status = frame.status.red || frame.status.green;
    if (color.red < frame.status.red) {
        color.red = frame.status.red;
    }
    if (color.green < frame.status.green) {
        color.green = frame.status.green;
    }
    for (int i = 0; i < LED_RING_PIXELS; i++) {
        /* Keep one pixel readable even when the spectrum is bright. */
        spectrum_rgb_t pixel = i == 0 && has_status ? frame.status : color;
        ESP_RETURN_ON_ERROR(led_strip_set_pixel(ring, i, pixel.red, pixel.green, pixel.blue),
                            TAG, "set LED pixel");
    }
    return led_strip_refresh(ring);
}

#if CONFIG_AUDIOGADGET_XDIS_ALERT
static StaticSemaphore_t s_ring_lock_storage;
static SemaphoreHandle_t s_ring_lock;
static ring_frame_t s_normal_frame;
static bool s_xdis_alert;

static void set_xdis_alert(led_strip_handle_t ring, bool alert)
{
    xSemaphoreTake(s_ring_lock, portMAX_DELAY);
    if (alert != s_xdis_alert) {
        const ring_frame_t red = { .color.red = LED_RING_RED };
        esp_err_t err = write_led_ring(ring, alert ? red : s_normal_frame);
        if (err == ESP_OK) {
            s_xdis_alert = alert;
            ESP_LOGI(TAG, "XDIS ring alert %s", alert ? "on" : "off");
        } else {
            ESP_LOGW(TAG, "XDIS ring alert update failed: %s", esp_err_to_name(err));
        }
    }
    xSemaphoreGive(s_ring_lock);
}

static int xdis_alert_status(void)
{
#if CONFIG_AUDIOGADGET_USB_VOICE
    return usb_voice_xdis_status();
#else
    char url[sizeof(CONFIG_AUDIOGADGET_STREAM_URL) + sizeof(s_base)];
    host_url(url, sizeof(url), "/stream", CONFIG_AUDIOGADGET_STREAM_URL);
    struct http_parser_url parsed;
    http_parser_url_init(&parsed);
    if (http_parser_parse_url(url, strlen(url), 0, &parsed) != 0 ||
        !(parsed.field_set & (1U << UF_HOST))) {
        return 0;
    }
    char *host = url + parsed.field_data[UF_HOST].off;
    host[parsed.field_data[UF_HOST].len] = '\0';
    const esp_http_client_config_t cfg = {
        .host = host,
        .port = XDIS_ALERT_PORT,
        .path = "/xdis-alert",
        .transport_type = HTTP_TRANSPORT_OVER_TCP,
        .disable_auto_redirect = true,
        .timeout_ms = 1200,
    };
    esp_http_client_handle_t http = esp_http_client_init(&cfg);
    if (!http) {
        return 0;
    }
    int status = esp_http_client_perform(http) == ESP_OK ? esp_http_client_get_status_code(http) : 0;
    esp_http_client_cleanup(http);
    return status;
#endif
}

static void xdis_alert_task(void *arg)
{
    led_strip_handle_t ring = arg;
    bool alert = false;
    TickType_t last_status = 0;
    TickType_t alert_since = 0;
    bool alert_pending = false;
    while (true) {
#if !CONFIG_AUDIOGADGET_USB_VOICE
        if (xEventGroupGetBits(s_wifi_events) & WIFI_CONNECTED_BIT) {
#endif
        int status = xdis_alert_status();
        if (status == 204 || status == 503) {
            if (status == 503) {
                if (!alert_pending) {
                    alert_pending = true;
                    alert_since = xTaskGetTickCount();
                }
                if (xTaskGetTickCount() - alert_since >= pdMS_TO_TICKS(6000)) {
                    alert = true;
                }
            } else {
                alert = false;
                alert_pending = false;
            }
            last_status = xTaskGetTickCount();
        }
#if !CONFIG_AUDIOGADGET_USB_VOICE
        }
#endif
        if (alert && xTaskGetTickCount() - last_status >= pdMS_TO_TICKS(XDIS_ALERT_EXPIRE_MS)) {
            alert = false;
            alert_pending = false;
        }
        set_xdis_alert(ring, alert);
#if CONFIG_AUDIOGADGET_USB_VOICE
        vTaskDelay(pdMS_TO_TICKS(usb_voice_memory_active() ? 50 : XDIS_ALERT_POLL_MS));
#else
        vTaskDelay(pdMS_TO_TICKS(XDIS_ALERT_POLL_MS));
#endif
    }
}
#endif

static esp_err_t set_ring_frame(led_strip_handle_t ring, ring_frame_t frame)
{
#if CONFIG_AUDIOGADGET_XDIS_ALERT
    xSemaphoreTake(s_ring_lock, portMAX_DELAY);
    s_normal_frame = frame;
    esp_err_t err = s_xdis_alert ? ESP_OK : write_led_ring(ring, frame);
    xSemaphoreGive(s_ring_lock);
    return err;
#else
    return write_led_ring(ring, frame);
#endif
}

static esp_err_t set_led_ring(led_strip_handle_t ring, spectrum_rgb_t color)
{
    return set_ring_frame(ring, (ring_frame_t){ .color = color });
}

static esp_err_t show_sarah(led_strip_handle_t ring, spectrum_rgb_t color, bool listening)
{
    /* A bass-heavy spectrum previously made every pixel red, visually
       indistinguishable from an XDIS alert. Keep mixed spectrum colors while
       reserving a solid red ring for the alert. */
    unsigned other = color.green > color.blue ? color.green : color.blue;
    unsigned red_limit = other * 2 + LED_STATUS_DIM;
    if (color.red > red_limit) {
        color.red = red_limit;
    }
    ring_frame_t frame = { .color = color };
#if CONFIG_AUDIOGADGET_USB_VOICE
    bool connected = usb_voice_ready();
    usb_voice_report_status(!connected ? 3 : (listening ? 1 : 2));
    listening = listening && connected;
#endif
    if (listening) {
        frame.status.green = LED_STATUS_DIM;
    } else {
        frame.status.red = LED_STATUS_DIM;
    }
    return set_ring_frame(ring, frame);
}

#if CONFIG_AUDIOGADGET_WIFI_CALL
/* One owner switches the shared I2S clock. Only speech inside an active
   call enters the sender. Keep 320 ms of local pre-roll for VAD delay. */
#define CALL_PREROLL 10
#define CALL_IDLE_US (120LL * 1000000)
#define CALL_TURN_FRAMES 625

static void call_chime(bool starting)
{
    int16_t pcm[SAMPLE_RATE / 100];
    for (int part = 0; part < 2; ++part) {
        float hz = (starting == (part == 1)) ? 880 : 550;
        for (int n = 0; n < 10; ++n) {
            for (int j = 0; j < SAMPLE_RATE / 100; ++j) {
                float t = (float)(n * (SAMPLE_RATE / 100) + j) / SAMPLE_RATE;
                pcm[j] = 3600 * sinf(2 * M_PI * hz * t) * sinf(10 * M_PI * t);
            }
            esp_codec_dev_write(s_codec, pcm, sizeof(pcm));
        }
    }
    vTaskDelay(pdMS_TO_TICKS(70));
}

static void call_task(void *arg)
{
    led_strip_handle_t ring = arg;
    int16_t mic[CALL_FRAME];
    int16_t (*history)[CALL_FRAME] = heap_caps_calloc(CALL_PREROLL, sizeof(*history),
                                                     MALLOC_CAP_SPIRAM | MALLOC_CAP_8BIT);
    if (!history || call_commands_init() != ESP_OK || spectrum_init() != ESP_OK) {
        ESP_LOGE(TAG, "call: local recognizer unavailable");
        show_sarah(ring, s_ring_off, false);
        free(history);
        vTaskDelete(NULL);
        return;
    }
    direct_start();
    bool active = false;
    xSemaphoreTake(s_audio_lock, portMAX_DELAY);
    for (;;) {
        playback_suspend();
        if (mic_open() != ESP_OK) {
            playback_restore();
            if (active) realtime_stream_disconnect();
            active = false;
            show_sarah(ring, s_ring_off, false);
            vTaskDelay(pdMS_TO_TICKS(1000));
            continue;
        }
        spectrum_reset();
        call_commands_reset();
        int64_t idle_limit = esp_timer_get_time() + CALL_IDLE_US;
        unsigned next = 0, buffered = 0, frames = 0, warmup = 12, loud = 0, quiet = 0;
        bool sending = false, start = false, stop = false;
        unsigned missed = 0;
        direct_playback_t reply = { .ring = ring };
        esp_err_t err = ESP_OK;
        if (!active) atomic_store(&s_call_button, false);
        ESP_LOGI(TAG, "call: listening (%s)", active ? "in call" : "local only");
        for (;;) {
            if (esp_codec_dev_read(s_mic, mic, sizeof(mic)) != ESP_CODEC_DEV_OK) {
                err = ESP_FAIL;
                break;
            }
            bool ready = realtime_stream_ready() &&
                         (xEventGroupGetBits(s_wifi_events) & WIFI_CONNECTED_BIT);
            if (!active && atomic_exchange(&s_call_button, false) && ready) {
                start = true;
                break;
            }
            if (active && (atomic_load(&s_call_button) || !ready ||
                           (!sending && esp_timer_get_time() > idle_limit))) {
                stop = true;
                break;
            }
            spectrum_rgb_t color;
            if (spectrum_push(mic, CALL_FRAME, REC_RATE, &color)) {
                if (active && color.blue < 12) color.blue = 12;
                show_sarah(ring, color, ready);
            }
            call_frame_t frame;
            if (!call_commands_process(mic, &frame)) {
                if (++missed < 32) continue;
                err = ESP_ERR_TIMEOUT;
                break;
            }
            missed = 0;
            vTaskDelay(1);
            if (warmup) { warmup--; continue; }
            if (!active) {
                if (ready && frame.command == CALL_START) {
                    start = true;
                    break;
                }
                continue;
            }
            if (frame.command == CALL_END) {
                stop = true;
                break;
            }
            if (!sending) {
                memcpy(history[next], frame.pcm, sizeof(mic));
                next = (next + 1) % CALL_PREROLL;
                if (buffered < CALL_PREROLL) buffered++;
                if (frame.speech && frame.loud) loud++;
                else if (!frame.speech) loud = 0;
                if (loud < 3) continue;
                err = direct_begin(&reply);
                if (err != ESP_OK) break;
                sending = true;
                ESP_LOGI(TAG, "call: streaming speech");
                for (unsigned n = buffered; n && err == ESP_OK; --n)
                    err = realtime_stream_write(history[(next + CALL_PREROLL - n) % CALL_PREROLL], CALL_FRAME);
            } else {
                err = realtime_stream_write(frame.pcm, CALL_FRAME);
            }
            quiet = frame.loud ? 0 : quiet + 1;
            if (err != ESP_OK || !frame.speech || quiet >= 16 || ++frames >= CALL_TURN_FRAMES) break;
        }
        mic_close();
        playback_restore();
        if (!s_playback_ready) err = ESP_FAIL;
        show_sarah(ring, s_ring_off, false);
        if (sending) {
            reply.released_at = esp_timer_get_time();
            esp_err_t result = realtime_stream_finish(stop || err != ESP_OK);
            if (err == ESP_OK) err = result;
            if (realtime_stream_end_requested()) stop = true;
        }
        err = direct_drain(&reply, err);
        if (err != ESP_OK) ESP_LOGW(TAG, "call: audio error %s", esp_err_to_name(err));
        if (active && (stop || err != ESP_OK || atomic_load(&s_call_button) || !realtime_stream_ready())) {
            active = false;
            realtime_stream_disconnect();
            ESP_LOGI(TAG, "call: ended");
            if (s_playback_ready) call_chime(false);
        } else if (start && err == ESP_OK && realtime_stream_ready()) {
            active = true;
            ESP_LOGI(TAG, "call: started");
            call_chime(true);
        }
    }
}
#endif

static esp_err_t monitor_mic_open(void)
{
    ESP_RETURN_ON_FALSE(xSemaphoreTake(s_audio_lock, pdMS_TO_TICKS(150)) == pdTRUE,
                        ESP_ERR_TIMEOUT, TAG, "audio busy");
    playback_suspend();
    esp_err_t err = mic_open();
    if (err != ESP_OK) {
        playback_restore();
        xSemaphoreGive(s_audio_lock);
    }
    return err;
}

static void monitor_mic_close(void)
{
    mic_close();
    playback_restore();
    xSemaphoreGive(s_audio_lock);
}

static esp_err_t start_spectrum(led_strip_handle_t ring)
{
    ESP_RETURN_ON_FALSE(ring, ESP_ERR_INVALID_STATE, TAG, "LED ring unavailable");
    ESP_RETURN_ON_ERROR(spectrum_init(), TAG, "spectrum FFT init");
    ESP_RETURN_ON_ERROR(monitor_mic_open(), TAG, "spectrum mic");
    spectrum_reset();
    ESP_LOGI(TAG, "spectrum on (local mic, playback paused)");
    return ESP_OK;
}

static void stop_spectrum(led_strip_handle_t ring, bool ring_on)
{
    spectrum_reset();
    monitor_mic_close();
    ESP_ERROR_CHECK_WITHOUT_ABORT(set_led_ring(ring, ring_on ? s_ring_blue : s_ring_off));
    ESP_LOGI(TAG, "spectrum off");
}

typedef struct {
    int status;
    bool complete;
} wake_reply_t;

typedef struct {
    size_t length;
    bool followup;
    bool button;
    bool provisional;
    uint8_t *wav;
} wake_request_t;

typedef struct {
    uint8_t *wav;
    uint8_t *button_wav;
    size_t button_length;
    bool active;
    bool mic_open;
    bool pending;
    bool discard_reply;
    bool queued_utterance;
    bool armed;
    TickType_t armed_at;
    TickType_t next_request;
    bool speaking;
    bool speech_complete;
    bool speech_failed;
    bool speech_refilling;
    unsigned speech_refills;
    TickType_t question_end;
    uint32_t first_audio_ms;
    TickType_t next_audio;
    spectrum_rgb_t color;
    wake_audio_t audio;
    wake_audio_t pending_audio;
} wake_session_t;

static wake_session_t s_wake;
static wake_request_t s_wake_request;
static QueueHandle_t s_wake_replies;
static StreamBufferHandle_t s_wake_pcm;
static StaticStreamBuffer_t s_wake_pcm_storage;
static atomic_bool s_wake_cancelled;
#if CONFIG_AUDIOGADGET_USB_VOICE
static atomic_bool s_confirming;
static atomic_bool s_request_accepted;

static void wake_request_accepted(void)
{
    atomic_store(&s_request_accepted, true);
}

static bool confirm_utterance(void)
{
    TickType_t start = xTaskGetTickCount();
    while (atomic_load(&s_confirming) && !atomic_load(&s_wake_cancelled)) {
        if (xTaskGetTickCount() - start > pdMS_TO_TICKS(1000)) {
            return false;
        }
        vTaskDelay(pdMS_TO_TICKS(2));
    }
    return !atomic_load(&s_wake_cancelled);
}
#endif

/* Keep enough audio ahead of the speaker to absorb gaps in the download. */
typedef struct {
    int64_t bytes;
    bool started;
} wake_download_t;

static bool wake_buffer_audio(const uint8_t *data, size_t length, void *context)
{
    wake_download_t *download = context;
#if !CONFIG_AUDIOGADGET_USB_VOICE
    const int64_t max_bytes = 60LL * SAMPLE_RATE * 2;
    if (download->bytes + (int64_t)length > max_bytes) {
        ESP_LOGW(TAG, "wake: HTTP reply exceeded the audio limit");
        return false;
    }
#endif
    /* USB acknowledges each block as it enters the fixed-size playback buffer. */
    if (length % 2) {
        ESP_LOGW(TAG, "wake: invalid PCM block");
        return false;
    }
    while (xStreamBufferSpacesAvailable(s_wake_pcm) < length) {
        if (atomic_load(&s_wake_cancelled)) {
            return false;
        }
        vTaskDelay(pdMS_TO_TICKS(10));
    }
    if (atomic_load(&s_wake_cancelled)) {
        return false;
    }
    xStreamBufferSend(s_wake_pcm, data, length, 0);
    download->bytes += length;
    if (!download->started && download->bytes >= WAKE_PCM_START) {
        wake_reply_t reply = { .status = 200 };
        xQueueSend(s_wake_replies, &reply, portMAX_DELAY);
        download->started = true;
    }
    return true;
}

#if !CONFIG_AUDIOGADGET_USB_VOICE
static int wake_download(esp_http_client_handle_t http)
{
    const int64_t max_bytes = 60LL * SAMPLE_RATE * 2;
    int64_t length = esp_http_client_get_content_length(http);
    bool chunked = esp_http_client_is_chunked_response(http);
    if (!chunked && (length <= 0 || length % 2 || length > max_bytes)) {
        ESP_LOGW(TAG, "wake: invalid playback length");
        return -1;
    }

    uint8_t data[WAKE_PCM_READ_BYTES];
    wake_download_t download = {0};
    while (!atomic_load(&s_wake_cancelled) && (chunked || download.bytes < length)) {
        int want = sizeof(data);
        if (!chunked && length - download.bytes < want) {
            want = (int)(length - download.bytes);
        }
        int got = esp_http_client_read_response(http, (char *)data, want);
        if (got <= 0) {
            break;
        }
        if (!wake_buffer_audio(data, got, &download)) {
            return -1;
        }
    }
    if (!download.bytes || !esp_http_client_is_complete_data_received(http) ||
        (!chunked && download.bytes != length)) {
        if (!atomic_load(&s_wake_cancelled)) {
            ESP_LOGW(TAG, "wake: audio download incomplete after %lld bytes", (long long)download.bytes);
        }
        return -1;
    }
    return 200;
}
#endif

static int wake_exchange(const wake_request_t *request)
{
#if CONFIG_AUDIOGADGET_USB_VOICE
    wake_download_t download = {0};
    int status = usb_voice_ask(request->wav, request->length, request->followup,
                               request->button, request->provisional ? confirm_utterance : NULL,
                               wake_request_accepted, wake_buffer_audio, &download);
    return status == 200 && !download.bytes ? -1 : status;
#else
    int status = -1;
    char url[96];
    host_url(url, sizeof(url), "/wake", CONFIG_AUDIOGADGET_WAKE_URL);
    esp_http_client_config_t cfg = {
        .url = url, .method = HTTP_METHOD_POST, .timeout_ms = 30000,
    };
    esp_http_client_handle_t http = esp_http_client_init(&cfg);
    if (!http) {
        return status;
    }
    esp_http_client_set_header(http, "Content-Type", "audio/wav");
    esp_http_client_set_header(http, "X-Wake-Token", CONFIG_AUDIOGADGET_WAKE_TOKEN);
    esp_http_client_set_header(http, "X-Wake-Stream", "1");
    if (request->button) {
        esp_http_client_set_header(http, "X-Wake-Button", "1");
    } else if (request->followup) {
        esp_http_client_set_header(http, "X-Wake-Followup", "1");
    }
    char rate[12];
    snprintf(rate, sizeof(rate), "%d", SAMPLE_RATE);
    esp_http_client_set_header(http, "X-Playback-Rate", rate);

    if (esp_http_client_open(http, (int)request->length) == ESP_OK &&
        esp_http_client_write(http, (const char *)request->wav, (int)request->length)
            == (int)request->length) {
        int64_t headers = esp_http_client_fetch_headers(http);
        if (headers >= 0) {
            status = esp_http_client_get_status_code(http);
            if (status == 200) {
                status = wake_download(http);
            }
        } else {
            ESP_LOGW(TAG, "wake: timeout or read failure waiting for reply headers");
        }
    }
    esp_http_client_cleanup(http);
    return status;
#endif
}

static void wake_request_task(void *arg)
{
    (void)arg;
    wake_reply_t reply = { .status = wake_exchange(&s_wake_request), .complete = true };
    if (s_wake_request.button) {
        heap_caps_free(s_wake_request.wav);
    }
    xQueueSend(s_wake_replies, &reply, portMAX_DELAY);
    vTaskDelete(NULL);
}

static void stop_wake(led_strip_handle_t ring, bool ring_on)
{
#if CONFIG_AUDIOGADGET_USB_VOICE
    if (s_wake.speaking && !s_wake.pending) {
        usb_voice_interrupted();
    }
#endif
    if (s_wake.mic_open) {
        monitor_mic_close();
        s_wake.mic_open = false;
    } else {
        xSemaphoreGive(s_audio_lock);
    }
    s_wake.active = false;
    s_wake.speaking = false;
    atomic_store(&s_wake_cancelled, true);
    heap_caps_free(s_wake.button_wav);
    s_wake.button_wav = NULL;
    /* A network request can finish after the user switches modes. Its WAV
       remains valid until the worker posts its result. */
    if (!s_wake.pending) {
        heap_caps_free(s_wake.wav);
        s_wake.wav = NULL;
    }
    spectrum_reset();
    ESP_ERROR_CHECK_WITHOUT_ABORT(set_led_ring(ring, ring_on ? s_ring_blue : s_ring_off));
    ESP_LOGI(TAG, "wake: off");
}

static esp_err_t start_wake(led_strip_handle_t ring)
{
    ESP_RETURN_ON_FALSE(ring && CONFIG_AUDIOGADGET_WAKE_TOKEN[0], ESP_ERR_INVALID_STATE,
                        TAG, "wake needs the LED ring and a matching host token");
    ESP_RETURN_ON_FALSE(!s_wake.pending, ESP_ERR_INVALID_STATE, TAG, "wake request still finishing");
    ESP_RETURN_ON_ERROR(spectrum_init(), TAG, "wake spectrum FFT init");
    if (!s_wake_replies) {
        s_wake_replies = xQueueCreate(1, sizeof(wake_reply_t));
        ESP_RETURN_ON_FALSE(s_wake_replies, ESP_ERR_NO_MEM, TAG, "wake reply queue");
    }
    if (!s_wake_pcm) {
        uint8_t *storage = heap_caps_malloc(WAKE_PCM_BUFFER, MALLOC_CAP_SPIRAM | MALLOC_CAP_8BIT);
        ESP_RETURN_ON_FALSE(storage, ESP_ERR_NO_MEM, TAG, "wake PCM cache needs PSRAM");
        s_wake_pcm = xStreamBufferCreateStatic(WAKE_PCM_BUFFER, 1, storage, &s_wake_pcm_storage);
    }
    s_wake.wav = heap_caps_malloc(44 + WAKE_MAX_SAMPLES * sizeof(int16_t),
                                  MALLOC_CAP_SPIRAM | MALLOC_CAP_8BIT);
    ESP_RETURN_ON_FALSE(s_wake.wav, ESP_ERR_NO_MEM, TAG, "wake buffer needs PSRAM");
    esp_err_t err = monitor_mic_open();
    if (err != ESP_OK) {
        heap_caps_free(s_wake.wav);
        s_wake.wav = NULL;
        return err;
    }
    s_wake.active = true;
    s_wake.mic_open = true;
    s_wake.armed = false;
    s_wake.queued_utterance = false;
    s_wake.discard_reply = false;
    s_wake.next_request = xTaskGetTickCount();
    s_wake.color = s_ring_off;
    spectrum_reset();
    wake_audio_reset(&s_wake.audio);
    ESP_ERROR_CHECK_WITHOUT_ABORT(show_sarah(ring, s_ring_off, true));
    ESP_LOGI(TAG, "wake: listening for Sarah");
    return ESP_OK;
}

static esp_err_t wake_finish_request(void)
{
    wake_reply_t reply;
    if (!s_wake.pending || xQueueReceive(s_wake_replies, &reply, 0) != pdTRUE) {
        return ESP_OK;
    }
    s_wake.pending = !reply.complete;
#if CONFIG_AUDIOGADGET_USB_VOICE
    atomic_store(&s_confirming, false);
    if (reply.complete) {
        atomic_store(&s_request_accepted, false);
    }
#endif
    if (!s_wake.active) {
        if (reply.complete) {
            heap_caps_free(s_wake.wav);
            s_wake.wav = NULL;
        }
        return ESP_OK;
    }
    if (s_wake.discard_reply) {
        s_wake.discard_reply = !reply.complete;
        return ESP_OK;
    }
    if (s_wake.speaking) {
        s_wake.speech_complete = reply.complete;
        s_wake.speech_failed = reply.status != 200;
        return ESP_OK;
    }

    if (reply.status == 401 || reply.status == 404 || reply.status == 409) {
        ESP_LOGW(TAG, "wake: host rejected setup (HTTP %d)", reply.status);
        return ESP_FAIL;
    }
    if (reply.status == 202 && !s_wake.armed) {
        s_wake.armed_at = xTaskGetTickCount();
        ESP_LOGI(TAG, "wake: ask your question");
    }
    s_wake.armed = reply.status == 202;
    wake_audio_reset(&s_wake.audio);
#if CONFIG_AUDIOGADGET_USB_VOICE
    if (reply.status == 204) {
        memcpy(s_wake.audio.history, s_wake.pending_audio.history, sizeof(s_wake.audio.history));
        s_wake.audio.next_frame = s_wake.pending_audio.next_frame;
        s_wake.audio.history_count = s_wake.pending_audio.history_count;
    }
#endif
    if (reply.status == 200) {
        s_wake.speaking = true;
        s_wake.speech_complete = reply.complete;
        s_wake.speech_failed = false;
        s_wake.speech_refilling = false;
        s_wake.speech_refills = 0;
        s_wake.first_audio_ms = 0;
        mic_close();
        s_wake.mic_open = false;
        playback_restore();
        /* Start immediately, then pace subsequent writes at 20 ms. */
        s_wake.next_audio = xTaskGetTickCount() - pdMS_TO_TICKS(20);
        s_wake.color = s_ring_off;
        spectrum_reset();
        ESP_LOGI(TAG, "wake: playing reply with %u bytes buffered",
                 (unsigned)xStreamBufferBytesAvailable(s_wake_pcm));
        return s_playback_ready ? ESP_OK : ESP_FAIL;
    }
    if (reply.status != 202 && reply.status != 204) {
        ESP_LOGW(TAG, "wake: host exchange failed (%d), retrying", reply.status);
        s_wake.next_request = xTaskGetTickCount() + pdMS_TO_TICKS(1000);
    }
    return ESP_OK;
}

static esp_err_t wake_resume_mic(void)
{
    s_wake.speaking = false;
    playback_suspend();
    spectrum_reset();
    wake_audio_reset(&s_wake.audio);
    esp_err_t err = mic_open();
    s_wake.mic_open = err == ESP_OK;
    if (err != ESP_OK) {
        playback_restore();
    }
    return err;
}

#if !CONFIG_AUDIOGADGET_DIRECT_REALTIME
static esp_err_t wake_record_button(led_strip_handle_t ring, bool hold)
{
#if CONFIG_AUDIOGADGET_USB_VOICE
    if (s_wake.speaking && !s_wake.pending) {
        usb_voice_interrupted();
    }
#endif
    s_wake.queued_utterance = false;
    if (s_wake.pending) {
        s_wake.discard_reply = true;
        atomic_store(&s_wake_cancelled, true);
    }
    if (s_wake.speaking) {
        ESP_RETURN_ON_ERROR(wake_resume_mic(), TAG, "button mic");
    }
    heap_caps_free(s_wake.button_wav);
    s_wake.button_wav = NULL;
    s_wake.armed = false;
    wake_audio_reset(&s_wake.audio);

    size_t max_bytes = hold ? REC_MAX_BYTES : REC_BYTES;
    uint8_t *wav = heap_caps_malloc(max_bytes + 44, MALLOC_CAP_SPIRAM | MALLOC_CAP_8BIT);
    ESP_RETURN_ON_FALSE(wav, ESP_ERR_NO_MEM, TAG, "button recording buffer");
    s_up_polls = 0;
    ESP_LOGI(TAG, "wake: recording button question");
    ESP_ERROR_CHECK_WITHOUT_ABORT(show_sarah(ring, s_ring_off, true));
    int16_t *pcm = (int16_t *)(wav + 44);
    size_t got = record_pcm(pcm, max_bytes, hold ? button_held : NULL);
    if (got >= REC_TAP_BYTES) {
        ESP_ERROR_CHECK_WITHOUT_ABORT(show_sarah(ring, s_ring_off, false));
        s_wake.question_end = xTaskGetTickCount();
        s_wake.button_length = wav_wrap(pcm, got, wav);
        s_wake.button_wav = wav;
    } else {
        heap_caps_free(wav);
    }
    return ESP_OK;
}
#endif

static esp_err_t wake_speak(led_strip_handle_t ring)
{
    size_t available = xStreamBufferBytesAvailable(s_wake_pcm);
    if (s_wake.speech_complete && available == 0) {
        vTaskDelay(pdMS_TO_TICKS(40));
        if (s_wake.speech_failed) {
            ESP_LOGW(TAG, "wake: the reply audio ended early");
        } else {
            ESP_LOGI(TAG, "wake: played reply (%u buffer refills)", s_wake.speech_refills);
#if CONFIG_AUDIOGADGET_USB_VOICE
            usb_voice_played(s_wake.first_audio_ms, s_wake.speech_refills);
#endif
        }
        return wake_resume_mic();
    }

    int16_t pcm[SAMPLE_RATE * 20 / 1000];
    if (!s_wake.speech_complete) {
        if (!s_wake.speech_refilling && available < sizeof(pcm)) {
            s_wake.speech_refilling = true;
            s_wake.speech_refills++;
        }
        if (s_wake.speech_refilling && available < WAKE_PCM_PREFILL) {
            s_wake.next_audio = xTaskGetTickCount();
            vTaskDelay(pdMS_TO_TICKS(5));
            return ESP_OK;
        }
    }
    s_wake.speech_refilling = false;
    vTaskDelayUntil(&s_wake.next_audio, pdMS_TO_TICKS(20));
    size_t bytes = xStreamBufferReceive(s_wake_pcm, pcm, sizeof(pcm), 0);
    ESP_RETURN_ON_FALSE(esp_codec_dev_write(s_codec, pcm, bytes) == ESP_CODEC_DEV_OK,
                        ESP_FAIL, TAG, "wake playback write");
#if CONFIG_AUDIOGADGET_USB_VOICE
    if (!s_wake.first_audio_ms) {
        for (size_t i = 0; i < bytes / sizeof(*pcm); i++) {
            if (abs(pcm[i]) > 100) {
                s_wake.first_audio_ms = pdTICKS_TO_MS(xTaskGetTickCount() - s_wake.question_end);
                break;
            }
        }
    }
#endif
    if (spectrum_push(pcm, bytes / sizeof(*pcm), SAMPLE_RATE, &s_wake.color)) {
        ESP_RETURN_ON_ERROR(show_sarah(ring, s_wake.color, false), TAG, "wake reply LEDs");
    }
    return ESP_OK;
}

static bool wake_send(wake_request_t request)
{
    s_wake_request = request;
    xStreamBufferReset(s_wake_pcm);
    atomic_store(&s_wake_cancelled, false);
#if CONFIG_AUDIOGADGET_USB_VOICE
    atomic_store(&s_confirming, request.provisional);
    atomic_store(&s_request_accepted, false);
    wake_audio_reset(&s_wake.pending_audio);
#endif
    s_wake.pending = xTaskCreate(wake_request_task, "wake_http", 8192, NULL, 3, NULL) == pdPASS;
    if (!s_wake.pending) {
        ESP_LOGW(TAG, "wake: could not start the request");
    }
    return s_wake.pending;
}

static esp_err_t wake_step(led_strip_handle_t ring)
{
    if (s_wake.speaking) {
        return wake_speak(ring);
    }
    TickType_t now = xTaskGetTickCount();
    if (s_wake.armed && now - s_wake.armed_at >= pdMS_TO_TICKS(WAKE_FOLLOWUP_MS)) {
        s_wake.armed = false;
    }
    int16_t frame[WAKE_FRAME_SAMPLES];
    size_t bytes_read = 0;
    ESP_RETURN_ON_ERROR(i2s_channel_read(s_rx, frame, sizeof(frame), &bytes_read, 100),
                        TAG, "wake mic read");
    ESP_RETURN_ON_FALSE(bytes_read == sizeof(frame), ESP_ERR_INVALID_SIZE, TAG, "wake mic frame");
    if (spectrum_push(frame, WAKE_FRAME_SAMPLES, REC_RATE, &s_wake.color)) {
        spectrum_rgb_t display = s_wake.color;
        bool accepting = !s_wake.pending;
#if CONFIG_AUDIOGADGET_USB_VOICE
        accepting = !atomic_load(&s_request_accepted) && !s_wake.button_wav;
#endif
        accepting = accepting && !s_wake.queued_utterance && !s_wake.button_wav &&
                    (int32_t)(now - s_wake.next_request) >= 0;
        if (s_wake.armed && accepting) {
            display.green += 24;
        }
        ESP_RETURN_ON_ERROR(show_sarah(ring, display, accepting), TAG, "wake mic LEDs");
    }

    int16_t *utterance = (int16_t *)(s_wake.wav + 44);
#if CONFIG_AUDIOGADGET_USB_VOICE
    if (s_wake.pending && atomic_load(&s_confirming) && s_wake.audio.used &&
        !s_wake.queued_utterance) {
        /* Only append beyond the prefix that the worker is transmitting.
           A new voiced frame cancels this preview and extends the question. */
        size_t last_voice = s_wake.audio.last_voice;
        bool ended = wake_audio_push(&s_wake.audio, frame, utterance);
        if (last_voice != s_wake.audio.last_voice) {
            s_wake.discard_reply = true;
            atomic_store(&s_wake_cancelled, true);
        }
        if (ended && s_wake.discard_reply) {
            s_wake.queued_utterance = true;
            s_wake.question_end = xTaskGetTickCount() - pdMS_TO_TICKS(s_wake.audio.end_silence_frames * 30);
        } else if (ended) {
            atomic_store(&s_confirming, false);
        }
        return ESP_OK;
    }
#endif
    if (s_wake.pending || (int32_t)(now - s_wake.next_request) < 0) {
#if CONFIG_AUDIOGADGET_USB_VOICE
        if (s_wake.pending && !atomic_load(&s_request_accepted)) {
            wake_audio_remember(&s_wake.pending_audio, frame);
        }
#endif
        return ESP_OK;
    }
    if (s_wake.button_wav) {
        if (!wake_send((wake_request_t){
                .length = s_wake.button_length,
                .button = true,
                .wav = s_wake.button_wav,
            })) {
            heap_caps_free(s_wake.button_wav);
        }
        s_wake.button_wav = NULL;
        return ESP_OK;
    }
    bool ended = s_wake.queued_utterance || wake_audio_push(&s_wake.audio, frame, utterance);
    bool provisional = false;
#if CONFIG_AUDIOGADGET_USB_VOICE
    /* Skip early previews of just the wake word or a short noise burst. */
    provisional = !ended && s_wake.audio.voiced_frames >= 4 &&
                  s_wake.audio.last_voice >= REC_RATE &&
                  s_wake.audio.used - s_wake.audio.last_voice == 3 * WAKE_FRAME_SAMPLES &&
                  s_wake.audio.used + 16 * WAKE_FRAME_SAMPLES < WAKE_MAX_SAMPLES;
#endif
    if (ended || provisional) {
        unsigned quiet_frames = provisional ? 3 : s_wake.audio.end_silence_frames;
        if (!s_wake.queued_utterance) {
            s_wake.question_end = xTaskGetTickCount() - pdMS_TO_TICKS(quiet_frames * 30);
        }
        s_wake.queued_utterance = false;
        if (!wake_send((wake_request_t){
            .length = wav_wrap(utterance, s_wake.audio.used * sizeof(*utterance), s_wake.wav),
            .followup = s_wake.armed,
            .provisional = provisional,
            .wav = s_wake.wav,
        })) {
            wake_audio_reset(&s_wake.audio);
        }
    }
    return ESP_OK;
}

static led_strip_handle_t init_led_ring(void)
{
    const led_strip_config_t ring_config = {
        .strip_gpio_num = LED_RING_GPIO,
        .max_leds = LED_RING_PIXELS,
        .led_model = LED_MODEL_WS2812,
        .color_component_format = LED_STRIP_COLOR_COMPONENT_FMT_RGB,
    };
    const led_strip_rmt_config_t rmt_config = {
        .resolution_hz = 10 * 1000 * 1000,
        .flags.with_dma = true,
    };
    led_strip_handle_t ring = NULL;
    esp_err_t err = led_strip_new_rmt_device(&ring_config, &rmt_config, &ring);
    if (err == ESP_OK) {
        err = led_strip_clear(ring);
    }
    if (err != ESP_OK) {
        ESP_LOGW(TAG, "LED ring initialization failed: %s", esp_err_to_name(err));
    }
    return ring;
}

/* Console controls: 'r' records a clip, 'l' toggles blue, 'v' toggles the
   spectrum, 's' reads the spectrum color and 'w' toggles Hey Sarah. */
static void serial_task(void *arg)
{
    led_strip_handle_t ring = arg;
    esp_err_t err;
    bool ring_on = false;
    bool visualizing = false;
    spectrum_rgb_t color = s_ring_off;
    int16_t samples[SPECTRUM_HOP];
    setvbuf(stdin, NULL, _IONBF, 0);
    while (true) {
        uint32_t notification = 0;
        xTaskNotifyWait(0, UINT32_MAX, &notification, 0);
        bool stop_requested = notification & SERIAL_STOP_AUDIO;
        int c = fgetc(stdin);
        if (c >= 'A' && c <= 'Z') {
            c += 'a' - 'A';
        }
        if (notification & SERIAL_START_WAKE) {
            c = 'w';
        }
#if CONFIG_AUDIOGADGET_USB_VOICE
        if (!s_wake.active && (stop_requested || c == 'r')) {
            if (start_wake(ring) != ESP_OK) {
                continue;
            }
        }
#endif
#if !CONFIG_AUDIOGADGET_DIRECT_REALTIME
        if (s_wake.active && (stop_requested || c == 'r')) {
            if (wake_record_button(ring, stop_requested) != ESP_OK && !s_wake.mic_open) {
                stop_wake(ring, ring_on);
            }
            continue;
        }
#endif
        if (s_wake.active && (stop_requested || c == 'w' || c == 'v' || c == 'l' || c == 'r')) {
            stop_wake(ring, ring_on);
            if (c == 'w') {
                continue;
            }
        }
        if (visualizing && (stop_requested || c == 'v' || c == 'l' || c == 'r' || c == 'w')) {
            stop_spectrum(ring, ring_on);
            visualizing = false;
            if (c == 'v') {
                continue;
            }
        }
#if CONFIG_AUDIOGADGET_DIRECT_REALTIME
        if (c == 'k') {
            provision_direct_key();
        } else if (c == 'r') {
#else
        if (c == 'r') {
#endif
            ESP_LOGI(TAG, "serial trigger: recording");
            capture_and_send(false);
#if !CONFIG_AUDIOGADGET_DIRECT_REALTIME
        } else if (stop_requested) {
            capture_and_send(true);
#endif
        } else if (c == 'l') {
            err = set_led_ring(ring, ring_on ? s_ring_off : s_ring_blue);
            if (err == ESP_OK) {
                ring_on = !ring_on;
                ESP_LOGI(TAG, "LED ring %s", ring_on ? "on" : "off");
            } else {
                ESP_LOGW(TAG, "LED ring update failed: %s", esp_err_to_name(err));
            }
        } else if (c == 'v' && !stop_requested) {
            visualizing = start_spectrum(ring) == ESP_OK;
            color = s_ring_off;
        } else if (c == 's' && s_wake.active) {
            ESP_LOGI(TAG, "wake spectrum %s RGB %u %u %u",
                     s_wake.mic_open ? "mic" : "reply",
                     s_wake.color.red, s_wake.color.green, s_wake.color.blue);
        } else if (c == 's' && visualizing) {
            ESP_LOGI(TAG, "spectrum RGB %u %u %u", color.red, color.green, color.blue);
        } else if (c == 'w' && !stop_requested) {
            ESP_ERROR_CHECK_WITHOUT_ABORT(start_wake(ring));
        }

        if (wake_finish_request() != ESP_OK) {
            stop_wake(ring, ring_on);
        }
        if (s_wake.active) {
            if (wake_step(ring) != ESP_OK) {
                stop_wake(ring, ring_on);
            }
        } else if (visualizing) {
            size_t bytes_read = 0;
            err = i2s_channel_read(s_rx, samples, sizeof(samples), &bytes_read, 100);
            if (err == ESP_OK && bytes_read != sizeof(samples)) {
                err = ESP_ERR_INVALID_SIZE;
            }
            if (err == ESP_OK && spectrum_push(samples, SPECTRUM_HOP, REC_RATE, &color)) {
                err = set_led_ring(ring, color);
            }
            if (err != ESP_OK) {
                ESP_LOGW(TAG, "spectrum stopped: %s", esp_err_to_name(err));
                stop_spectrum(ring, ring_on);
                visualizing = false;
            }
        } else if (c == EOF) {
            vTaskDelay(pdMS_TO_TICKS(20));
        }
    }
}

/* ------------------------------------------------------------------- wifi */

static void on_wifi_event(void *arg, esp_event_base_t base, int32_t id, void *data)
{
    if (base == WIFI_EVENT && id == WIFI_EVENT_STA_START) {
        esp_wifi_connect();
    } else if (base == WIFI_EVENT && id == WIFI_EVENT_STA_DISCONNECTED) {
        xEventGroupClearBits(s_wifi_events, WIFI_CONNECTED_BIT);
        ESP_LOGW(TAG, "wifi disconnected, retrying");
        esp_wifi_connect();
    } else if (base == IP_EVENT && id == IP_EVENT_STA_GOT_IP) {
        ip_event_got_ip_t *evt = (ip_event_got_ip_t *)data;
        ESP_LOGI(TAG, "got ip: " IPSTR, IP2STR(&evt->ip_info.ip));
        xEventGroupSetBits(s_wifi_events, WIFI_CONNECTED_BIT);
    }
}

static esp_err_t wifi_start(void)
{
    esp_err_t err = nvs_flash_init();
    if (err == ESP_ERR_NVS_NO_FREE_PAGES || err == ESP_ERR_NVS_NEW_VERSION_FOUND) {
        ESP_LOGW(TAG, "nvs needs erase (%s), retrying", esp_err_to_name(err));
        ESP_RETURN_ON_ERROR(nvs_flash_erase(), TAG, "nvs erase");
        err = nvs_flash_init();
    }
    ESP_RETURN_ON_ERROR(err, TAG, "nvs init");

    s_wifi_events = xEventGroupCreate();
    ESP_RETURN_ON_FALSE(s_wifi_events, ESP_ERR_NO_MEM, TAG, "event group");

    ESP_RETURN_ON_ERROR(esp_netif_init(), TAG, "netif init");
    ESP_RETURN_ON_ERROR(esp_event_loop_create_default(), TAG, "event loop");
    esp_netif_create_default_wifi_sta();

    wifi_init_config_t init_cfg = WIFI_INIT_CONFIG_DEFAULT();
    ESP_RETURN_ON_ERROR(esp_wifi_init(&init_cfg), TAG, "wifi init");

    ESP_RETURN_ON_ERROR(
        esp_event_handler_instance_register(WIFI_EVENT, ESP_EVENT_ANY_ID,
                                            &on_wifi_event, NULL, NULL),
        TAG, "wifi handler");
    ESP_RETURN_ON_ERROR(
        esp_event_handler_instance_register(IP_EVENT, IP_EVENT_STA_GOT_IP,
                                            &on_wifi_event, NULL, NULL),
        TAG, "ip handler");

    wifi_config_t sta = {0};
    snprintf((char *)sta.sta.ssid, sizeof(sta.sta.ssid), "%s", CONFIG_AUDIOGADGET_WIFI_SSID);
    snprintf((char *)sta.sta.password, sizeof(sta.sta.password), "%s",
             CONFIG_AUDIOGADGET_WIFI_PASSWORD);
    /* An empty password means an open network; demanding WPA2 would fail then. */
    sta.sta.threshold.authmode = CONFIG_AUDIOGADGET_WIFI_PASSWORD[0]
                                     ? WIFI_AUTH_WPA2_PSK
                                     : WIFI_AUTH_OPEN;

    ESP_RETURN_ON_ERROR(esp_wifi_set_mode(WIFI_MODE_STA), TAG, "wifi mode");
    ESP_RETURN_ON_ERROR(esp_wifi_set_config(WIFI_IF_STA, &sta), TAG, "wifi config");
    ESP_RETURN_ON_ERROR(esp_wifi_start(), TAG, "wifi start");

    ESP_LOGI(TAG, "connecting to '%s' (2.4 GHz only)", CONFIG_AUDIOGADGET_WIFI_SSID);

    /* Modem sleep naps the radio between DTIM beacons, so audio arrives in
       bursts 100-500 ms late and the I2S ring underruns. This is the single
       biggest cause of stuttering streams; disable it before streaming. */
    ESP_ERROR_CHECK(esp_wifi_set_ps(WIFI_PS_NONE));
    ESP_LOGI(TAG, "wifi power save disabled (WIFI_PS_NONE) for streaming");
    return ESP_OK;
}

/* ----------------------------------------------------------------- stream */

static char s_pcm[STREAM_BUF + 1]; /* +1 so an odd read leaves room to align */

static esp_err_t stream_run_once(void)
{
    char url[96];
    host_url(url, sizeof(url), "/stream", CONFIG_AUDIOGADGET_STREAM_URL);
    esp_http_client_config_t cfg = {
        .url = url,
        .timeout_ms = 10000,
        .buffer_size = 1024,
        .keep_alive_enable = true,
    };
    esp_http_client_handle_t http = esp_http_client_init(&cfg);
    ESP_RETURN_ON_FALSE(http, ESP_FAIL, TAG, "http init");

    if (CONFIG_AUDIOGADGET_STREAM_TOKEN[0]) {
        esp_http_client_set_header(http, "X-Token", CONFIG_AUDIOGADGET_STREAM_TOKEN);
    }

    esp_err_t err = esp_http_client_open(http, 0);
    if (err != ESP_OK) {
        ESP_LOGW(TAG, "connect failed: %s", esp_err_to_name(err));
        esp_http_client_cleanup(http);
        return err;
    }

    esp_http_client_fetch_headers(http);
    int status = esp_http_client_get_status_code(http);
    if (status != 200) {
        ESP_LOGW(TAG, "host said HTTP %d (check URL/token)", status);
        esp_http_client_close(http);
        esp_http_client_cleanup(http);
        return ESP_FAIL;
    }

    ESP_LOGI(TAG, "stream connected (%s)",
             esp_http_client_is_chunked_response(http) ? "chunked" : "fixed");

    int fill = 0;
    bool idle_logged = false;
    uint32_t played = 0;          /* bytes handed to the codec this connection */
    uint32_t next_report = 48000; /* every 1 s of 24 kHz mono s16 */
    while (true) {
        int room = STREAM_BUF - fill;
        int got = esp_http_client_read(http, s_pcm + fill, room);
        if (got < 0) {
            /* Nothing to read yet is NORMAL: the host only sends audio when it
               has something to say. Treating EAGAIN as fatal would tear the
               connection down every timeout_ms, i.e. constantly between tweets. */
            if (got == -ESP_ERR_HTTP_EAGAIN || got == -ESP_ERR_HTTP_READ_TIMEOUT) {
                if (!idle_logged) {
                    ESP_LOGD(TAG, "stream idle (no audio queued)");
                    idle_logged = true;
                }
                vTaskDelay(pdMS_TO_TICKS(20));
                continue;
            }
            ESP_LOGW(TAG, "read error %d, reconnecting", got);
            break;
        }
        if (got == 0) {
            if (esp_http_client_is_complete_data_received(http)) {
                ESP_LOGI(TAG, "host closed the stream, reconnecting");
                break;
            }
            vTaskDelay(pdMS_TO_TICKS(20));
            continue;
        }
        idle_logged = false;
        fill += got;

        /* Write whole 16-bit frames only; a split sample would swap L/R phase. */
        int even = fill & ~1;
        if (even > 0) {
            /* Keep draining the stream while the mic uses I2S. Preserve byte
               alignment across those discarded frames as well. */
            if (xSemaphoreTake(s_audio_lock, 0) == pdTRUE) {
                if (s_playback_ready) {
                    int rc = esp_codec_dev_write(s_codec, s_pcm, even);
                    if (rc == ESP_CODEC_DEV_OK) {
                        played += (uint32_t)even;
                    } else {
                        ESP_LOGE(TAG, "codec write failed: %d", rc);
                    }
                }
                xSemaphoreGive(s_audio_lock);
            }
            int leftover = fill - even;
            if (leftover) {
                s_pcm[0] = s_pcm[even];
            }
            fill = leftover;
            if (played >= next_report) {
                ESP_LOGI(TAG, "played %.1f s of audio", played / (2.0 * SAMPLE_RATE));
                next_report += 48000;
            }
        }
    }

    esp_http_client_close(http);
    esp_http_client_cleanup(http);
    return ESP_FAIL;
}

static void stream_task(void *arg)
{
    (void)arg;
    int backoff = RECONNECT_MIN_MS;
    int failures = 0;
    bool looked = false;
    while (true) {
        EventBits_t bits = xEventGroupGetBits(s_wifi_events);
        if (!(bits & WIFI_CONNECTED_BIT)) {
            vTaskDelay(pdMS_TO_TICKS(1000));
            continue;
        }
        /* Look the host up at start, and again whenever it stops answering:
           the Mac may have come back with a new address. */
        if (!looked || failures >= 2) {
            discover_host();
            looked = true;
        }
        if (stream_run_once() == ESP_OK) {
            backoff = RECONNECT_MIN_MS;
            failures = 0;
        } else {
            failures++;
            ESP_LOGW(TAG, "retrying in %d ms", backoff);
            vTaskDelay(pdMS_TO_TICKS(backoff));
            backoff = backoff * 2 > RECONNECT_MAX_MS ? RECONNECT_MAX_MS : backoff * 2;
        }
    }
}

/* -------------------------------------------------------------------- app */

#if CONFIG_AUDIOGADGET_TONE
static void play(int seconds, bool silent)
{
    int16_t buf[CHUNK_FRAMES];
    const int chunks = (SAMPLE_RATE * seconds) / CHUNK_FRAMES;
    double phase = 0.0;

    for (int c = 0; c < chunks; c++) {
        if (silent) {
            memset(buf, 0, sizeof(buf));
        } else {
            make_sine(buf, CHUNK_FRAMES, &phase, c == 0, c == chunks - 1);
        }
        if (esp_codec_dev_write(s_codec, buf, sizeof(buf)) < 0) {
            ESP_LOGE(TAG, "write failed");
            return;
        }
    }
}
#endif

void app_main(void)
{
#if CONFIG_AUDIOGADGET_AUTORECORD
    ESP_LOGI(TAG, "audiogadget M5 — ES7210 capture self-test");
    ESP_ERROR_CHECK(mic_init());
#elif CONFIG_AUDIOGADGET_TONE
    ESP_LOGI(TAG, "audiogadget E1 — %d Hz tone at -12 dBFS", (int)TONE_HZ);
    ESP_ERROR_CHECK(audio_out_init());
#else
    ESP_LOGI(TAG, "AudioGadget starting");
    ESP_ERROR_CHECK(audio_out_init());
    if (mic_init() != ESP_OK) {
        ESP_LOGW(TAG, "microphone unavailable; playback still works");
    }
    s_playback_ready = true;
    s_audio_lock = xSemaphoreCreateMutex();
    ESP_ERROR_CHECK(s_audio_lock ? ESP_OK : ESP_ERR_NO_MEM);
    led_strip_handle_t ring = init_led_ring();
#if CONFIG_AUDIOGADGET_XDIS_ALERT
    s_ring_lock = xSemaphoreCreateMutexStatic(&s_ring_lock_storage);
#endif
#if !CONFIG_AUDIOGADGET_WIFI_CALL
    ESP_ERROR_CHECK(xTaskCreate(serial_task, "serial", 6144, ring, 3, &s_serial_task)
                    == pdPASS ? ESP_OK : ESP_ERR_NO_MEM);
    ESP_LOGI(TAG, "Console: 'w' toggles Sarah, 'v' toggles spectrum, 'l' toggles blue");
#endif
#endif

#if CONFIG_AUDIOGADGET_TONE && !CONFIG_AUDIOGADGET_AUTORECORD
    ESP_LOGI(TAG, "audio chain up. tone 2s / silence 2s, looping.");
    while (true) {
        play(2, false);
        play(2, true);
    }
#else
#if CONFIG_AUDIOGADGET_USB_VOICE
    ESP_ERROR_CHECK(usb_voice_init());
    memory_card_start(s_bus);
#else
    if (CONFIG_AUDIOGADGET_WIFI_SSID[0] == '\0') {
        ESP_LOGE(TAG, "no Wi-Fi SSID configured.");
        ESP_LOGE(TAG, "run: cd firmware && idf.py menuconfig -> audiogadget");
        while (true) {
            vTaskDelay(pdMS_TO_TICKS(5000));
        }
    }

    ESP_ERROR_CHECK(wifi_start());
    EventBits_t bits = xEventGroupWaitBits(s_wifi_events, WIFI_CONNECTED_BIT, pdFALSE,
                                           pdTRUE, pdMS_TO_TICKS(20000));
    if (!(bits & WIFI_CONNECTED_BIT)) {
        ESP_LOGW(TAG, "no IP after 20 s");
    }
#endif

#if CONFIG_AUDIOGADGET_WIFI_CALL
    ESP_ERROR_CHECK(xTaskCreatePinnedToCore(call_task, "wifi_call", 16384, ring, 4, NULL, 1)
                    == pdPASS ? ESP_OK : ESP_ERR_NO_MEM);
#elif CONFIG_AUDIOGADGET_DIRECT_REALTIME
    direct_start();
#endif

#if CONFIG_AUDIOGADGET_AUTORECORD
    capture_selftest();
    while (true) {
        vTaskDelay(pdMS_TO_TICKS(10000));
    }
#else
    xTaskCreate(button_task, "button",
#if CONFIG_AUDIOGADGET_DIRECT_REALTIME
                12288,
#else
                4096,
#endif
                NULL, 4, NULL);

#if !CONFIG_AUDIOGADGET_USB_VOICE && !CONFIG_AUDIOGADGET_DIRECT_REALTIME
    ESP_ERROR_CHECK(xTaskCreate(stream_task, "stream", 6144, NULL, 5, NULL) == pdPASS
                    ? ESP_OK : ESP_ERR_NO_MEM);
#endif
#if CONFIG_AUDIOGADGET_XDIS_ALERT
    if (ring && xTaskCreate(xdis_alert_task, "xdis_led", 8192, ring, 2, NULL) != pdPASS) {
        ESP_LOGW(TAG, "could not start the XDIS ring alert task");
    }
#endif
#if CONFIG_AUDIOGADGET_WAKE_ON_BOOT && !CONFIG_AUDIOGADGET_WIFI_CALL
    xTaskNotify(s_serial_task, SERIAL_START_WAKE, eSetBits);
#endif
    while (true) {
        vTaskDelay(pdMS_TO_TICKS(10000));
        ESP_LOGI(TAG, "alive: heap %u bytes",
                 (unsigned)esp_get_free_heap_size());
    }
#endif
#endif
}
