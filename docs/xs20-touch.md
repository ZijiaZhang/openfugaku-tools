# X-S20 3.30 touch emulator

This branch adds a single contact to the X-S20 rear LCD in the native XP5 emulator. Try the stock Q menu with a mouse or send touch events through the Python API. The example runs locally with your own X-S20 3.30 update. It uses a virtual card and needs no camera.

## Build on Linux or WSL

Use Python 3.11 or newer and the Rust toolchain pinned by this checkout. Install Git, a C/C++ toolchain, CMake, Ninja, pkg-config and the development packages for OpenSSL and libudev. Run these commands at the repository root. Set `DAT` to an absolute path on your computer.

```sh
git submodule update --init --depth=1 crates/emulator-cpu-unicorn/vendor/unicorn
cargo build --release --locked -p fujimod-python-module --no-default-features --features emulator
cargo build --release --locked -p fujimod-recovery --no-default-features --bin fujimod-sd-card

DAT=/path/to/FWUP0031.DAT
NATIVE="$PWD/target/release/lib_native.so"
WORK=$(mktemp -d)
CARD="$WORK/card"
target/release/fujimod-sd-card sd-boot-v1-startup xs20-330 "$DAT" "$CARD"
python3 scripts/emulator/xs20_touch.py --native "$NATIVE" --dat "$DAT" --card "$CARD" --check "$WORK/screens"
```

The check cold-boots the English stock UI, presses Q, taps the self-timer tile at (120, 518) and drags left across its options. It checks the completed I²C reads and LCD changes. Inspect `quick.png`, `timer.png` and `two-seconds.png` in the new output directory to confirm the selected values. The tap should open SELF-TIMER at OFF. The drag should highlight 2 SEC.

The inputs and generated SD files stay outside the repository. The SD handoff is inferred from the existing XP5 implementation and [issue #1068](https://github.com/openfugaku/openfugaku-tools/issues/1068). It models execution from the SD handoff, including assumed memory-controller readiness. Boot ROM card selection is untested. Start a fresh session when switching from older builds.

## Interactive LCD

On a Linux desktop with Tk installed, use the same inputs.

```sh
python3 scripts/emulator/xs20_lcd.py --native "$NATIVE" --dat "$DAT" --card "$CARD"
```

For Windows, build in WSL and run the Tk client from a Windows checkout of the same branch. Supply the distribution name and absolute Linux paths to your inputs. The Windows drive must be mounted under `/mnt` in WSL.

```powershell
python scripts/emulator/xs20_lcd.py --wsl Ubuntu-24.04 --native /path/to/lib_native.so --dat /path/to/FWUP0031.DAT --card /path/to/card
```

A cold start can take several minutes. Wait for the Q menu. Click FINE to open IMAGE QUALITY. Hold the mouse button and release it elsewhere to send a straight drag. Each action requests a new frame. The client waits for that frame before accepting more input. Use the arrow keys, Enter, Backspace, Q, I or Space for the joystick, OK, Back, quick menu, ISO and joystick click. Esc closes the client.

## Device model

The board supplies a `touch_screen` interface with zero-based LCD coordinates from (0, 0) through (959, 639). For an open Python board, use `board.touch_control("touch_screen", "tap", 600, 285)` and advance virtual time. A drag uses `press`, one or more `drag` updates, and `release`, advancing between samples. See [the example](../scripts/emulator/xs20_touch.py).

The [touch bus](../crates/emulator-xp5-board/src/board/xs20_touch.rs) reports a contact at I²C2 address 0x24. Each 26-byte read latches a one-based position at START. GPIO 0.2 starts low and pulses on contact changes. The model assumes 90 μs per byte on this bus, a 5 ms data-ready pulse and a 90 ms tap. These are simulation timings. Only the panel is attached to this bus. Multi-touch, pressure, power management and other firmware versions are untested. The browser UI is unchanged.

The approach was inspired by [Junsudo’s GFX100RF live input](https://github.com/Junsudo/fujimod/commit/d61a0de10d2e28efa027f9a5c9ac2829b0fc467d). X-S20 uses a different report format. Each simulated board owns its input queue. The example sends contact events without modifying guest memory.

```sh
cargo test --release --locked -p fujimod-emulator-xp5-board --lib --no-default-features
```
