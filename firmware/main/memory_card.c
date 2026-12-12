#include "sdkconfig.h"
#if CONFIG_AUDIOGADGET_USB_VOICE
#include <stdatomic.h>
#include <errno.h>
#include <stdio.h>
#include <string.h>
#include <sys/stat.h>
#include <unistd.h>
#include "driver/sdmmc_host.h"
#include "esp_vfs_fat.h"
#include "esp_log.h"
#include "freertos/FreeRTOS.h"
#include "freertos/task.h"
#include "memory_card.h"

static atomic_bool ready;
static i2c_master_bus_handle_t i2c_bus;
static const char *TAG = "memory_card";
/* This firmware uses FAT's 8.3 names. Split the ID across directories so
   the full idempotency key survives on cards without long filename support. */
#define MEMORY_DIRECTORY "/sdcard/SARAH"
#define MEMORY_RECORD_LIMIT (16 * 1024)

bool memory_card_ready(void)
{
    return atomic_load(&ready);
}

static bool valid_id(const char *id)
{
    if (!id || strlen(id) != 32) return false;
    for (size_t i = 0; i < 32; i++) {
        if (!((id[i] >= '0' && id[i] <= '9') ||
              (id[i] >= 'a' && id[i] <= 'f'))) return false;
    }
    return true;
}

static void record_path(char *path, size_t size, const char *id, const char *extension)
{
    snprintf(path, size, MEMORY_DIRECTORY "/%.8s/%.8s/%.8s/%.8s.%s",
             id, id + 8, id + 16, id + 24, extension);
}

static bool create_record_directories(const char *id)
{
    char path[96];
    if (mkdir(MEMORY_DIRECTORY, 0700) != 0 && errno != EEXIST) return false;
    snprintf(path, sizeof(path), MEMORY_DIRECTORY "/%.8s", id);
    if (mkdir(path, 0700) != 0 && errno != EEXIST) return false;
    snprintf(path, sizeof(path), MEMORY_DIRECTORY "/%.8s/%.8s", id, id + 8);
    if (mkdir(path, 0700) != 0 && errno != EEXIST) return false;
    snprintf(path, sizeof(path), MEMORY_DIRECTORY "/%.8s/%.8s/%.8s", id, id + 8, id + 16);
    return mkdir(path, 0700) == 0 || errno == EEXIST;
}

esp_err_t memory_card_get(const char *id, size_t offset, void *data,
                          size_t capacity, size_t *read_bytes)
{
    if (!valid_id(id) || !data || !read_bytes || offset > MEMORY_RECORD_LIMIT ||
        capacity > MEMORY_RECORD_LIMIT) return ESP_ERR_INVALID_ARG;
    if (!memory_card_ready()) return ESP_ERR_INVALID_STATE;
    char path[96];
    record_path(path, sizeof(path), id, "JSN");
    FILE *file = fopen(path, "rb");
    if (!file) return errno == ENOENT ? ESP_ERR_NOT_FOUND : ESP_FAIL;
    esp_err_t err = ESP_OK;
    if (fseek(file, offset, SEEK_SET) != 0) {
        err = ESP_FAIL;
    } else {
        *read_bytes = fread(data, 1, capacity, file);
        if (ferror(file)) err = ESP_FAIL;
    }
    if (fclose(file) != 0) err = ESP_FAIL;
    return err;
}

