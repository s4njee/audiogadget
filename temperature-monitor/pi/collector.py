"""Receive the three DS18B20 Bluetooth advertisements and log them to PostgreSQL."""

import asyncio
from dataclasses import dataclass
from datetime import datetime, timezone
import logging
import os
import struct

from bleak import BleakScanner
import psycopg


SERVICE_UUID = "3e8054be-87ed-429c-8133-1a1d422e3c11"
PAYLOAD = struct.Struct("<BBIHh")
LOCATIONS = {1: "outside", 2: "room", 3: "downstairs"}
INSERT = """
INSERT INTO temperature_readings
    (location, boot_id, sequence, temperature_raw, received_at, rssi_dbm)
VALUES (%s, %s, %s, %s, %s, %s)
ON CONFLICT (location, boot_id, sequence) DO NOTHING
"""
LOG = logging.getLogger("temperatures")


@dataclass(frozen=True)
class Reading:
    location: str
    boot_id: int
    sequence: int
    temperature_raw: int
    received_at: datetime
    rssi_dbm: int


def decode(payload: bytes, rssi: int):
    if len(payload) != PAYLOAD.size:
        return None
    version, node, boot_id, sequence, raw = PAYLOAD.unpack(payload)
    if version != 1 or node not in LOCATIONS or not -55 * 16 <= raw <= 125 * 16:
        return None
    return Reading(LOCATIONS[node], boot_id, sequence, raw, datetime.now(timezone.utc), rssi)


async def write_readings(queue, dsn):
    connection = None
    try:
        while True:
            reading = await queue.get()
            while True:
                try:
                    if connection is None or connection.closed:
                        connection = await psycopg.AsyncConnection.connect(
                            dsn, autocommit=True, connect_timeout=5
                        )
                    result = await connection.execute(INSERT, (
                        reading.location, reading.boot_id, reading.sequence,
                        reading.temperature_raw, reading.received_at, reading.rssi_dbm,
                    ))
                    if result.rowcount:
                        LOG.info("%-10s %7.2f °C (%d dBm)", reading.location,
                                 reading.temperature_raw / 16, reading.rssi_dbm)
                    break
                except (psycopg.OperationalError, psycopg.InterfaceError) as exc:
                    if connection is not None:
                        await connection.close()
                        connection = None
                    LOG.warning("PostgreSQL unavailable (%s), retrying in 5 s", type(exc).__name__)
                    await asyncio.sleep(5)
    finally:
        if connection is not None:
            await connection.close()


async def collect():
    queue = asyncio.Queue(maxsize=1024)
    last_queued = {}
    warned_full = False

    def on_advertisement(_device, data):
        nonlocal warned_full
        payload = data.service_data.get(SERVICE_UUID)
        if payload is None:
            return
        reading = decode(payload, data.rssi)
        if reading is None:
            return
        identity = reading.boot_id, reading.sequence
        if last_queued.get(reading.location) == identity:
            return
        try:
            queue.put_nowait(reading)
        except asyncio.QueueFull:
            if not warned_full:
                LOG.warning("Reading queue is full, waiting for PostgreSQL to catch up")
                warned_full = True
            return
        warned_full = False
        last_queued[reading.location] = identity

    dsn = os.environ.get("TEMPERATURE_DSN", "dbname=temperature_monitor")
    async with BleakScanner(detection_callback=on_advertisement):
        LOG.info("Listening for outside, room, and downstairs sensors")
        await write_readings(queue, dsn)


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s")
    try:
        asyncio.run(collect())
    except KeyboardInterrupt:
        pass
