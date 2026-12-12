idf_component_register(SRCS "main.c" REQUIRES bt esp_hw_support nvs_flash)
target_compile_definitions(${COMPONENT_LIB} PRIVATE
    SENSOR_LOCATION="${SENSOR_LOCATION}"
    SENSOR_LOCATION_ID=${SENSOR_LOCATION_ID}
)
