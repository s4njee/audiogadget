#include <inttypes.h>
#include <stdint.h>

#include "ds18b20.h"
#include "esp_log.h"
#include "esp_random.h"
#include "freertos/FreeRTOS.h"
#include "freertos/event_groups.h"
#include "freertos/task.h"
#include "host/ble_gap.h"
#include "host/ble_hs.h"
#include "nimble/nimble_port.h"
#include "nimble/nimble_port_freertos.h"
#include "nvs_flash.h"
#include "onewire_bus.h"

#define PROBE_GPIO 27
#define SAMPLE_PERIOD_MS 60000
#define PROBE_RETRY_MS 5000
#define BLE_READY BIT0

static const char *TAG = "temperature";
static EventGroupHandle_t ble_state;
static uint8_t address_type;

/* Service UUID 3e8054be-87ed-429c-8133-1a1d422e3c11, in BLE byte order.
   The UUID and the ten-byte payload fit in one legacy advertising packet. */
static uint8_t service_data[26] = {
    0x11, 0x3c, 0x2e, 0x42, 0x1d, 0x1a, 0x33, 0x81,
    0x9c, 0x42, 0xed, 0x87, 0xbe, 0x54, 0x80, 0x3e,
    1, SENSOR_LOCATION_ID,
};

static void on_reset(int reason)
{
    xEventGroupClearBits(ble_state, BLE_READY);
    ESP_LOGW(TAG, "BLE host reset (%d)", reason);
}

static void on_sync(void)
{
    int rc = ble_hs_id_infer_auto(0, &address_type);
    if (rc == 0) {
        xEventGroupSetBits(ble_state, BLE_READY);
    } else {
        ESP_LOGE(TAG, "BLE address unavailable (%d)", rc);
    }
}

static void ble_host_task(void *arg)
{
    (void)arg;
    nimble_port_run();
    nimble_port_freertos_deinit();
}

static int advertise(uint32_t boot_id, uint16_t sequence, int16_t temperature_raw)
{
    int rc = ble_gap_adv_stop();
    if (rc != 0 && rc != BLE_HS_EALREADY) {
        return rc;
    }

    /* Version, location, boot ID, sequence and temperature in 1/16 °C. */
    for (int i = 0; i < 4; i++) {
        service_data[18 + i] = (uint8_t)(boot_id >> (8 * i));
    }
    service_data[22] = (uint8_t)sequence;
    service_data[23] = (uint8_t)(sequence >> 8);
    service_data[24] = (uint8_t)temperature_raw;
    service_data[25] = (uint8_t)((uint16_t)temperature_raw >> 8);

    const struct ble_hs_adv_fields fields = {
        .flags = BLE_HS_ADV_F_DISC_GEN | BLE_HS_ADV_F_BREDR_UNSUP,
        .svc_data_uuid128 = service_data,
        .svc_data_uuid128_len = sizeof(service_data),
    };
    rc = ble_gap_adv_set_fields(&fields);
    if (rc != 0) {
        return rc;
    }
    const struct ble_gap_adv_params params = {
        .conn_mode = BLE_GAP_CONN_MODE_NON,
        .disc_mode = BLE_GAP_DISC_MODE_GEN,
        .itvl_min = 1600,  /* 1.0 s in 0.625 ms units */
        .itvl_max = 2000,
    };
    return ble_gap_adv_start(address_type, NULL, BLE_HS_FOREVER, &params, NULL, NULL);
}

void app_main(void)
{
    ESP_ERROR_CHECK(nvs_flash_init());
    ble_state = xEventGroupCreate();
    ESP_ERROR_CHECK(ble_state ? ESP_OK : ESP_ERR_NO_MEM);
    ESP_ERROR_CHECK(nimble_port_init());
    ble_hs_cfg.reset_cb = on_reset;
    ble_hs_cfg.sync_cb = on_sync;
    nimble_port_freertos_init(ble_host_task);

    onewire_bus_handle_t bus;
    const onewire_bus_config_t bus_config = { .bus_gpio_num = PROBE_GPIO };
    const onewire_bus_rmt_config_t rmt_config = { .max_rx_bytes = 10 };
    ESP_ERROR_CHECK(onewire_new_bus_rmt(&bus_config, &rmt_config, &bus));
    const ds18b20_config_t probe_config = {0};
    ds18b20_device_handle_t probe;
    ESP_ERROR_CHECK(ds18b20_new_device_from_bus(bus, &probe_config, &probe));

    ESP_LOGI(TAG, "%s sensor, DS18B20 on GPIO%d", SENSOR_LOCATION, PROBE_GPIO);
    uint32_t boot_id = 0;
    uint16_t sequence = 0;
    while (true) {
        xEventGroupWaitBits(ble_state, BLE_READY, pdFALSE, pdTRUE, portMAX_DELAY);
        TickType_t started_at = xTaskGetTickCount();
        float temperature = 0;
        esp_err_t err = ds18b20_trigger_temperature_conversion(probe);
        if (err == ESP_OK) {
            err = ds18b20_get_temperature(probe, &temperature);
        }
        if (err != ESP_OK || temperature < -55.0f || temperature > 125.0f) {
            ble_gap_adv_stop();
            ESP_LOGW(TAG, "probe read failed (%s), check the sensor and pull-up", esp_err_to_name(err));
            vTaskDelay(pdMS_TO_TICKS(PROBE_RETRY_MS));
            continue;
        }

        if (sequence == 0) {
            boot_id = esp_random();
        }
        int rc = advertise(boot_id, sequence, (int16_t)(temperature * 16.0f));
        if (rc != 0) {
            ESP_LOGW(TAG, "could not advertise reading (%d)", rc);
            vTaskDelay(pdMS_TO_TICKS(PROBE_RETRY_MS));
            continue;
        }
        ESP_LOGI(TAG, "%s %.2f °C, batch %08" PRIx32 " reading %u",
                 SENSOR_LOCATION, temperature, boot_id, (unsigned)sequence);
        sequence++;
        vTaskDelayUntil(&started_at, pdMS_TO_TICKS(SAMPLE_PERIOD_MS));
    }
}
