# audiogadget — common commands.
# IDF lives outside the repo; override with: make firmware IDF_EXPORT=/path/to/export.sh

IDF_EXPORT ?= $(HOME)/esp/esp-idf/export.sh
PORT       ?= /dev/cu.usbmodem101
BAUD       ?= 921600
PY         ?= .venv/bin/python
BACKUP     ?= factory_backup_16MB.bin

.PHONY: help host-wav host-stream wake firmware firmware-flash flash monitor backup backup-verify restore

help:
	@echo "host-wav       render a phrase to WAV locally (no gadget needed)"
	@echo "host-stream    stream a phrase to the gadget over Wi-Fi"
	@echo "wake           run the Sarah host service"
	@echo "firmware       build the ESP32 firmware (E1 tone test)"
	@echo "flash          build + flash, showing esptool's progress bar"
	@echo "firmware-flash build, flash and monitor"
	@echo "monitor        attach to the serial console"
	@echo "backup         re-read 16 MB of flash into $(BACKUP)"
	@echo "backup-verify  structurally verify $(BACKUP)"
	@echo "restore        write $(BACKUP) back to the board"

host-wav:
	$(PY) host/main.py --wav /tmp/ag.wav "Polymarket moved five points on the shutdown market"

host-stream:
	$(PY) host/main.py "Kalshi shows sixty two percent on the resolution market"

wake:
	$(PY) -u host/main.py --wake

firmware:
	. $(IDF_EXPORT) && cd firmware && idf.py build

# No monitor attached: leaves the terminal showing esptool's progress bar only.
flash:
	. $(IDF_EXPORT) && cd firmware && idf.py -p $(PORT) -b $(BAUD) flash

firmware-flash:
	. $(IDF_EXPORT) && cd firmware && idf.py -p $(PORT) -b $(BAUD) flash monitor

monitor:
	. $(IDF_EXPORT) && cd firmware && idf.py -p $(PORT) monitor

backup:
	.venv/bin/esptool.py -b $(BAUD) --port $(PORT) read_flash 0 0x1000000 $(BACKUP)

backup-verify:
	$(PY) tools/verify_backup.py $(BACKUP)

# Point of no return: overwrites the whole flash, including the factory firmware.
restore:
	.venv/bin/esptool.py -b $(BAUD) --port $(PORT) write_flash 0x0 $(BACKUP)
