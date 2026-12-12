idf_component_register(
    SRCS "main.c" "spectrum.c" "wake_audio.c" "realtime_direct.c" "usb_voice.c" "memory_card.c" "memory_rpc.c"
    INCLUDE_DIRS "."
    REQUIRES
        esp_driver_i2s
        esp_driver_i2c
        esp_driver_gpio
        esp_driver_usb_serial_jtag
        fatfs
        sdmmc
        esp_driver_sdmmc
        esp_http_client
        esp_netif
        esp_wifi
        esp_event
        nvs_flash
        mdns
        esp_websocket_client
        json
        mbedtls
    PRIV_REQUIRES http_parser
)

idf_component_optional_requires(PRIVATE call_commands)
