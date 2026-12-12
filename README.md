<p align="center">
  <img src="icon.jpg" alt="AudioGadget speaker icon" width="144">
</p>
<h1 align="center">AudioGadget</h1>
<p align="center">A voice assistant, speaker, and status display built on the Waveshare ESP32-S3 Audio Board.</p>
<p align="center">
  <a href="firmware/README.md"><img src="https://img.shields.io/badge/ESP32--S3-ESP--IDF%205.5-e7352c?style=flat-square" alt="ESP32-S3 and ESP-IDF 5.5"></a>
  <a href="#quick-start"><img src="https://img.shields.io/badge/Host-Python-3776ab?style=flat-square" alt="Python host"></a>
  <a href="#voice-modes"><img src="https://img.shields.io/badge/Transport-USB%20%7C%20Wi--Fi-176658?style=flat-square" alt="USB and Wi-Fi transport"></a>
  <a href="https://github.com/s4njee/audiogadget/commits/main/"><img src="https://img.shields.io/github/last-commit/s4njee/audiogadget?style=flat-square" alt="Last commit"></a>
</p>
<p align="center">
  <a href="#quick-start">Quick start</a> · <a href="#architecture">Architecture</a> · <a href="#api-reference">API reference</a> · <a href="#integrations">Integrations</a>
</p>

## What it does

- Talk to Sarah by saying her name or open a hands-free conversation with “Sarah, start call.” Say “Sarah, end call” to return to wake-word mode.
- Stream replies from Claude through ElevenLabs or use OpenAI Realtime. Claude can search for current information when a question calls for it.
- Save conversation transcripts to microSD and warn before starting a new conversation at the context limit.
- Drive the RGB ring from the audio spectrum. A dim green or red status pixel shows whether Sarah is ready or busy. An optional XDIS alert turns the whole ring solid red when a monitored worker disconnects or stops encoding.
- Control Samsung TV power, HDMI, and antenna channels over the local network.

## Voice modes

| Mode | Speech recognition and reply | Audio transport |
| --- | --- | --- |
| **USB · Claude and ElevenLabs** | Whisper on the Mac → Claude Messages with optional web search → ElevenLabs Flash through OpenRouter | USB Serial/JTAG for microphone WAV and speaker PCM |
| **USB · OpenAI Realtime** | Whisper on the Mac → OpenAI Realtime for streamed audio replies | USB Serial/JTAG |
| **LAN · Mac-hosted voice** | Whisper on the Mac → configured text or Realtime model and speech provider | HTTP over 2.4 GHz Wi-Fi |
| **Direct Wi-Fi · OpenAI Realtime** | Local Espressif phrase recognition starts and ends a call, with speech streamed directly to OpenAI during calls | Persistent secure WebSocket from the board |

The Mac-hosted USB modes write transcripts to microSD after playback. They retain archived transcripts when the active conversation reaches its configured limit. The Claude experiment uses conversation context from the current host session. The standalone build is experimental and uses Realtime session context.

## Architecture

