"""Voice commands for a paired Samsung TV's antenna input."""

from __future__ import annotations

import argparse
import base64
from contextlib import contextmanager
import json
import os
from pathlib import Path
import re
import shlex
import socket
import ssl
import subprocess
import tempfile
import threading
import time
from urllib.parse import urlencode
from urllib.request import urlopen

from answerer import load_api_key


TOKEN_PATH = Path.home() / ".config/audiogadget/samsung-tv.token"

# Broadcasts stay on the sender's subnet. Run only the packet sender on the
# TV's LAN when the voice host reaches the TV through a router.
WAKE_RELAY = """
import socket, sys, time
mac, broadcast, host = sys.argv[1:]
magic = b'\\xff' * 6 + bytes.fromhex(mac) * 16
with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
    sock.setsockopt(socket.SOL_SOCKET, socket.SO_BROADCAST, 1)
    for _ in range(3):
        for port in (9, 7):
            sock.sendto(magic, (broadcast, port))
            try:
                sock.sendto(magic, (host, port))
            except OSError:
                pass
        time.sleep(0.2)
"""


def setting(name):
    try:
        return load_api_key(name="AUDIOGADGET_TV_" + name) or None
    except FileNotFoundError:
        return None


SINGLE_NUMBERS = {word: i for i, word in enumerate(
    "zero one two three four five six seven eight nine ten eleven twelve thirteen "
    "fourteen fifteen sixteen seventeen eighteen nineteen".split()
)}
TENS = {word: i * 10 for i, word in enumerate(
    "twenty thirty forty fifty sixty seventy eighty ninety".split(), start=2
)}
POWER_ON = re.compile(r"(?:turn (?:on (?:the |my )?tv|(?:the |my )?tv on)|power on (?:the |my )?tv)")
POWER_OFF = re.compile(
    r"(?:turn off |power off )(?:the |my )?(?:tv|television)|turn (?:the |my )?(?:tv|television) off"
)
CHANNEL = re.compile(r"(?:(?:switch|go|tune|change)(?: the channel)? to (?:channel )?|channel )(.+)")


class TVError(Exception):
    pass


class TVUnavailable(TVError):
    """The remote may still be starting up after a wake packet."""


def channel_number(value):
    if re.fullmatch(r"[0-9]{1,3}", value):
        return str(int(value))
    words = value.replace("-", " ").split()
    if len(words) > 1 and all(word in SINGLE_NUMBERS and SINGLE_NUMBERS[word] < 10 for word in words):
        digits = "".join(str(SINGLE_NUMBERS[word]) for word in words)
        return channel_number(digits)
    if value in SINGLE_NUMBERS:
        return str(SINGLE_NUMBERS[value])
    if words and words[0] in TENS:
        units = SINGLE_NUMBERS.get(words[1], -1) if len(words) == 2 else 0
        if len(words) <= 2 and 0 <= units < 10:
            return str(TENS[words[0]] + units)
    if len(words) >= 2 and words[1] == "hundred" and 1 <= SINGLE_NUMBERS.get(words[0], 0) <= 9:
        rest = " ".join(words[2:]).removeprefix("and ")
        tail = channel_number(rest) if rest else "0"
        if tail is not None and int(tail) < 100:
            return str(SINGLE_NUMBERS[words[0]] * 100 + int(tail))
    return None


def tv_command(text):
    text = " ".join(text.lower().split()).strip(" ,.!?")
    text = re.sub(r"^(?:(?:can|could|would) you )?(?:please )?", "", text)
    text = text.removesuffix(" please")
    if POWER_ON.fullmatch(text) or text in ("turn on the television", "tv on"):
        return "power", None
    if POWER_OFF.fullmatch(text) or text in ("tv off", "toggle tv", "toggle tv power", "toggle the tv", "toggle the tv power", "toggle television power", "tv power"):
        return "power", None
    text = text.removesuffix(" on the tv")
    if text in ("switch to hdmi", "change to hdmi", "go to hdmi", "hdmi"):
        return "hdmi", None
    if text in ("channel up", "next channel"):
        return "up", None
    if text in ("channel down", "previous channel"):
        return "down", None
    match = CHANNEL.fullmatch(text)
    if match:
        parts = re.split(r"\s*(?:[.–—]|(?<=\d)\s*-\s*(?=\d)|\b(?:point|dash)\b)\s*", match[1])
        numbers = [channel_number(part) for part in parts]
        if len(numbers) <= 2 and all(number is not None for number in numbers):
            return "channel", "-".join(numbers)
    return None


