# Three-room temperature monitor

Each ESP32 reads one DS18B20 once a minute and broadcasts its latest reading
over Bluetooth Low Energy. The Raspberry Pi at `temperature-pi.local` receives the
broadcasts and records them in local PostgreSQL. The Pi timestamps each reading
on arrival and stores it once even if it hears the same broadcast several times.

| Flash profile | Place the probe |
|---|---|
| `outside` | Outdoors, in shade with airflow |
| `room` | Your room, away from vents and direct sun |
| `downstairs` | Downstairs, away from heat sources |

## Wire each probe

| DS18B20 | ESP32 dev board |
|---|---|
| VDD | `3V3` |
| GND | `GND` |
| DQ (data) | `GPIO27` |

Add one **4.7 kΩ resistor** from `GPIO27` to `3V3` on each board. Confirm the
probe's pinout or wire colors with its supplier. For outdoors, use a waterproof
probe and keep the ESP32 and USB power connection dry. [DS18B20 datasheet](https://www.analog.com/media/en/technical-documentation/data-sheets/ds18b20.pdf)

## Install the Pi collector

From this directory on the Mac, copy the collector and run its installer.

```sh
scp -r pi temperature-pi.local:~/temperature-monitor-pi
ssh -t temperature-pi.local 'sudo bash ~/temperature-monitor-pi/install.sh'
```

The installer enables Bluetooth and PostgreSQL, creates the `temperature_monitor`
database, and starts a `temperature-monitor` service. The service connects over
the Pi's local PostgreSQL socket using its own system account. The three ESP32s
only broadcast readings, so they need neither Wi-Fi nor database credentials.

## Flash the sensors

Connect and label one ESP32 at a time. From this directory, load ESP-IDF and
build and flash the matching profile. Replace `/dev/cu.usbserial-XXXX` with the
USB port of the sensor board. These builds target the original ESP32 dev boards.

```sh
source ~/esp/esp-idf/export.sh
cd sensor
idf.py -B build/outside -D IDF_TARGET=esp32 -D SENSOR_LOCATION=outside \
  -p /dev/cu.usbserial-XXXX flash monitor
```

Repeat for `room` and `downstairs`, changing both the build directory and
`SENSOR_LOCATION`. Exit the serial monitor with `Ctrl-]`. The monitor prints the
location and the latest temperature. A probe error prompts a retry after five
seconds.

## Check the readings

```sh
ssh temperature-pi.local 'sudo journalctl -u temperature-monitor -n 30 --no-pager'
ssh temperature-pi.local "sudo -u postgres psql -d temperature_monitor -c 'SELECT * FROM latest_temperatures;'"
```

The view shows all three locations in Celsius and Fahrenheit. A blank reading
means the Pi has yet to hear from that sensor. Check `age` to see whether each
sensor is still in Bluetooth range after you move it. For historical readings,
query `temperature_readings` by `location` and `received_at`.