```mermaid
flowchart LR
    subgraph Board["Waveshare ESP32-S3 Audio Board"]
        MIC["ES7210 microphones"] --> ESP["ESP32-S3 firmware"]
        BOOT["BOOT button"] --> ESP
        ESP -->|"I2S PCM"| DAC["ES8311 and speaker"]
        ESP --> LED["RGB ring"]
        ESP <-->|"FAT records over SDMMC"| SD["microSD"]
    end

    subgraph Mac["Mac"]
        USB["USB bridge"]
        HOST["Python host"]
        ASR["Local whisper.cpp"]
        CARD["Local card service"]
        XDIS["XDIS alert service"]
        USB <-->|"Local HTTP<br/>wake, playback confirmation, health"| HOST
        HOST <-->|"POST /inference over Unix socket"| ASR
        HOST <-->|"Unix socket"| CARD
        CARD <-->|"Card commands"| USB
        USB -->|"GET /xdis-alert"| XDIS
    end

    ESP <-->|"USB serial<br/>WAV, PCM, status, card commands"| USB
    ESP -. "Optional LAN HTTP and Bonjour" .-> HOST
    ESP -. "LAN GET /xdis-alert" .-> XDIS

    subgraph Cloud["Cloud APIs"]
        CLAUDE["Anthropic Messages"]
        WEB["Anthropic web search"]
        ROUTER["OpenRouter Audio Speech"]
        ELEVEN["ElevenLabs Flash"]
        OPENAI["OpenAI Realtime, Responses and Audio Speech"]
        GO["OpenCode Go"]
        FEEDS["Polymarket, Kalshi and X"]
    end

    HOST <-->|"HTTPS and streaming text"| CLAUDE
    CLAUDE -->|"Automatic tool call"| WEB
    HOST <-->|"HTTPS text and PCM"| ROUTER
    ROUTER --> ELEVEN
    HOST <-->|"Secure WebSocket or HTTPS"| OPENAI
    ESP -. "Direct Wi-Fi Realtime WebSocket" .-> OPENAI
    HOST -. "Optional text requests" .-> GO
    HOST -. "Optional feed polling" .-> FEEDS

    HOST <-->|"Secure remote WebSocket<br/>HTTP status and Wake-on-LAN"| TV["Samsung TV and antenna tuner"]
    XDIS <-->|"SSH via jump host"| DASH["XDIS dashboard"]
    WORKERS["XDIS encoding workers"] -->|"Telemetry and encode progress"| DASH
```

Solid connections show the USB setup and its integrations. Dotted connections show alternate transports and optional sources. On the USB path, the Mac transcribes microphone audio locally. Claude receives text, and ElevenLabs receives reply text for synthesis. The board plays 24 kHz mono PCM through a fixed-size buffer.

## Quick start

### 1. Prepare the Mac