class SamsungTV:
    def __init__(self, host, mac=None, wake_via=None, broadcast=None):
        self.host = host
        self.wake_via = wake_via
        self.broadcast = broadcast or "255.255.255.255"
        self.mac = bytes.fromhex(mac.replace(":", "").replace("-", "")) if mac else None
        self._remote = None
        self._remote_lock = threading.RLock()
        self._remote_stop = threading.Event()
        self._remote_thread = None
        if self.mac is not None and len(self.mac) != 6:
            raise ValueError("AUDIOGADGET_TV_MAC must be a six-byte MAC address")

    @classmethod
    def configured(cls):
        host = setting("HOST")
        if not host:
            return None
        return cls(
            host, setting("MAC"), setting("WAKE_VIA"), setting("BROADCAST"),
        )

    @contextmanager
    def connect(self, timeout=2):
        try:
            from websocket import WebSocketException, create_connection
        except ImportError as exc:
            raise TVError("The Samsung TV remote library is missing from the AudioGadget host.") from exc

        query = {"name": base64.b64encode(b"AudioGadget").decode()}
        if TOKEN_PATH.exists():
            query["token"] = TOKEN_PATH.read_text().strip()
        # Samsung's private-LAN remote service presents a self-signed cert.
        url = f"wss://{self.host}:8002/api/v2/channels/samsung.remote.control?{urlencode(query)}"
        connection = None
        try:
            connection = create_connection(url, timeout=timeout, sslopt={"cert_reqs": ssl.CERT_NONE})
            deadline = time.monotonic() + timeout
            while (remaining := deadline - time.monotonic()) > 0:
                connection.settimeout(remaining)
                message = json.loads(connection.recv())
                event = message.get("event")
                if event == "ms.channel.unauthorized":
                    raise TVError("The TV needs to allow AudioGadget in its device list.")
                # The Q6 can send an IME event before the authorization message.
                if event == "ms.channel.connect":
                    if token := message.get("data", {}).get("token"):
                        save_token(token)
                    connection.settimeout(2)
                    yield connection
                    return
            raise TVError("The Samsung TV didn't answer the pairing request.")
        except (OSError, ValueError, WebSocketException) as exc:
            raise TVUnavailable("I couldn't reach the Samsung TV remote.") from exc
        finally:
            if connection is not None:
                connection.shutdown()

    def start_remote(self):
        if self._remote_thread is not None:
            return
        self._remote_thread = threading.Thread(target=self._maintain_remote, daemon=True)
        self._remote_thread.start()

    def stop_remote(self):
        self._remote_stop.set()
        with self._remote_lock:
            if self._remote is not None:
                self._remote.shutdown()
                self._remote = None

    def _maintain_remote(self):
        from websocket import WebSocketTimeoutException

        while not self._remote_stop.is_set():
            try:
                with self.connect(timeout=3) as connection:
                    with self._remote_lock:
                        if self._remote_stop.is_set():
                            return
                        self._remote = connection
                    print("TV remote connected", flush=True)
                    while not self._remote_stop.is_set():
                        try:
                            connection.recv()
                        except WebSocketTimeoutException:
                            continue
                        if not connection.connected:
                            break
            except (TVError, OSError) as exc:
                print(f"TV remote reconnecting ({type(exc).__name__})", flush=True)
            finally:
                with self._remote_lock:
                    self._remote = None
            self._remote_stop.wait(5)

    @contextmanager
    def remote(self):
        from websocket import WebSocketException

        with self._remote_lock:
            if self._remote is None or not self._remote.connected:
                with self.connect() as connection:
                    yield connection
                return
            connection = self._remote
            try:
                yield connection
            except (OSError, WebSocketException) as exc:
                connection.shutdown()
                self._remote = None
                raise TVUnavailable("The TV remote disconnected while sending the command.") from exc

    def send_keys(self, keys, tuner=False):
        with self.remote() as connection:
            if tuner:
                # Open the source selector before choosing the antenna input.
                send_key(connection, "KEY_SOURCE")
                time.sleep(1.5)
                send_key(connection, "KEY_TV")
                time.sleep(3)
            for index, key in enumerate(keys):
                send_key(connection, key)
                if index < len(keys) - 1:
                    time.sleep(0.25)

    def _wake_packet(self):
        if self.wake_via:
            command = shlex.join(["python3", "-", self.mac.hex(), self.broadcast, self.host])
            try:
                subprocess.run(
                    ["ssh", "-T", "-oBatchMode=yes", "-oStrictHostKeyChecking=yes",
                     "-oConnectTimeout=2", "--", self.wake_via, command],
                    input=WAKE_RELAY, text=True, check=True, timeout=4,
                )
                return
            except (OSError, subprocess.SubprocessError) as exc:
                print(f"TV wake relay unavailable ({type(exc).__name__})", flush=True)
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as packet:
            packet.setsockopt(socket.SOL_SOCKET, socket.SO_BROADCAST, 1)
            for port in (9, 7):
                packet.sendto(b"\xff" * 6 + self.mac * 16, (self.broadcast, port))

    def toggle_power(self):
        sending = False
        try:
            # A standby TV can leave the persistent socket apparently open.
            # Authenticate a fresh connection before sending a power toggle.
            with self.connect() as connection:
                sending = True
                send_key(connection, "KEY_POWER")
        except TVUnavailable as exc:
            if sending:
                return str(exc)
            if not self.mac:
                return "I couldn't reach the TV remote."
            deadline = time.monotonic() + 18
            next_wake = 0
            while time.monotonic() < deadline:
                if time.monotonic() >= next_wake:
                    self._wake_packet()
                    next_wake = time.monotonic() + 4
                try:
                    with urlopen(f"http://{self.host}:8001/api/v2/", timeout=1) as response:
                        device = json.load(response)["device"]
                    reported = device.get("wifiMac", "").replace(":", "").replace("-", "")
                    if reported and bytes.fromhex(reported) == self.mac:
                        return "The TV is responding. Check the screen."
                except (OSError, ValueError, KeyError, TypeError):
                    pass
                time.sleep(.5)
            return "I sent the wake request, but the TV didn't respond."
        return "I sent the TV power button."

    def __call__(self, text):
        command = tv_command(text)
        if command is None:
            return None
        action, channel = command
        try:
            if action == "power":
                return self.toggle_power()
            if action == "hdmi":
                self.send_keys(["KEY_HDMI"])
                return "I sent the HDMI input button."
            if action == "channel":
                keys = ["KEY_MINUS" if digit == "-" else f"KEY_{digit}" for digit in channel]
                self.send_keys([*keys, "KEY_ENTER"], tuner=True)
                return f"I sent channel {channel.replace('-', ' point ')} to the TV."
            self.send_keys(["KEY_CHUP" if action == "up" else "KEY_CHDOWN"], tuner=True)
            return f"I sent channel {action} to the TV."
        except TVError as exc:
            return str(exc)
        except OSError:
            return "I couldn't send the command to the Samsung TV."


def save_token(token):
    TOKEN_PATH.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(mode="w", dir=TOKEN_PATH.parent, delete=False) as file:
        file.write(token)
    os.replace(file.name, TOKEN_PATH)


def send_key(connection, key):
    connection.send(json.dumps({"method": "ms.remote.control", "params": {
        "Cmd": "Click", "DataOfCmd": key, "Option": "false", "TypeOfRemote": "SendRemoteKey",
    }}))


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Pair AudioGadget with the configured Samsung TV")
    parser.parse_args()
    tv = SamsungTV.configured()
    if tv is None:
        parser.error("set AUDIOGADGET_TV_HOST in .env first")
    try:
        with tv.connect(timeout=45):
            print("Samsung TV has authorized AudioGadget.")
    except TVError as exc:
        parser.exit(1, f"{exc}\n")
