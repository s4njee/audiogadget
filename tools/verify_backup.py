"""Check that a dump of the ESP32-S3 flash is complete and internally sane.

A backup you have never verified is not a backup. This parses the image
structurally instead of trusting the byte count:

  * flash size matches the chip
  * bootloader magic at 0x0
  * partition table at 0x8000, with entries that fit inside the image
  * every app partition carries a valid esp_app_desc_t (project/version/IDF)
  * prints sha256 so you can record it

    python3 tools/verify_backup.py factory_backup_16MB.bin --expect-size 0x1000000

Exit code 0 means the image is worth keeping.
"""

from __future__ import annotations

import argparse
import hashlib
import struct
import sys

PT_OFFSET = 0x8000
PT_MAGIC = b"\xaa\x50"
APP_DESC_OFFSET = 0x20  # esp_image_header_t (24 B) + first segment header (8 B)
APP_MAGIC = 0xABCD5432
BOOTLOADER_MAGIC = 0xE9

TYPES = {0x00: "app", 0x01: "data"}
APP_SUBTYPES = {0x00: "factory", 0x10: "ota_0", 0x11: "ota_1", 0x20: "test"}


def parse_partitions(blob: bytes):
    table = blob[PT_OFFSET : PT_OFFSET + 0xC00]
    parts = []
    for i in range(0, len(table), 32):
        entry = table[i : i + 32]
        if entry[:2] != PT_MAGIC:
            break
        ptype, subtype = entry[2], entry[3]
        offset, size = struct.unpack("<II", entry[4:12])
        label = entry[12:28].split(b"\x00")[0].decode("ascii", "replace")
        parts.append(
            {
                "type": ptype,
                "subtype": subtype,
                "offset": offset,
                "size": size,
                "label": label,
            }
        )
    return parts


def parse_app_desc(blob: bytes, base: int):
    """The descriptor sits 0x20 bytes into the image, not at its start.

    Offset 0x20 = esp_image_header_t (24 bytes) + first esp_image_segment_header_t
    (8 bytes). Looking at `base` itself yields a false "empty slot" on a perfectly
    good image, which is exactly the wrong answer for a backup verifier.
    """
    off = base + APP_DESC_OFFSET
    if off + 0x90 > len(blob):
        return None
    if struct.unpack("<I", blob[off : off + 4])[0] != APP_MAGIC:
        return None
    d = blob[off : off + 0x90]

    def field(a, b):
        return d[a:b].split(b"\x00")[0].decode("utf-8", "replace")

    return {
        "version": field(16, 48),
        "project": field(48, 80),
        "time": field(80, 96),
        "date": field(96, 112),
        "idf": field(112, 144),
    }


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="verify an ESP32 flash dump")
    ap.add_argument("image")
    ap.add_argument("--expect-size", default="0x1000000", help="hex, default 16 MiB")
    args = ap.parse_args(argv)

    blob = open(args.image, "rb").read()
    expect = int(args.expect_size, 0)
    ok = True

    print(f"file      : {args.image}")
    print(f"size      : {len(blob)} bytes ({len(blob) / 1024 / 1024:.2f} MiB)")
    print(f"sha256    : {hashlib.sha256(blob).hexdigest()}")

    if len(blob) != expect:
        print(f"FAIL: expected {expect} bytes ({expect / 1024 / 1024:.0f} MiB)")
        ok = False

    if blob[0] != BOOTLOADER_MAGIC:
        print(f"FAIL: no bootloader magic at 0x0 (got 0x{blob[0]:02x}, want 0xE9)")
        ok = False
    else:
        print("bootloader: present at 0x0 (0xE9)")

    parts = parse_partitions(blob)
    if not parts:
        print("FAIL: no valid partition table at 0x8000")
        return 1

    print(f"partitions: {len(parts)}")
    print(f"  {'label':<10} {'type':<6} {'offset':>10} {'size':>10}  detail")
    for p in parts:
        kind = TYPES.get(p["type"], f"0x{p['type']:02x}")
        if p["type"] == 0x00:
            kind += f"/{APP_SUBTYPES.get(p['subtype'], hex(p['subtype']))}"
        end = p["offset"] + p["size"]
        detail = ""
        if end > len(blob):
            detail = f"FAIL: runs past end of image ({end:#x} > {len(blob):#x})"
            ok = False
        if p["type"] == 0x00 and not detail:
            desc = parse_app_desc(blob, p["offset"])
            if desc:
                detail = (
                    f"{desc['project']} v{desc['version']} built {desc['date']} "
                    f"{desc['time']} on IDF {desc['idf']}"
                )
            elif p["offset"] < len(blob):
                erased = all(b == 0xFF for b in blob[p["offset"] : p["offset"] + 64])
                detail = (
                    "erased (0xFF, normal for an unused OTA slot)"
                    if erased
                    else "FAIL: app magic missing at +0x20 (corrupt image?)"
                )
                if not erased:
                    ok = False
        print(
            f"  {p['label']:<10} {kind:<10} {p['offset']:#010x} {p['size']:#010x}  {detail}"
        )

    print("PASS" if ok else "FAIL")
    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
