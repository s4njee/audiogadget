# Sarah voice experiments

## USB with Claude and ElevenLabs

The board runs the standard firmware with AUDIOGADGET_USB_VOICE and wake on boot enabled. The Mac runs host/usb_voice.py and the voice service. Use one instance of each. To run the voice service in the foreground from the project directory after stopping any existing wake service, run

```sh
.venv/bin/python -u host/main.py --wake --wake-claude --claude-web
```

The Mac reads ANTHROPIC_API_KEY or a single key from ~/.config/anthropic. It uses the project's existing OpenRouter voice and API key for ElevenLabs Flash. Keep credentials out of the repository. The existing OpenAI search and fallback code still expects the project's OpenAI key at startup.

Whisper transcribes audio locally. Wake phrases, call controls and TV commands run before the language model. Say “Sarah, start call” for follow-up questions without a wake word, then “Sarah, end call” to return to wake mode.

The first complete sentence goes to speech synthesis while the Mac reads the remaining text. Any remaining sentences share one additional speech request. Audio plays in order over USB. The board confirms playback before SD memory commits the answer. Claude sees the current service session only. Restarting the service leaves earlier transcripts on the card.

With --claude-web, Claude can choose one paid web search per question. Ask a time-sensitive question naturally. Without this flag, explicit web requests use the previous OpenAI search path. For the previous OpenAI voice setup use --wake --wake-realtime instead of the Claude flags.

## Standalone Wi-Fi experiment

This separate ESP-IDF project uses OpenAI Realtime and a local MultiNet recognizer. It requires Wi-Fi configured in the project and a board already provisioned for direct Realtime. Standalone calls omit the Mac's SD memory, TV, XDIS and web features.

On the Mac with ESP-IDF 5.5 activated, stop the USB bridge if loaded, configure the Wi-Fi project and flash its partition table, app and recognition model together. Substitute the connected serial device if it differs.

```sh
launchctl bootout gui/$(id -u)/local.audiogadget.usb-voice
idf.py -C firmware/wifi-call menuconfig
idf.py -C firmware/wifi-call -p /dev/cu.usbmodem2101 flash
```

Say “Sarah, start call” and wait for the tone before speaking. Say “Sarah, end call” to hang up. BOOT toggles call mode. An idle call times out after two minutes. Wait until playback ends before speaking.

To restore USB, use the USB-enabled configuration of the standard project and flash its partition table and app together. Restore the bridge and ensure the Mac wake service is running.

```sh
idf.py -C firmware -p /dev/cu.usbmodem2101 flash
launchctl bootstrap gui/$(id -u) ~/Library/LaunchAgents/local.audiogadget.usb-voice.plist
```
