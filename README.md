# AFFBWheelGUI — Linux port

[![Russian Federation](https://raw.githubusercontent.com/stevenrskelton/flag-icon/master/png/16/country-4x3/ru.png "Russian Federation") Описание на русском](./README_RU.md)

A settings program for the [AFFBWheel](https://github.com/vsulako/AFFBWheel) DIY force-feedback wheel controller: steering wheel angle/range/center, 7 analog axes (throttle, brake, clutch, aux), 32 buttons with debounce, and all 13 DirectX force-feedback effect gains plus endstop settings.

This is a **Linux port of the original Delphi/VCL Windows application by [Sulako (vsulako)](https://github.com/vsulako)** — the author of both the GUI and the firmware. The port is a single Python file (`affbwheel_gui.py`) using PySide6 and raw `hidraw`, talks the same USB protocol as the original, and needs no compilation.

> The Linux port was written **entirely with the help of AI** — an AI coding agent translated the original Delphi program line by line and verified it on a real controller.

## Screenshots

`Inputs` tab — live steering and axis values, per-axis calibration, button tester:

![](/images/linux_inputs.png)

`Force Feedback` tab — effect gains, min/max/cut force, PWM bit depth, endstop:

![](/images/linux_forcefeedback.png)

## Running from scratch

### 1. Requirements

- Linux with a USB port for the controller (Arduino Leonardo flashed with the [AFFBWheel firmware](https://github.com/vsulako/AFFBWheel), USB ID `2341:8036`)
- Python 3.9+
- PySide6

### 2. Install PySide6

```sh
pip install PySide6
```

or on Arch Linux:

```sh
sudo pacman -S python-pyside6
```

### 3. Grant hidraw access

By default `/dev/hidraw*` nodes are `root:root` with mode `0600`, so the program cannot open the device. Install the bundled udev rule:

```sh
sudo cp 99-hidraw.rules /etc/udev/rules.d/
sudo udevadm control --reload
sudo udevadm trigger --subsystem-match=hidraw
```

(or just unplug and replug the controller). The rule sets mode `0660`, group `wheel`, plus the `uaccess` tag for the active local session.

### 4. Run

```sh
python3 affbwheel_gui.py
```

The program auto-discovers the controller by its `AFFBW` USB signature — no device path or arguments needed. To try the UI without hardware:

```sh
python3 affbwheel_gui.py --mock
```

### Notes

- Settings live in the controller's EEPROM. After changing values, press **Save settings to EEPROM**, otherwise they are lost on power-off.
- **Center (button)** / center button remembers the current steering position as center (until the controller is powered off again).
- Axis calibration (Min/Max/Center/Autolimit/Trim) works exactly as in the original Windows program — see the [original documentation](./README_RU.md) for a description of every setting.

## Original project

- **Original program (Windows, Delphi/VCL):** [vsulako/AFFBWheelGUI](https://github.com/vsulako/AFFBWheelGUI) — original author: **Sulako (Vasiliy)**
- **Firmware:** [vsulako/AFFBWheel](https://github.com/vsulako/AFFBWheel)
- **License:** MIT (see [LICENSE](./LICENSE))
- The original Delphi sources are kept in the [`AFFBWheelGUI/`](./AFFBWheelGUI) directory for reference.