"""Exercise single-finger input on the X-S20 3.30 emulated rear LCD.

No other Python packages are needed. See docs/xs20-touch.md for setup.
"""

import argparse
from contextlib import chdir
from hashlib import sha256
from importlib.util import module_from_spec, spec_from_file_location
import json
from pathlib import Path
import struct
import sys
from tempfile import TemporaryDirectory
import zlib

KEYS = {
    "Q": "q_button",
    "ISO": "iso_button",
    "OK": "menu_ok_button",
    "BACK": "disp_back_button",
    "STICK": "focus_stick",
    **{s.upper(): "focus_stick." + s for s in ("left", "right", "down", "up")},
}


def advance(board, ms):
    target = board.now + ms * 1_000_000
    board.run_until(target, 1000)
    if board.now != target:
        raise RuntimeError(f"Stopped at {board.now}, expected {target}")


def frame(board):
    """Encode the rear LCD using only the standard library."""
    (pixels,) = [
        bytes(rgba)
        for index, _, w, h, rgba in board.display_frames()
        if (index, w, h) == (1, 960, 640)
    ]
    if len(pixels) != 960 * 640 * 4:
        raise RuntimeError("Incomplete LCD frame")

    def chunk(tag, data):
        return struct.pack(">I", len(data)) + tag + data + struct.pack(">I", zlib.crc32(tag + data))

    rows = b"".join(b"\0" + pixels[i : i + 3840] for i in range(0, len(pixels), 3840))
    header = struct.pack(">2I5B", 960, 640, 8, 6, 0, 0, 0)
    return b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", header) + chunk(b"IDAT", zlib.compress(rows)) + chunk(b"IEND", b"")


def reports(board):
    (bus,) = json.loads(board.device_states("xs20-touch-bus"))
    return bus["i2c"]["bus"]["reports"]


def command(board, request):
    if not isinstance(request, dict) or len(request) != 1:
        raise ValueError("Expected one key, tap or drag")
    kind, data = next(iter(request.items()))
    if kind == "key":
        key = KEYS[data]
        board.contact_input(key, None, False)
        try:
            advance(board, 100)
        finally:
            board.contact_input(key, None, True)
        advance(board, 520)
        return
    if kind not in ("tap", "drag") or not isinstance(data, list) or len(data) != (2 if kind == "tap" else 4):
        raise ValueError("Expected an LCD point or a pair of points")
    if any(type(v) is not int or not 0 <= v < (960, 640)[i % 2] for i, v in enumerate(data)):
        raise ValueError("Point outside the LCD")

    x, y = data[:2]
    if kind == "tap":
        board.touch_control("touch_screen", "tap", x, y)
        advance(board, 600)
        return
    u, v = data[2:]
    board.touch_control("touch_screen", "press", x, y)
    advance(board, 55)
    for step in range(1, 9):
        px = x + round((u - x) * step / 8)
        py = y + round((v - y) * step / 8)
        board.touch_control("touch_screen", "drag", px, py)
        advance(board, 27)
    board.touch_control("touch_screen", "release", u, v)
    advance(board, 430)


def check(board, out):
    out.mkdir(parents=True, exist_ok=False)
    before = frame(board)
    (out / "quick.png").write_bytes(before)
    print("Q menu ready", file=sys.stderr, flush=True)
    for name, request, expected in (
        ("timer", {"tap": [120, 518]}, 2),
        ("two-seconds", {"drag": [640, 443, 300, 443]}, 10),
    ):
        start = reports(board)
        command(board, request)
        count = reports(board) - start
        image = frame(board)
        (out / f"{name}.png").write_bytes(image)
        print(name, count, "reports", sha256(image).hexdigest(), flush=True)
        if count != expected or image == before:
            raise RuntimeError(f"Unexpected touch report count or unchanged LCD at {name}")
        before = image


def serve(board):
    """The viewer sends lines of JSON and receives length-prefixed PNG frames."""
    while True:
        image = frame(board)
        sys.stdout.buffer.write(struct.pack(">I", len(image)) + image)
        sys.stdout.buffer.flush()
        line = sys.stdin.buffer.readline()
        if not line:
            return
        request = json.loads(line)
        if request == {"quit": True}:
            return
        command(board, request)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--native", type=Path, required=True, help="Python extension from this branch")
    parser.add_argument("--dat", type=Path, required=True, help="X-S20 3.30 firmware update")
    parser.add_argument("--card", type=Path, required=True, help="Local simulated SD input directory")
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--check", type=Path, help="Write three LCD images to a new directory")
    mode.add_argument("--serve", action="store_true", help="Use the viewer protocol on stdin/stdout")
    args = parser.parse_args()
    out = args.check.resolve() if args.check else None
    if out and out.exists():
        parser.error("Choose a new output directory")
    spec = spec_from_file_location("fujimod._native", args.native.resolve(strict=True))
    if not spec or not spec.loader:
        parser.error("Cannot load the native module")
    native = module_from_spec(spec)
    spec.loader.exec_module(native)
    config = {
        "body": "xs20",
        "firmware": "3.30",
        "engine": "unicorn",
        "execution_policy": "interactive",
        "firmware_files": {"update": str(args.dat.resolve(strict=True))},
        "overlays": ["xs20-330-sd-card-start"],
        "sd_card": {"files": {
            name: {"source": str((args.card / name).resolve(strict=True))}
            for name in ("ffboot.bin", "marble_init.bin")
        }},
        "settings": {"language": "en", "setup": "done"},
        "boot_cache": False,
        "run_to_rec": False,
    }
    with TemporaryDirectory(prefix="xs20-touch-") as tmp, chdir(tmp):
        board = native.emulator.Board.open_camera(json.dumps(config))
        try:
            interfaces = json.loads(board.contact_driver_spec())["interfaces"]
            if not any(i["kind"] == "touch" and i["id"] == "touch_screen" for i in interfaces):
                raise RuntimeError("This build does not expose the X-S20 panel")
            for second in range(1, 6):
                advance(board, 1000)
                print("Boot", second, file=sys.stderr, flush=True)
            advance(board, 800)
            command(board, {"key": "Q"})
            if out:
                check(board, out)
            else:
                serve(board)
        finally:
            board.close()


if __name__ == "__main__":
    main()
