"""Tk client for xs20_touch.py, with an optional Linux backend under WSL."""

import argparse
from collections import deque
import json
from pathlib import Path
from queue import Empty, Queue
import struct
import subprocess
import sys
import threading
import tkinter as tk
from tkinter import ttk


def viewer_command():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--wsl", metavar="DISTRO", help="Windows only. Supply Linux paths for all three inputs")
    parser.add_argument("--native", required=True)
    parser.add_argument("--dat", required=True)
    parser.add_argument("--card", required=True)
    args = parser.parse_args()
    script = Path(__file__).resolve().with_name("xs20_touch.py")
    if args.wsl:
        if sys.platform != "win32" or not script.drive.endswith(":"):
            parser.error("Run the WSL client from a local Windows drive")
        path = f"/mnt/{script.drive[0].lower()}/" + "/".join(script.parts[1:])
        command = ["wsl.exe", "-d", args.wsl, "--exec", "python3", "-B", path]
    else:
        command = [sys.executable, "-B", str(script)]
    return [*command, "--native", args.native, "--dat", args.dat, "--card", args.card, "--serve"]


def serve(command, requests, replies):
    """Read framed PNGs off the Tk thread. Only one request is outstanding."""
    tail = deque(maxlen=3)
    try:
        proc = subprocess.Popen(
            command, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
    except OSError as exc:
        replies.put({"closed": True, "status": str(exc)})
        return

    def read_output():
        try:
            with proc.stdout:
                while header := proc.stdout.read(4):
                    (size,) = struct.unpack(">I", header)
                    if not 8 <= size <= 4 * 1024 * 1024:
                        raise ValueError("Invalid LCD frame length")
                    image = proc.stdout.read(size)
                    if len(image) != size:
                        raise ValueError("Incomplete LCD frame")
                    replies.put({"status": "Ready · click or drag on the LCD", "png": image})
        except (OSError, ValueError, struct.error) as exc:
            tail.append(str(exc))
        finally:
            requests.put(None)

    def read_errors():
        with proc.stderr:
            for raw in proc.stderr:
                line = raw.decode("utf-8", errors="replace").strip()
                if line.startswith("Boot "):
                    replies.put({"status": f"Starting emulator · {line}/5"})
                elif line:
                    tail.append(line[-240:])

    readers = [threading.Thread(target=f, daemon=True) for f in (read_output, read_errors)]
    for reader in readers:
        reader.start()
    try:
        with proc.stdin:
            while (request := requests.get()) is not None:
                proc.stdin.write(json.dumps(request).encode() + b"\n")
                proc.stdin.flush()
                if request.get("quit"):
                    break
    except OSError as exc:
        tail.append(str(exc))
    try:
        proc.wait(timeout=4)
    except subprocess.TimeoutExpired:
        proc.kill()
        proc.wait()
    for reader in readers:
        reader.join(timeout=0.3)
    detail = " · ".join(list(tail)[-2:])
    replies.put({"closed": True, "status": f"Emulator stopped ({proc.returncode}) {detail}"})


class Viewer:
    def __init__(self, root, command):
        self.root = root
        self.requests, self.replies = Queue(), Queue()
        self.origin = self.photo = None
        self.closing = self.closed = False
        root.title("X-S20 · LCD touch")
        root.resizable(False, False)
        root.protocol("WM_DELETE_WINDOW", self.close)
        root.bind("<Escape>", self.close)
        self.scale = 2 if root.winfo_screenwidth() < 980 or root.winfo_screenheight() < 760 else 1
        width, height = 960 // self.scale, 640 // self.scale
        self.lcd = tk.Canvas(root, width=width, height=height, bg="#14171a",
                             highlightthickness=0, borderwidth=0)
        self.lcd.pack()
        self.frame = self.lcd.create_image(0, 0, anchor="nw")
        self.lcd.bind("<ButtonPress-1>", self.press)
        self.lcd.bind("<ButtonRelease-1>", self.release)
        bar = ttk.Frame(root, padding=5)
        bar.pack(fill="x")
        self.buttons = []
        for key, label, shortcut in (
            ("Q", "Q", "q"), ("ISO", "ISO", "i"), ("BACK", "Back", "BackSpace"),
            ("OK", "OK", "Return"), ("LEFT", "←", "Left"), ("UP", "↑", "Up"),
            ("DOWN", "↓", "Down"), ("RIGHT", "→", "Right"), ("STICK", "Stick", "space"),
        ):
            def send_key(event=None, key=key):
                self.send({"key": key})
                return "break"
            button = ttk.Button(bar, text=label, width=4, command=send_key, takefocus=False)
            button.pack(side="left", expand=True, fill="x", padx=1)
            self.buttons.append(button)
            root.bind(f"<Key-{shortcut}>", send_key)
        ttk.Button(bar, text="Exit", width=5, command=self.close).pack(side="right", padx=2)
        self.status = tk.StringVar(value="Starting emulator…")
        ttk.Label(root, textvariable=self.status, padding=(8, 3, 8, 7),
                  wraplength=width - 16).pack(fill="x")
        self.set_busy(True)
        threading.Thread(target=serve, args=(command, self.requests, self.replies),
                         daemon=True).start()
        root.after(30, self.poll)

    def set_busy(self, busy):
        self.busy = busy
        self.origin = None
        for button in self.buttons:
            button.configure(state="disabled" if busy else "normal")
        self.lcd.configure(cursor="arrow" if self.closed else "watch" if busy else "crosshair")

    def send(self, request):
        if not self.busy and not self.closing:
            self.set_busy(True)
            self.status.set("Waiting for the emulator…")
            self.requests.put(request)

    def point(self, event):
        return max(0, min(959, event.x * self.scale)), max(0, min(639, event.y * self.scale))

    def press(self, event):
        if self.photo and not self.busy and not self.closing:
            self.origin = self.point(event)

    def release(self, event):
        if self.origin is None:
            return
        x, y = self.origin
        u, v = self.point(event)
        if max(abs(u-x), abs(v-y)) < 4:
            self.send({"tap": [x, y]})
        else:
            self.send({"drag": [x, y, u, v]})

    def poll(self):
        try:
            while True:
                reply = self.replies.get_nowait()
                self.closed = bool(reply.get("closed"))
                if self.closing:
                    if self.closed:
                        self.root.destroy()
                        return
                    continue
                self.status.set(reply["status"])
                if reply.get("png"):
                    try:
                        photo = tk.PhotoImage(data=reply["png"], format="png")
                        if (photo.width(), photo.height()) != (960, 640):
                            raise ValueError("Expected a 960 × 640 LCD image")
                        self.photo = photo if self.scale == 1 else photo.subsample(self.scale)
                        self.lcd.itemconfigure(self.frame, image=self.photo)
                    except (tk.TclError, ValueError) as exc:
                        self.photo = None
                        self.lcd.itemconfigure(self.frame, image="")
                        self.status.set(f"Unable to display LCD. {exc}")
                # Startup progress messages arrive before the first LCD frame.
                self.set_busy(self.closed or self.photo is None)
                if self.closed:
                    return
        except Empty:
            self.root.after(30, self.poll)

    def close(self, event=None):
        if self.closed:
            self.root.destroy()
        elif not self.closing:
            self.closing = True
            self.root.withdraw()
            self.requests.put({"quit": True})
            self.root.after(5500, self.root.destroy)


if __name__ == "__main__":
    backend = viewer_command()
    window = tk.Tk()
    Viewer(window, backend)
    window.mainloop()