Install Git, Python 3.12, [ESP-IDF 5.5](https://docs.espressif.com/projects/esp-idf/en/v5.5/esp32s3/get-started/), and `whisper-cli` from whisper.cpp. Connect the board with a USB data cable. Insert a microSD card if you want transcript memory.

```sh
git clone https://github.com/s4njee/audiogadget.git
cd audiogadget
python3.12 -m venv .venv
.venv/bin/python -m pip install pyserial -r host/requirements-realtime.txt
mkdir -p models
curl --fail --location --output models/ggml-base.en.bin \
  https://huggingface.co/ggerganov/whisper.cpp/resolve/main/ggml-base.en.bin
```

Create a local `.env` with `AUDIOGADGET_WAKE_TOKEN` and `OPENAI_API_KEY`. Use the same wake token in the board configuration. For Claude voice, also configure `OPENROUTER_API_KEY` in `.env` and export `ANTHROPIC_API_KEY` in the host environment or put the key on one line in `~/.config/anthropic`. Set `OPENROUTER_VOICE` if you want a different ElevenLabs voice.

### 2. Build and flash

With ESP-IDF activated, run `idf.py -C firmware menuconfig` and set the console to **UART0** so USB Serial/JTAG is available to the bridge. Under **audiogadget**, enable **Route Sarah and XDIS through the laptop's USB cable**, set the shared token, and enable listening on boot. Leave the tone and automatic recording tests disabled. Enable **Show XDIS machine alerts on the RGB ring** for USB status polling and microSD commands. Run the XDIS service only if you have an XDIS dashboard.

```sh
idf.py -C firmware build
idf.py -C firmware -p /dev/cu.usbmodem101 flash
```

Substitute your board's serial device. See the [firmware guide](firmware/README.md) for board and recovery details.

### 3. Start listening

Start the voice service and bridge in separate terminals from the repository root. Use the board's serial device and close any serial monitor first.

```sh
.venv/bin/python -u host/main.py --host 127.0.0.1 --no-advertise --wake --wake-claude --claude-web
```

```sh
.venv/bin/python -u host/usb_voice.py /dev/cu.usbmodem101
```

Say **“Sarah, what is two plus two?”** For OpenAI voice, use `--wake --wake-realtime` in place of the Claude flags. See [voice experiments](voice-experiments.md) for the standalone Wi-Fi build.

## API reference

| Caller | Destination | Calls and data |
| --- | --- | --- |
| USB bridge or LAN firmware | Mac voice service · port 8654 | `POST /wake` sends WAV and receives streamed PCM. The bridge uses `GET /health` and `POST /memory/playback` for status and playback confirmation. LAN modes also use `GET /stream`, `POST /ask`, and `POST /interrupt`. |
| Mac voice service | Local whisper.cpp | `POST /inference` through a Unix socket on warmed sessions, with `whisper-cli` available as a fallback. |
| Mac voice service | Anthropic | `POST /v1/messages` streams Claude text. `--claude-web` adds the managed `web_search` tool. The host can send the first sentence to speech while the rest is generated. |
| Mac speech engine | OpenRouter → ElevenLabs | `POST /api/v1/audio/speech` streams ElevenLabs Flash audio. |
| Mac host or direct Wi-Fi board | OpenAI | Secure WebSocket `/v1/realtime` for streamed speech. The Mac also supports `POST /v1/responses` for text, explicit web lookups and wiki generation, and `POST /v1/audio/speech` as an optional speech engine. |
| Mac USB bridge | Firmware and microSD | Serial request/reply frames carry transcript reads, staged writes, commits, and head updates. The wake service queues those operations through a local Unix socket. |
| Mac TV controller | Samsung TV | Secure WebSocket on port 8002 sends remote keys. `GET /api/v2/` on port 8001 checks availability during wake. Wake-on-LAN can run locally or through an SSH relay. |
| USB bridge or LAN firmware | XDIS alert service · port 8655 | `GET /xdis-alert` returns 204 when the fleet is healthy or 503 when attention is needed. The service reads telemetry and progress from the dashboard over SSH. |
| Optional host modes | OpenCode Go, Polymarket, Kalshi, X | OpenCode Go uses `POST /messages` or `POST /chat/completions`. Market feeds query `GET /markets`. X uses username lookup and user timeline endpoints under `/2/users`. |

## Integrations

**Samsung TV.** Enable **IP Remote** and **Power On with Mobile** on the television, then pair it using the [firmware guide](firmware/README.md#samsung-antenna-tv). Try “Sarah, toggle TV,” “Sarah, switch to HDMI,” or “Sarah, switch to channel 4.” Wake behavior depends on the TV's standby mode.

**XDIS.** Run `host/xdis_lights.py` with your SSH jump host and dashboard aliases. The host alert service can run alongside Sarah. Follow the [XDIS setup](firmware/README.md#xdis-fleet-light).

**Temperature monitor.** The optional [three-room monitor](temperature-monitor/README.md) is a separate project. ESP32 nodes read DS18B20 probes and broadcast over BLE. A Raspberry Pi receives the readings and stores them in PostgreSQL.

```mermaid
flowchart LR
    Probe["DS18B20 probes"] -->|"1-Wire"| Nodes["ESP32 sensor nodes"]
    Nodes -->|"BLE advertisements"| Pi["Raspberry Pi collector"]
    Pi -->|"SQL inserts"| PG["PostgreSQL"]
```

## Repository layout

| Path | Contents |
| --- | --- |
| [`firmware/`](firmware/) | ESP-IDF board firmware, audio, RGB, USB, and microSD support |
| [`firmware/wifi-call/`](firmware/wifi-call/) | Standalone Wi-Fi firmware and local phrase recognition |
| [`host/`](host/) | Voice services, provider adapters, integrations, and tests |
| [`temperature-monitor/`](temperature-monitor/) | Optional BLE sensors and Raspberry Pi collector |

Run the host tests with `.venv/bin/python -m unittest discover -s host -p 'test_*.py'`.