esp_err_t memory_card_put(const char *id, const void *data, size_t length)
{
    if (!valid_id(id) || !data || !length || length > MEMORY_RECORD_LIMIT) {
        return ESP_ERR_INVALID_ARG;
    }
    if (!memory_card_ready()) return ESP_ERR_INVALID_STATE;
    if (!create_record_directories(id)) return ESP_FAIL;
    char path[96], temporary[96];
    record_path(path, sizeof(path), id, "JSN");
    record_path(temporary, sizeof(temporary), id, "TMP");

    /* A retry may arrive after a successful write whose acknowledgement was
       lost. Existing IDs are immutable and must contain the exact bytes. */
    FILE *existing = fopen(path, "rb");
    if (existing) {
        const unsigned char *expected = data;
        size_t position = 0;
        unsigned char block[256];
        bool matches = true;
        size_t count;
        while ((count = fread(block, 1, sizeof(block), existing)) > 0) {
            if (count > length - position || memcmp(expected + position, block, count)) {
                matches = false;
                break;
            }
            position += count;
        }
        bool read_failed = ferror(existing);
        if (fclose(existing) != 0 || read_failed) return ESP_FAIL;
        return matches && position == length ? ESP_OK : ESP_ERR_INVALID_STATE;
    }
    if (errno != ENOENT) return ESP_FAIL;
    FILE *file = fopen(temporary, "wb");
    if (!file) return ESP_FAIL;
    bool written = fwrite(data, 1, length, file) == length && fflush(file) == 0 &&
                   fsync(fileno(file)) == 0;
    if (fclose(file) != 0) written = false;
    if (!written || rename(temporary, path) != 0) {
        return ESP_FAIL;
    }
    return ESP_OK;
}

typedef struct {
    uint32_t sequence;
    char id[33];
} memory_head_t;

static uint32_t head_checksum(uint32_t sequence, const char *id)
{
    uint32_t value = 2166136261u;
    for (unsigned shift = 0; shift < 32; shift += 8) {
        value = (value ^ ((sequence >> shift) & 0xff)) * 16777619u;
    }
    for (size_t i = 0; i < 32; i++) value = (value ^ (uint8_t)id[i]) * 16777619u;
    return value;
}

static esp_err_t read_head_slot(unsigned slot, memory_head_t *head)
{
    char path[128];
    snprintf(path, sizeof(path), MEMORY_DIRECTORY "/HEAD%u.DAT", slot);
    FILE *file = fopen(path, "rb");
    if (!file) return errno == ENOENT ? ESP_ERR_NOT_FOUND : ESP_FAIL;
    char line[64];
    bool got = fgets(line, sizeof(line), file) != NULL;
    int trailing = fgetc(file);
    bool io_failed = ferror(file);
    if (fclose(file) != 0 || io_failed) return ESP_FAIL;
    unsigned sequence, checksum;
    char id[33];
    int consumed = 0;
    if (!got || trailing != EOF ||
        sscanf(line, "%8x %32[0-9a-f] %8x%n", &sequence, id, &checksum, &consumed) != 3 ||
        strcmp(line + consumed, "\n") || !sequence || !valid_id(id) ||
        checksum != head_checksum(sequence, id)) {
        return ESP_ERR_INVALID_RESPONSE;
    }
    head->sequence = sequence;
    memcpy(head->id, id, sizeof(head->id));
    return ESP_OK;
}

static esp_err_t current_head(memory_head_t *head)
{
    memory_head_t copies[2] = {0};
    esp_err_t first = read_head_slot(0, &copies[0]);
    esp_err_t second = read_head_slot(1, &copies[1]);
    if (first == ESP_FAIL || second == ESP_FAIL) return ESP_FAIL;
    if (first == ESP_ERR_NOT_FOUND && second == ESP_ERR_NOT_FOUND) {
        memset(head, 0, sizeof(*head));
        return ESP_OK;
    }
    if (first != ESP_OK && second != ESP_OK) return ESP_ERR_INVALID_RESPONSE;
    if (first == ESP_OK && second == ESP_OK &&
        copies[0].sequence == copies[1].sequence && strcmp(copies[0].id, copies[1].id)) {
        return ESP_ERR_INVALID_RESPONSE;
    }
    *head = first == ESP_OK && (second != ESP_OK || copies[0].sequence >= copies[1].sequence)
            ? copies[0] : copies[1];
    return ESP_OK;
}

esp_err_t memory_card_head(char id[33])
{
    if (!id) return ESP_ERR_INVALID_ARG;
    if (!memory_card_ready()) return ESP_ERR_INVALID_STATE;
    memory_head_t head;
    esp_err_t err = current_head(&head);
    if (err == ESP_OK) memcpy(id, head.id, sizeof(head.id));
    return err;
}

