cmake_minimum_required(VERSION 3.16)

set(locations outside room downstairs)
list(FIND locations "${SENSOR_LOCATION}" location_index)
if(location_index EQUAL -1)
    message(FATAL_ERROR "Pass -D SENSOR_LOCATION=outside, room, or downstairs to idf.py")
endif()
math(EXPR SENSOR_LOCATION_ID "${location_index} + 1")
set(SDKCONFIG "${CMAKE_BINARY_DIR}/sdkconfig")

include($ENV{IDF_PATH}/tools/cmake/project.cmake)
project(temperature_sensor)
