"""Verify a PCM capture is real audio (US-2.3).

Used to prove the stream path independently of the firmware: if this passes,
the host is serving valid audio and any silence on the desk is a device bug.

    # verify an existing capture
    python3 host/check_stream.py /tmp/ag.pcm --rate 24000

    # capture from a running pipeline, then verify
    python3 host/check_stream.py --capture http://127.0.0.1:8654/stream --seconds 5
"""

from __future__ import annotations

import argparse
import array
import sys
import urllib.request

SILENCE_THRESHOLD = 200  # |sample| below this counts as silence
CLIP_LEVEL = 32000


def capture(url: str, seconds: float, out: str) -> bytes:
    req = urllib.request.Request(url)
    buf = bytearray()
    with urllib.request.urlopen(req, timeout=seconds + 10) as resp:
        while len(buf) < seconds * 48000:  # loose upper bound, any rate
            chunk = resp.read(4096)
            if not chunk:
                break
            buf.extend(chunk)
    data = bytes(buf)
    with open(out, "wb") as fh:
        fh.write(data)
    print(f"captured {len(data)} bytes -> {out}")
    return data


def analyse(data: bytes, rate: int, channels: int = 1) -> int:
    frame = 2 * channels
    if len(data) % frame:
        print(f"warning: {len(data) % frame} trailing bytes, not whole frames")
    usable = data[: len(data) - (len(data) % frame)]
    samples = array.array("h")
    samples.frombytes(usable)
    if sys.byteorder == "big":
        samples.byteswap()

    if not samples:
        print("FAIL: empty capture")
        return 1

    peak = max(max(samples), -min(samples))
    nonsilent = sum(1 for s in samples if abs(s) > SILENCE_THRESHOLD)
    ratio = nonsilent / len(samples)
    seconds = len(samples) / channels / rate

    frames = len(samples) // channels
    clipped = sum(
        1
        for i in range(0, frames)
        if abs(samples[i * channels]) >= CLIP_LEVEL
    )

    print(f"  samples      : {len(samples)} ({seconds:.2f} s @ {rate} Hz, {channels} ch)")
    print(f"  peak         : {peak} ({20 * __import__('math').log10(max(peak, 1) / 32768):.1f} dBFS)")
    print(f"  non-silent   : {ratio * 100:.1f}%")
    print(f"  clipped      : {clipped} frames")

    ok = True
    if ratio < 0.05:
        print("FAIL: capture is almost entirely silent")
        ok = False
    if peak == 0:
        print("FAIL: digital silence (all zero samples)")
        ok = False
    if clipped:
        print("WARN: clipping detected, lower TTS/volume gain")
    if peak < 1000:
        print("WARN: very quiet, check ES8311 volume")
    print("PASS" if ok else "FAIL")
    return 0 if ok else 1


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="validate a PCM capture")
    ap.add_argument("file", nargs="?", help="raw s16le PCM file")
    ap.add_argument("--capture", help="URL to capture from before checking")
    ap.add_argument("--seconds", default=5.0, type=float)
    ap.add_argument("--rate", default=24000, type=int)
    ap.add_argument("--channels", default=1, type=int)
    args = ap.parse_args(argv)

    if args.capture:
        out = args.file or "capture.pcm"
        data = capture(args.capture, args.seconds, out)
    elif args.file:
        with open(args.file, "rb") as fh:
            data = fh.read()
    else:
        ap.error("need a file or --capture URL")

    return analyse(data, args.rate, args.channels)


if __name__ == "__main__":
    raise SystemExit(main())