esp_err_t memory_card_advance(const char *expected, const char *next)
{
    if (!expected || (expected[0] && !valid_id(expected)) || !valid_id(next)) {
        return ESP_ERR_INVALID_ARG;
    }
    if (!memory_card_ready()) return ESP_ERR_INVALID_STATE;
    memory_head_t head;
    esp_err_t err = current_head(&head);
    if (err != ESP_OK) return err;
    if (!strcmp(head.id, next)) return ESP_OK;
    if (strcmp(head.id, expected) || head.sequence == UINT32_MAX) return ESP_ERR_INVALID_STATE;
    char path[96];
    record_path(path, sizeof(path), next, "JSN");
    struct stat info;
    if (stat(path, &info) != 0) return errno == ENOENT ? ESP_ERR_NOT_FOUND : ESP_FAIL;
    if (!S_ISREG(info.st_mode) || !info.st_size || info.st_size > MEMORY_RECORD_LIMIT) return ESP_FAIL;
    uint32_t sequence = head.sequence + 1;
    snprintf(path, sizeof(path), MEMORY_DIRECTORY "/HEAD%u.DAT", (unsigned)(sequence % 2));
    FILE *file = fopen(path, "wb");
    if (!file) return ESP_FAIL;
    bool written = fprintf(file, "%08x %s %08x\n", (unsigned)sequence, next,
                           (unsigned)head_checksum(sequence, next)) > 0 &&
                   fflush(file) == 0 && fsync(fileno(file)) == 0;
    if (fclose(file) != 0) written = false;
    return written ? ESP_OK : ESP_FAIL;
}

static esp_err_t enable_sd_select(void)
{
    i2c_device_config_t config = {
        .dev_addr_length = I2C_ADDR_BIT_LEN_7,
        .device_address = 0x20,
        .scl_speed_hz = 100000,
    };
    i2c_master_dev_handle_t device;
    esp_err_t err = i2c_master_bus_add_device(i2c_bus, &config, &device);
    if (err != ESP_OK) return err;
    uint8_t reg = 0x02, value;
    err = i2c_master_transmit_receive(device, &reg, 1, &value, 1, 100);
    if (err == ESP_OK) {
        uint8_t write[] = {reg, value | (1 << 3)};
        err = i2c_master_transmit(device, write, sizeof(write), 100);
    }
    if (err == ESP_OK) {
        reg = 0x06;
        err = i2c_master_transmit_receive(device, &reg, 1, &value, 1, 100);
        if (err == ESP_OK) {
            uint8_t write[] = {reg, value & ~(1 << 3)};
            err = i2c_master_transmit(device, write, sizeof(write), 100);
        }
    }
    i2c_master_bus_rm_device(device);
    return err;
}

static void card_task(void *arg)
{
    (void)arg;
    esp_err_t err = enable_sd_select();
    if (err == ESP_OK) {
        sdmmc_host_t host = SDMMC_HOST_DEFAULT();
        host.max_freq_khz = SDMMC_FREQ_DEFAULT;
        sdmmc_slot_config_t slot = SDMMC_SLOT_CONFIG_DEFAULT();
        slot.width = 1;
        slot.clk = GPIO_NUM_40;
        slot.cmd = GPIO_NUM_42;
        slot.d0 = GPIO_NUM_41;
        slot.flags |= SDMMC_SLOT_FLAG_INTERNAL_PULLUP;
        esp_vfs_fat_sdmmc_mount_config_t mount = {
            .format_if_mount_failed = false,
            .max_files = 4,
        };
        sdmmc_card_t *card = NULL;
        err = esp_vfs_fat_sdmmc_mount("/sdcard", &host, &slot, &mount, &card);
    }
    atomic_store(&ready, err == ESP_OK);
    ESP_LOGI(TAG, "SD card mount: %s", esp_err_to_name(err));
    vTaskDelete(NULL);
}

void memory_card_start(i2c_master_bus_handle_t bus)
{
    i2c_bus = bus;
    if (xTaskCreate(card_task, "memory_card", 6144, NULL, 2, NULL) != pdPASS) {
        ESP_LOGE(TAG, "could not start card detection");
    }
}
#endif
