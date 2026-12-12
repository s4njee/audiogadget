"""Bridge the ESP32 USB serial link to the laptop's local AudioGadget services."""

import argparse
from collections import deque
import http.client
import json
import struct
import time
import uuid

import serial

from answerer import load_api_key
from card_transport import CardTransport, MAX_COMMAND
from card_service import CardService
from wake import MAX_BUTTON_UTTERANCE, MAX_UTTERANCE

REQUEST_MAGIC = b"AGQ1"
REQUEST = struct.Struct("<IIB")
REPLY = struct.Struct("<4sIHH")
FOLLOWUP, BUTTON, XDIS, PLAYED, ACK, ABORT = (1 << bit for bit in range(6))
PROVISIONAL = 64
STATUS = 128
CARD = 129
MEMORY_RESULT = 130
INTERRUPTED = 131
MEMORY_COMMAND = 0x4000
WAKE_UNAVAILABLE = 0x8000
PCM_BLOCK = 1920  # 40 ms at 24 kHz, small enough for the ESP32 USB RX buffer


class USBBridge:
    def __init__(self, port, wake_token, playback_rate, card=None, notifications=None):
        self.port = port
        self.wake_token = wake_token
        self.playback_rate = str(playback_rate)
        self.pending = None
        self.xdis_status = None
        self.wake_status = None
        self.card = card or CardTransport()
        self.card_job = None
        self.card_request_id = None
        self.pending_playback = None
        self.notifications = notifications if notifications is not None else deque()

    def notify_playback(self, memory_id, played):
        if memory_id:
            self.notifications.append((memory_id, played))
        self.flush_playback_notifications()

    def flush_playback_notifications(self):
        while self.notifications:
            memory_id, played = self.notifications[0]
            client = http.client.HTTPConnection("127.0.0.1", 8654, timeout=1)
            try:
                body = json.dumps({"id": memory_id, "played": played}).encode()
                client.request("POST", "/memory/playback", body=body,
                               headers={"X-Wake-Token": self.wake_token,
                                        "Content-Type": "application/json"})
                response = client.getresponse()
                response.read()
                if response.status != 200:
                    print(f"USB: memory playback acknowledgement HTTP {response.status}", flush=True)
                    return
                self.notifications.popleft()
            except (OSError, http.client.HTTPException) as exc:
                print(f"USB: memory playback acknowledgement failed ({type(exc).__name__})", flush=True)
                return
            finally:
                client.close()

    def abort_pending(self):
        self.notify_playback(self.pending_playback, False)
        self.pending_playback = None

    def read_exact(self, size, deadline):
        data = bytearray()
        while len(data) < size and time.monotonic() < deadline:
            data.extend(self.port.read(size - len(data)))
        if len(data) != size:
            raise TimeoutError(f"USB received {len(data)} of {size} bytes")
        return data

    def read_header(self, deadline):
        matched = 0
        while time.monotonic() < deadline:
            byte = self.port.read(1)
            if not byte:
                continue
            if byte == REQUEST_MAGIC[matched:matched + 1]:
                matched += 1
            else:
                matched = int(byte == REQUEST_MAGIC[:1])
            if matched == len(REQUEST_MAGIC):
                return REQUEST.unpack(self.read_exact(REQUEST.size, time.monotonic() + 1))
        return None

    def reply(self, request_id, status, pcm=b""):
        packet = REPLY.pack(b"AGR1", request_id, status, len(pcm)) + pcm
        self.port.write(packet)

    def acknowledge(self, request_id):
        header = self.read_header(time.monotonic() + 3)
        if header == (request_id, 0, ACK):
            return True
        if header and header != (request_id, 0, ABORT):
            self.pending = header
        return False

    def wake(self, request_id, flags, wav):
        self.abort_pending()
        memory_id = uuid.uuid4().hex
        accepted = False
        completed = False
        client = http.client.HTTPConnection("127.0.0.1", 8654, timeout=50)
        headers = {
            "Content-Type": "audio/wav",
            "X-Wake-Token": self.wake_token,
            "X-Playback-Rate": self.playback_rate,
            "X-Wake-Stream": "1",
            "X-Wake-Early-Reply": "1",
            "X-Wake-Memory-ID": memory_id,
        }
        if flags == BUTTON:
            headers["X-Wake-Button"] = "1"
        elif flags & FOLLOWUP:
            headers["X-Wake-Followup"] = "1"
        if flags & PROVISIONAL:
            headers["X-Wake-Provisional"] = "1"
            headers["Content-Length"] = str(len(wav) + 1)
        try:
            client.request("POST", "/wake", body=wav, headers=headers)
            if flags & PROVISIONAL:
                confirmed = self.acknowledge(request_id)
                client.send(b"1" if confirmed else b"0")
                if not confirmed:
                    print("USB: discarded partial utterance", flush=True)
            response = client.getresponse()
            self.reply(request_id, response.status)
            if response.status != 200:
                if response.status not in (202, 204):
                    print(f"USB: wake service returned {response.status}", flush=True)
                return
            accepted = True
            sent = 0
            while pcm := response.read(PCM_BLOCK):
                if len(pcm) % 2:
                    raise ValueError("odd PCM length")
                self.reply(request_id, 200, pcm)
                if not self.acknowledge(request_id):
                    print("USB: playback interrupted", flush=True)
                    return
                sent += len(pcm)
            self.pending_playback = memory_id
            self.reply(request_id, 200)
            completed = True
            print(f"USB: sent {sent} bytes of reply audio", flush=True)
        except (OSError, ValueError, http.client.HTTPException) as exc:
            if isinstance(exc, serial.SerialException):
                raise
            self.reply(request_id, 502)
            print(f"USB: wake service failed ({type(exc).__name__})", flush=True)
        finally:
            if accepted and not completed:
                self.pending_playback = None
                self.notify_playback(memory_id, False)
            client.close()

    def xdis(self):
        client = http.client.HTTPConnection("127.0.0.1", 8655, timeout=0.6)
        try:
            client.request("GET", "/xdis-alert")
            return client.getresponse().status
        except (OSError, http.client.HTTPException):
            return 0
        finally:
            client.close()

    def wake_available(self):
        client = http.client.HTTPConnection("127.0.0.1", 8654, timeout=0.15)
        try:
            client.request("GET", "/health")
            return client.getresponse().status == 200
        except (OSError, http.client.HTTPException):
            return False
        finally:
            client.close()

    def run(self):
        while True:
            header = self.pending or self.read_header(time.monotonic() + 2)
            self.pending = None
            if header is None:
                continue
            request_id, length, flags = header
            if flags == XDIS and not length:
                if self.notifications:
                    self.flush_playback_notifications()
                status = self.xdis()
                available = self.wake_available()
                result = status if available else status | WAKE_UNAVAILABLE
                if self.card_job is None:
                    self.card_job = self.card.take()
                if self.card_job is not None:
                    self.card_request_id = request_id
                    self.reply(request_id, result | MEMORY_COMMAND, self.card_job.request)
                else:
                    self.reply(request_id, result)
                if available != self.wake_status:
                    self.wake_status = available
                    print(f"USB: Sarah service {'available' if available else 'unavailable'}", flush=True)
                if status != self.xdis_status:
                    self.xdis_status = status
                    print(f"USB: XDIS status {status}", flush=True)
            elif flags == PLAYED and not length:
                print(f"USB: reply finished, first audio {request_id & 0xffffff} ms, "
                      f"refills {request_id >> 24}", flush=True)
                self.notify_playback(self.pending_playback, True)
                self.pending_playback = None
            elif flags == INTERRUPTED and not length:
                self.abort_pending()
            elif flags == STATUS and not length:
                reason = {1: "listening", 2: "busy", 3: "connection unavailable"}
                print(f"USB: status indicator {reason.get(request_id, 'unknown')}", flush=True)
            elif flags == CARD and not length:
                print(f"USB: SD card {'mounted' if request_id == 1 else 'unavailable'}", flush=True)
            elif flags == MEMORY_RESULT and self.card_job is not None:
                if length > MAX_COMMAND:
                    raise ValueError("oversized card reply")
                response = self.read_exact(length, time.monotonic() + 2)
                if request_id == self.card_request_id:
                    self.card.finish(self.card_job, bytes(response))
                    self.card_job = None
                    self.card_request_id = None
            elif flags in (0, FOLLOWUP, BUTTON, PROVISIONAL, PROVISIONAL | FOLLOWUP):
                maximum = MAX_BUTTON_UTTERANCE if flags == BUTTON else MAX_UTTERANCE
                if 44 < length <= maximum:
                    started = time.monotonic()
                    wav = self.read_exact(length, time.monotonic() + 10)
                    print(f"USB: received {length} bytes in {(time.monotonic()-started)*1000:.0f} ms", flush=True)
                    self.wake(request_id, flags, wav)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("port", help="ESP32 USB device, for example /dev/cu.usbmodem2101")
    parser.add_argument("--playback-rate", type=int, default=24000)
    args = parser.parse_args()
    token = load_api_key(name="AUDIOGADGET_WAKE_TOKEN")
    card = CardTransport()
    service = CardService(card)
    service.start()
    notifications = deque()
    while True:
        try:
            port = serial.Serial(baudrate=115200, timeout=0.1, write_timeout=2, exclusive=True)
            port.port = args.port
            port.dtr = False
            port.rts = False
            with port:
                print(f"USB: connected to {args.port}", flush=True)
                bridge = USBBridge(port, token, args.playback_rate, card, notifications)
                try:
                    bridge.run()
                finally:
                    bridge.abort_pending()
        except (serial.SerialException, TimeoutError) as exc:
            detail = str(exc) if isinstance(exc, TimeoutError) else type(exc).__name__
            print(f"USB: reconnecting ({detail})", flush=True)
            time.sleep(2)


if __name__ == "__main__":
    main()
