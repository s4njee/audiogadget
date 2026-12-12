from collections import deque
import json
import unittest
from unittest.mock import patch

import serial

from usb_voice import INTERRUPTED, REQUEST, REQUEST_MAGIC, USBBridge


class HTTPResponse:
    status = 200

    def read(self):
        return b"ok"


class USBMemoryNotifications(unittest.TestCase):
    def test_failed_notification_is_retried_in_order_after_reconnect(self):
        notifications = deque()
        bridge = USBBridge(None, "token", 24000, notifications=notifications)
        sent = []
        outcomes = [OSError("offline"), 200, 200]

        class Connection:
            def __init__(self, *args, **kwargs):
                pass

            def request(self, method, path, body, headers):
                sent.append(json.loads(body))
                outcome = outcomes.pop(0)
                if isinstance(outcome, Exception):
                    raise outcome

            def getresponse(self):
                return HTTPResponse()

            def close(self):
                pass

        with patch("usb_voice.http.client.HTTPConnection", Connection):
            bridge.notify_playback("a" * 32, True)
            self.assertEqual(len(notifications), 1)
            # A new bridge instance shares the queue after a serial reconnect.
            bridge = USBBridge(None, "token", 24000, notifications=notifications)
            bridge.notify_playback("b" * 32, False)
            self.assertEqual(len(notifications), 0)
            self.assertEqual([entry["id"] for entry in sent], ["a" * 32, "a" * 32, "b" * 32])
            self.assertEqual([entry["played"] for entry in sent], [True, True, False])

    def test_aborting_pending_is_reported_once(self):
        bridge = USBBridge(None, "token", 24000)
        bridge.pending_playback = "c" * 32
        with patch.object(bridge, "notify_playback") as notify:
            bridge.abort_pending()
            notify.assert_called_once_with("c" * 32, False)
            self.assertIsNone(bridge.pending_playback)

    def test_button_interruption_clears_the_pending_reply(self):
        packet = bytearray(REQUEST_MAGIC + REQUEST.pack(0, 0, INTERRUPTED))

        class Port:
            def read(self, count):
                if not packet:
                    raise serial.SerialException("test complete")
                result = bytes(packet[:count])
                del packet[:count]
                return result

        bridge = USBBridge(Port(), "token", 24000)
        bridge.pending_playback = "d" * 32
        with patch.object(bridge, "notify_playback") as notify:
            with self.assertRaises(serial.SerialException):
                bridge.run()
            notify.assert_called_once_with("d" * 32, False)
            self.assertIsNone(bridge.pending_playback)


if __name__ == "__main__":
    unittest.main()
