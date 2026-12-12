# AudioGadget firmware

See the [USB quick start](../README.md#quick-start) for the voice build.

## Board

Waveshare **ESP32-S3-AUDIO-Board** (ESP32-S3R8, 16 MB flash, 8 MB PSRAM),
ES8311 DAC + ES7210 ADC. The speaker amp is enabled through TCA9555 I/O expander
pin EXIO8 (I2C 0x20); the firmware sets it at boot. Without that, a power-cycled
board is silent even though playback "works".

| Signal | GPIO |
|---|---|
| I2C SCL / SDA | 10 / 11 |
| I2S MCLK | 12 |
| I2S BCLK | 13 |
| I2S LRCK / WS | 14 |
| I2S DOUT → ES8311 | 16 |

## Finding the host

The board looks the Mac up over Bonjour (`_audiogadget._tcp`, announced by
`host/main.py` via `dns-sd`), so a new DHCP address for the Mac needs no reflash.
It looks again whenever the host stops answering. The flashed
`AUDIOGADGET_STREAM_URL` is only the fallback. mDNS doesn't cross routers: the
Mac must be on the same Wi-Fi network as the board.

## Build and flash

```sh
. ~/esp/esp-idf/export.sh          # once per shell
cd firmware
idf.py set-target esp32s3          # first time only
idf.py build
idf.py -p /dev/cu.usbmodem101 flash monitor
```

Exit the monitor with `Ctrl-]`.

The console is on the native USB-Serial/JTAG port, so no UART adapter is needed.

## Live microphone spectrum

In normal firmware, press `v` in the USB serial monitor to start or stop the
spectrum display. The RGB ring mixes red for bass, green for mids, and blue for
treble. Press `s` while it runs to read the current RGB values. The mic samples
overwrite a 32 ms buffer in RAM. Playback pauses in this mode because the mic
and speaker share the I2S clock. Pressing BOOT exits the visualizer and starts
push-to-talk. The `l` key exits the visualizer and toggles the steady blue light.

## Sarah voice assistant

Set `AUDIOGADGET_WAKE_TOKEN` in the host `.env` and the same value under
**audiogadget → Hey Sarah shared token** in `idf.py menuconfig`. The host also
uses `OPENAI_API_KEY`, `whisper-cli`, and `models/ggml-base.en.bin`. The
default voice is Sarah from ElevenLabs Flash through the project's OpenRouter
setup. Sarah answers in a warm, conversational style at a slightly relaxed
pace. Run `make wake`
on the same LAN as the board. Press `w` in the USB monitor to toggle wake mode,
or enable **Listen for Hey Sarah after joining Wi-Fi** to start at boot.

All seven LEDs visualize the microphone while listening or waiting for a reply,
and the speaker audio during the reply. Say “Sarah” and your question in
one breath, or wait for the ring to tint green after the wake phrase and then
ask. Candidate utterances go to the Mac for local Whisper
transcription. The host sends only the question text to OpenAI and caps the
spoken reply at 100 words. `v` switches to the spectrum display without wake
detection. Wake mode pauses the microphone while the speaker plays a reply.

### Realtime voice experiment

Install `host/requirements-realtime.txt`, then run
`.venv/bin/python -u host/main.py --wake --wake-realtime` to use
OpenAI Realtime for general questions. The wake word and TV commands are
still recognized locally. Addressed question audio is sent to OpenAI and
the spoken response uses the OpenAI voice `marin`. TV command replies use
the configured text-to-speech voice. Use `--realtime-model` and
`--realtime-voice` to select a different supported model or voice.
If a Realtime request fails before speech starts, Sarah uses the normal
answer and voice pipeline.

### Samsung antenna TV

Install the TV remote dependency with
`.venv/bin/python -m pip install -r host/requirements-tv.txt`. Add
`AUDIOGADGET_TV_HOST` and `AUDIOGADGET_TV_MAC` for the TV's IP and MAC address
to `.env`. On the TV, enable **IP Remote** and **Power On with Mobile**.
With the TV on, run `.venv/bin/python host/samsung_tv.py` from the project
directory and allow **AudioGadget** when prompted. Restart the wake host.

Say “Sarah, toggle TV,” “Sarah, TV on,” or
“Sarah, TV off” to press the TV's power button once. These power
phrases toggle the current state. If the remote is offline, Sarah sends a
Wake-on-LAN request instead and reports that the remote was offline.

Say “Sarah, switch to HDMI” to send the TV's HDMI input button, or
“Sarah, channel up” or “Sarah, switch to channel 7 point 1” to control
the digital tuner. If the Mac and TV are on different subnets, set
`AUDIOGADGET_TV_WAKE_VIA` to an SSH host on the TV's network and
`AUDIOGADGET_TV_BROADCAST` to that network's broadcast address. The host
needs Python 3 and noninteractive SSH access.

## XDIS fleet light

Enable **Show XDIS machine alerts on the RGB ring** under **audiogadget** in
`idf.py menuconfig` and flash the firmware. On the same Mac that serves audio,
run

```sh
.venv/bin/python -u host/xdis_lights.py --via xdis-gateway --monitor xdis-dashboard
```

Replace the two aliases with the SSH hosts in your deployment. The service
listens on port 8655 and uses the worker names reported by the monitor.

The ring turns solid red whenever a monitored worker is
disconnected or has no active encode. The ring also turns red if the dashboard
becomes unavailable. When all workers are connected and encoding again, the
ring resumes the current AudioGadget display. If the board loses contact with
the Mac's alert service, it releases the override after 10 seconds.

## Expected behaviour

```
I (312) audio: audiogadget E1 — 1000 Hz tone at -12 dBFS
I (402) audio: audio chain up. tone 2s / silence 2s, looping.
```

…followed by a steady tone alternating with silence, indefinitely.

## Tone test checks

- [ ] Tone is audible and steady, no wobble or crackle
- [ ] No click/thump at the start of each tone (10 ms fade implemented)
- [ ] Silence between tones is true silence, not hiss or buzz
- [ ] `monitor` shows no `write failed` and no I2S underrun warnings
- [ ] Volume from `esp_codec_dev_set_out_vol(70)` is comfortable, not clipping

If all five pass, M2's firmware half is done and E2 (WiFi stream client) can
begin.

## Restoring the factory firmware

A full image was captured before flashing ours. It is **verified**, not merely
written — `tools/verify_backup.py` parses its partition table and app descriptor:

```
size    16,777,216 bytes
app     xiaozhi v1.8.9 built Aug 30 2025 11:02:12 on IDF v5.4.1
```

Check the sha256 before trusting it, then restore:

```sh
shasum -a 256 factory_backup_16MB.bin
esptool.py -b 921600 --port /dev/cu.usbmodem101 write_flash 0x0 factory_backup_16MB.bin
```

## Troubleshooting

| Symptom | Likely cause |
|---|---|
| Silence, clean logs | speaker not connected; or ES8311 volume register not applied — check the `esp_codec_dev_open` return value |
| Buzz saw wave | I2S underrun with `auto_clear` off; confirm `chan_cfg.auto_clear = true` |
| Tone an octave off | MCLK/LRCK ratio wrong — `mclk_div` should be 256 at 24 kHz |
| `codec open` fails | I2C not reaching 0x30; verify SCL=10/SDA=11 and that pullups are enabled |
| Board won't enumerate after flash | hold BOOT, replug, then `idf.py -p ... flash` |
