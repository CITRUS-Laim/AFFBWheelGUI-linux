#!/usr/bin/env python3
"""AFFBWheel settings GUI - Linux port of the Delphi/VCL original.

Protocol: raw HID over /dev/hidraw*.
  output report 0x0F: [cmd:u8][arg1:i16][arg2:i16][arg3:i16] (+padding to 18 bytes)
  input  report 0x10: [repType:u8][repIndex:i16][data:28 bytes]  (32 bytes total)

Usage:
  python3 affbwheel_gui.py           # real device via hidraw
  python3 affbwheel_gui.py --mock    # virtual device, no hardware needed
"""

import argparse
import glob
import math
import os
import struct
import sys
import threading
import time

from PySide6.QtCore import Qt, QObject, QTimer, Signal
from PySide6.QtGui import QColor, QPainter, QPen
from PySide6.QtWidgets import (
    QApplication, QCheckBox, QComboBox, QGridLayout, QGroupBox, QHBoxLayout,
    QLabel, QLineEdit, QPushButton, QScrollArea, QSlider, QTabWidget,
    QVBoxLayout, QWidget,
)

# ---------------------------------------------------------------- protocol ---

CMD_REPORT_ID = 0x0F
DATA_REPORT_ID = 0x10

CMD_GET_VER = 1
CMD_GET_STEER = 2
CMD_GET_ANALOG = 3
CMD_GET_BUTTONS = 4
CMD_GET_GAINS = 5
CMD_GET_MISC = 6

CMD_SET_RANGE = 10
CMD_SET_AALIMITS = 11
CMD_SET_AACENTER = 12
CMD_SET_AADZ = 13
CMD_SET_AAAUTOLIM = 14
CMD_SET_CENTERBTN = 15
CMD_SET_DEBOUNCE = 16
CMD_SET_GAIN = 17
CMD_SET_MISC = 18
CMD_SET_ODTRIM = 19

MISC_MAXVD = 0
MISC_MAXVF = 1
MISC_MAXACC = 2
MISC_MINF = 3
MISC_MAXF = 4
MISC_CUTF = 5
MISC_FFBBD = 6
MISC_ENDSTOP = 7

CMD_EELOAD = 20
CMD_EESAVE = 21
CMD_DEFAULT = 22
CMD_CENTER = 23

INPUT_REPORT_LEN = 32
OUTPUT_REPORT_LEN = 18
FEATURE_REPORT_LEN = 5

ANALOG_TITLES = [
    "Axis #1 (Y - Accelerator)",
    "Axis #2 (Z - Brake)",
    "Axis #3 (rX - Clutch)",
    "Axis #4 (rY - Aux1)",
    "Axis #5 (rZ - Aux2)",
    "Axis #6 (Slider - Aux3)",
    "Axis #7 (Dial - Aux4)",
]

GAIN_TITLES = [
    "All", "Constant", "Ramp", "Square", "Sine", "Triangle",
    "Sawtooth Up", "Sawtooth Down", "Spring", "Damper", "Inertia",
    "Friction", "Endstop",
]

STEER_RANGES = ["180", "270", "360", "540", "720", "900", "1080"]

FFB_BD_ITEMS = [
    "8bit, 31.25 kHz", "9bit, 15.625 kHz", "10bit, 7.8 kHz",
    "11bit, 3.9 kHz", "12bit, 1.95 kHz", "13bit, 0.97 khz", "14bit, 0.48 kHz",
]

BIT_TRIM_ITEMS = ["none", "1 bit (/2)", "2 bit (/4)", "3 bit (/8)",
                  "4 bit (/16)", "5 bit (/32)", "6 bit (/64)", "7 bit (/128)"]

CL_HOTLIGHT = QColor(0xFF, 0x8A, 0x00)
CL_BTNFACE = QColor(0xF0, 0xF0, 0xF0)
CL_CENTERBTN = QColor(0xF8, 0xB9, 0x63)

# ------------------------------------------------------------ report decode ---

def parse_version(data):
    vid = data[0:6].split(b"\x00")[0]
    ver = data[6:18].split(b"\x00")[0].decode(errors="replace")
    return vid, ver


def parse_steer(data):
    raw, val, rng, vel, acc = struct.unpack_from("<ihhhh", data)
    return raw, val, rng, vel, acc


def parse_analog(data):
    raw, val, amin, amax, center, dz, autolim, hascenter, outdis, bittrim = \
        struct.unpack_from("<hhhhhhBBBB", data)
    return dict(raw=raw, val=val, min=amin, max=amax, center=center,
                deadzone=dz, autolimit=autolim, hascenter=hascenter,
                output_disabled=outdis, bittrim=bittrim)


def parse_buttons(data):
    buttons, centerbtn, debounce = struct.unpack_from("<ibB", data)
    return buttons, centerbtn, debounce


def parse_gains(data):
    return struct.unpack_from("<13h", data)


def parse_misc(data):
    vals = struct.unpack_from("<hhhhhh", data)
    ffbBD = data[12]
    off, width = struct.unpack_from("<hh", data, 13)
    return dict(maxVD=vals[0], maxVF=vals[1], maxAcc=vals[2],
                minF=vals[3], maxF=vals[4], cutF=vals[5],
                ffbBD=ffbBD, endstopOffset=off, endstopWidth=width)


# ------------------------------------------------------- hidraw descriptor ---

def descriptor_report_sizes(desc):
    """Walk a HID report descriptor.
    Returns (usages, {(kind, report_id): data_bytes}) with per-report-ID
    totals summed across items (kind in 'in'/'out'/'feat')."""
    usages = set()
    sizes = {}
    usage_page = 0
    rsize = rcount = rid = 0
    i = 0
    n = len(desc)
    while i < n:
        prefix = desc[i]
        isize = prefix & 0x03
        if isize == 3:
            isize = 4
        typ = (prefix >> 2) & 0x03
        tag = (prefix >> 4) & 0x0F
        payload = desc[i + 1:i + 1 + isize]
        i += 1 + isize
        if len(payload) < isize:
            break
        if typ == 0:  # main item
            kind = {0x8: "in", 0x9: "out", 0xB: "feat"}.get(tag)
            if kind:
                key = (kind, rid)
                sizes[key] = sizes.get(key, 0) + rsize * rcount / 8
        elif typ == 1:  # global item
            if tag == 0x0:
                usage_page = int.from_bytes(payload, "little")
            elif tag == 0x7:
                rsize = payload[0]
            elif tag == 0x8:
                rid = int.from_bytes(payload, "little")
            elif tag == 0x9:
                rcount = int.from_bytes(payload, "little")
        elif typ == 2:  # local item
            if tag == 0x0 and payload:
                usages.add((usage_page, int.from_bytes(payload, "little")))
    return usages, sizes


def looks_like_affbwheel(desc):
    """Match the AFFBWheel command channel: joystick usage, custom output
    report 0x0F (cmd + 3 x i16) and input report 0x10 (31 data bytes)."""
    try:
        usages, sizes = descriptor_report_sizes(desc)
    except Exception:
        return True  # unreadable descriptor -> let the AFFBW probe decide
    if not any(u == 0x04 for _, u in usages):
        return False
    return (int(sizes.get(("in", 0x10), 0)) == INPUT_REPORT_LEN - 1 and
            sizes.get(("out", 0x0F), 0) >= 7)


# ----------------------------------------------------------------- devices ---

HIDIOCGRAWINFO = 0x800C4803
HIDIOCGRAWNAME = 0x80404804


class HidDevice:
    def __init__(self, path):
        import fcntl
        self.path = path
        self.fd = os.open(path, os.O_RDWR | os.O_NONBLOCK)
        try:
            info = fcntl.ioctl(self.fd, HIDIOCGRAWINFO, b"\x00" * 12)
            _, self.vid, self.pid = struct.unpack("<III", info)
        except OSError:
            self.vid = self.pid = 0
        try:
            name = fcntl.ioctl(self.fd, HIDIOCGRAWNAME, b"\x00" * 64)
            name = name.split(b"\x00")[0].decode(errors="replace")
        except OSError:
            name = ""
        if not name:
            name = "Device VID=%04x PID=%04x" % (self.vid, self.pid)
        self.name = name
        self._alive = True
        self._thread = None

    def start(self, callback):
        def loop():
            import select
            while self._alive:
                try:
                    r, _, _ = select.select([self.fd], [], [], 0.2)
                    if not r:
                        continue
                    buf = os.read(self.fd, 64)
                except OSError:
                    break
                if buf:
                    callback(self.path, buf)
        self._thread = threading.Thread(target=loop, daemon=True)
        self._thread.start()

    def write_command(self, command, a1=0, a2=0, a3=0):
        payload = struct.pack("<BBhhh", CMD_REPORT_ID, command, a1, a2, a3)
        try:
            os.write(self.fd, payload)
        except OSError:
            pass

    def stop(self):
        self._alive = False
        if self._thread:
            self._thread.join(timeout=1)
        try:
            os.close(self.fd)
        except OSError:
            pass


class MockDevice:
    """Virtual AFFBWheel for testing without hardware."""

    def __init__(self):
        self.name = "MOCK AFFBWheel"
        self.path = "mock"
        self._responses = []
        self._t0 = time.time()
        self.gains = [512] * 13
        self.misc = dict(maxVD=1000, maxVF=1000, maxAcc=1000, minF=500,
                         maxF=8000, cutF=16383, ffbBD=9, endstopOffset=100,
                         endstopWidth=500)
        self.axes = []
        for i in range(7):
            self.axes.append(dict(min=-32000 if i == 0 else -500,
                                  max=32000 if i == 0 else 500,
                                  center=-32768 if i == 0 else 0,
                                  dz=20, autolimit=0, hascenter=1 if i == 0 else 0,
                                  outdis=0, bittrim=0))
        self.buttons_mask = 0
        self.center_btn = -1
        self.debounce = 0
        self.steer_range = 900

    def _report(self, rep_type, rep_index, data):
        body = struct.pack("<Bh", rep_type, rep_index) + data
        body += b"\x00" * (INPUT_REPORT_LEN - 1 - len(body))
        self._responses.append(bytes([DATA_REPORT_ID]) + body)

    def write_command(self, command, a1=0, a2=0, a3=0):
        t = time.time() - self._t0
        if command == CMD_GET_VER:
            self._report(CMD_GET_VER, 0, b"AFFBW\x00" + b"mock 1.0" + b"\x00" * 4)
        elif command == CMD_GET_STEER:
            val = int(20000 * math.sin(t * 1.3))
            raw = int(val * 1.4)
            vel = int(3000 * math.cos(t * 1.3))
            acc = int(4000 * -math.sin(t * 1.3))
            self._report(CMD_GET_STEER, 0,
                         struct.pack("<ihhhh", raw, val, self.steer_range, vel, acc))
        elif command == CMD_GET_ANALOG:
            ax = self.axes[a1]
            if ax["hascenter"]:
                val = int(20000 * math.sin(t * 0.9 + a1))
            else:
                val = -32768 + int((math.sin(t * 0.9 + a1) * 0.5 + 0.5) * 65535)
            self._report(CMD_GET_ANALOG, a1, struct.pack(
                "<hhhhhhBBBB", max(-32768, min(32767, val + a1 * 7)), val,
                ax["min"], ax["max"],
                ax["center"], ax["dz"], ax["autolimit"], ax["hascenter"],
                ax["outdis"], ax["bittrim"]))
        elif command == CMD_GET_BUTTONS:
            self.buttons_mask = (int(t * 4) % 32) << (int(t * 4) % 32)
            self._report(CMD_GET_BUTTONS, 0,
                         struct.pack("<ibB", self.buttons_mask, self.center_btn,
                                     self.debounce))
        elif command == CMD_GET_GAINS:
            self._report(CMD_GET_GAINS, 0, struct.pack("<13h", *self.gains))
        elif command == CMD_GET_MISC:
            m = self.misc
            self._report(CMD_GET_MISC, 0, struct.pack(
                "<6hBhh", m["maxVD"], m["maxVF"], m["maxAcc"], m["minF"],
                m["maxF"], m["cutF"], m["ffbBD"], m["endstopOffset"],
                m["endstopWidth"]))
        elif command == CMD_SET_RANGE:
            self.steer_range = a1
        elif command == CMD_SET_AALIMITS:
            self.axes[a1]["min"], self.axes[a1]["max"] = a2, a3
        elif command == CMD_SET_AACENTER:
            self.axes[a1]["center"] = a2
        elif command == CMD_SET_AADZ:
            self.axes[a1]["dz"] = a2
        elif command == CMD_SET_AAAUTOLIM:
            self.axes[a1]["autolimit"] = a3
        elif command == CMD_SET_ODTRIM:
            self.axes[a1]["outdis"] = a2
            self.axes[a1]["bittrim"] = a3
        elif command == CMD_SET_CENTERBTN:
            self.center_btn = a1
        elif command == CMD_SET_DEBOUNCE:
            self.debounce = a1
        elif command == CMD_SET_GAIN:
            self.gains[a1] = a2
        elif command == CMD_SET_MISC:
            key = {MISC_MAXVD: "maxVD", MISC_MAXVF: "maxVF", MISC_MAXACC: "maxAcc",
                   MISC_MINF: "minF", MISC_MAXF: "maxF", MISC_CUTF: "cutF",
                   MISC_FFBBD: "ffbBD", MISC_ENDSTOP: "endstop"}[a1]
            if key == "endstop":
                self.misc["endstopOffset"], self.misc["endstopWidth"] = a2, a3
            else:
                self.misc[key] = a2

    def poll_responses(self):
        out, self._responses = self._responses, []
        return out


class DeviceBridge(QObject):
    data = Signal(str, bytes)


# ----------------------------------------------------------- custom widgets ---

class BarWidget(QWidget):
    """Value bar: unipolar (0..100%) or bipolar (-100%..+100% from center)."""

    def __init__(self, bipolar=True, parent=None):
        super().__init__(parent)
        self.setFixedHeight(17)
        self.setMinimumWidth(120)
        self.bipolar = bipolar
        self.has_center = bipolar
        self.value = 0
        self.disabled = False

    def set_state(self, value, has_center, disabled):
        self.value = value
        self.has_center = has_center
        self.disabled = disabled
        self.update()

    def paintEvent(self, _ev):
        p = QPainter(self)
        w, h = self.width(), self.height()
        p.fillRect(0, 0, w, h, CL_BTNFACE)
        if not self.disabled:
            p.setPen(Qt.NoPen)
            p.setBrush(CL_HOTLIGHT)
            if self.has_center:
                mid = w // 2
                fill = int(w * abs(self.value) / 65536)
                x = mid if self.value >= 0 else mid - fill
                p.drawRect(x, 0, fill, h)
            else:
                fill = int(w * (self.value + 32768) / 65536)
                p.drawRect(0, 0, fill, h)
        p.setPen(QPen(QColor(0xA0, 0xA0, 0xA0)))
        p.setBrush(Qt.NoBrush)
        p.drawRect(0, 0, w - 1, h - 1)


class WheelWidget(QWidget):
    def __init__(self, parent=None):
        super().__init__(parent)
        self.setFixedSize(48, 48)
        self.range = 900
        self.pos = 0

    def set_state(self, rng, pos):
        self.range = rng
        self.pos = pos
        self.update()

    def paintEvent(self, _ev):
        p = QPainter(self)
        p.setRenderHint(QPainter.Antialiasing)
        w, h = self.width(), self.height()
        p.setBrush(Qt.NoBrush)
        p.setPen(QPen(Qt.black, 1))
        p.drawEllipse(1, 1, w - 2, h - 2)
        angle = (self.range / 2) * self.pos / 32768
        cx, cy = w / 2, h / 2
        radius = h / 2 - 1
        for a in (angle - 10, angle + 90, angle + 190):
            rad = math.radians(a)
            p.drawLine(int(cx), int(cy),
                       int(cx + radius * math.cos(rad)),
                       int(cy + radius * math.sin(rad)))


class LabeledEdit(QWidget):
    """Label on the left + line edit (like TLabeledEdit with lpLeft)."""

    def __init__(self, caption, parent=None, width=57, readonly=False,
                 editable=True):
        super().__init__(parent)
        lay = QHBoxLayout(self)
        lay.setContentsMargins(0, 0, 0, 0)
        lay.setSpacing(4)
        self.label = QLabel(caption)
        self.edit = QLineEdit()
        self.edit.setFixedWidth(width)
        self.edit.setAlignment(Qt.AlignRight)
        self.edit.setReadOnly(readonly)
        if not editable:
            self.edit.setFrame(False)
            self.edit.setStyleSheet("background: transparent;")
        lay.addWidget(self.label)
        lay.addWidget(self.edit)

    def text(self):
        return self.edit.text()

    def setText(self, s):
        self.edit.setText(s)

    def setEnabled(self, b):
        super().setEnabled(b)
        self.edit.setEnabled(b)

    def hasFocus(self):
        return self.edit.hasFocus()

    def value(self, default=0):
        try:
            return int(self.edit.text())
        except ValueError:
            return default


# ------------------------------------------------------------------- frames ---

class AnalogAxisFrame(QGroupBox):
    def __init__(self, axis_num, title, on_send):
        super().__init__(title)
        self.axis_num = axis_num
        self.send = on_send
        self._updating = False

        grid = QGridLayout(self)
        grid.setContentsMargins(8, 4, 8, 4)
        grid.setHorizontalSpacing(8)
        grid.setVerticalSpacing(4)

        self.bar = BarWidget(bipolar=True)
        self.percent = QLabel("0%")
        self.percent.setFixedWidth(40)
        self.percent.setAlignment(Qt.AlignRight)
        self.raw = LabeledEdit("Raw:", width=55, readonly=True)
        self.val = LabeledEdit("Value:", width=55, readonly=True)

        self.min = LabeledEdit("Min:")
        self.max = LabeledEdit("Max:")
        self.center = LabeledEdit("Center:")
        self.deadzone = LabeledEdit("Deadzone:")
        self.autolimit = QCheckBox("Autolimit")
        self.hascenter = QCheckBox("Has center")
        self.outdis = QCheckBox("Output disabled")
        self.trim = QComboBox()
        self.trim.addItems(BIT_TRIM_ITEMS)

        grid.addWidget(self.bar, 0, 1)
        grid.addWidget(self.percent, 0, 2)
        grid.addWidget(self.raw, 0, 3)
        grid.addWidget(self.val, 1, 3)

        grid.addWidget(self.min, 1, 0)
        grid.addWidget(self.max, 2, 0)
        grid.addWidget(self.center, 1, 4)
        grid.addWidget(self.deadzone, 2, 4)

        grid.addWidget(self.autolimit, 3, 0)
        grid.addWidget(self.hascenter, 3, 1)
        grid.addWidget(self.outdis, 3, 2)
        grid.addWidget(self.trim, 3, 3)

        self.setMinBtn = _mk_button("Set Min")
        self.setCenterBtn = _mk_button("Set Center")
        self.setMaxBtn = _mk_button("Set Max")
        grid.addWidget(self.setMinBtn, 4, 0)
        grid.addWidget(self.setCenterBtn, 4, 1)
        grid.addWidget(self.setMaxBtn, 4, 2)

        # wiring
        self.min.edit.textEdited.connect(self._on_min)
        self.max.edit.textEdited.connect(self._on_max)
        self.center.edit.textEdited.connect(self._on_center)
        self.deadzone.edit.textEdited.connect(self._on_dz)
        self.autolimit.clicked.connect(self._on_autolimit)
        self.hascenter.clicked.connect(self._on_hascenter)
        self.outdis.clicked.connect(self._on_outdis)
        self.trim.activated.connect(self._on_trim)
        self.setMinBtn.clicked.connect(self._set_min)
        self.setMaxBtn.clicked.connect(self._set_max)
        self.setCenterBtn.clicked.connect(self._set_center)

    # -- data updates (guarded) --
    def apply_report(self, r):
        self._updating = True
        try:
            if not self.raw.hasFocus():
                self.raw.setText(str(r["raw"]))
            if not self.val.hasFocus():
                self.val.setText(str(r["val"]))
            if not self.min.hasFocus():
                self.min.setText(str(r["min"]))
            if not self.max.hasFocus():
                self.max.setText(str(r["max"]))
            if not self.center.hasFocus():
                self.center.setText(str(r["center"]))
            if not self.deadzone.hasFocus():
                self.deadzone.setText(str(r["deadzone"]))
            if not self.outdis.hasFocus():
                self.outdis.setChecked(r["output_disabled"] > 0)
            if not self.trim.hasFocus():
                self.trim.setCurrentIndex(r["bittrim"])
            if not self.autolimit.hasFocus():
                self.autolimit.setChecked(r["autolimit"] > 0)
            if not self.hascenter.hasFocus():
                self.hascenter.setChecked(r["hascenter"] > 0)
            self.min.edit.setReadOnly(r["autolimit"] > 0)
            self.max.edit.setReadOnly(r["autolimit"] > 0)
            self.center.setEnabled(r["hascenter"] > 0)
            self.deadzone.setEnabled(r["hascenter"] > 0)
            self.bar.set_state(r["val"], r["hascenter"] > 0,
                               r["output_disabled"] > 0)
            if r["output_disabled"] > 0:
                self.percent.setText("0%")
            elif r["hascenter"] > 0:
                self.percent.setText("%d%%" % round(r["val"] * 100 / 32768))
            else:
                self.percent.setText("%d%%" % round((r["val"] + 32768) * 100 / 65536))
        finally:
            self._updating = False

    # -- user actions --
    def _on_min(self):
        v = self.min.value()
        if -32767 <= v < 32767 and v <= self.max.value():
            self.send(CMD_SET_AALIMITS, self.axis_num, v, self.max.value())

    def _on_max(self):
        v = self.max.value()
        if -32767 <= v < 32767 and v >= self.min.value():
            self.send(CMD_SET_AALIMITS, self.axis_num, self.min.value(), v)

    def _on_center(self):
        v = self.center.value()
        if (-32767 <= v < 32767 and v < self.max.value()
                and v > self.min.value()):
            self.send(CMD_SET_AACENTER, self.axis_num, v)

    def _on_dz(self):
        v = self.deadzone.value()
        if -32767 <= v < 32767:
            self.send(CMD_SET_AADZ, self.axis_num, v)

    def _on_autolimit(self):
        self.send(CMD_SET_AAAUTOLIM, self.axis_num,
                  1 if self.autolimit.isChecked() else 0)

    def _on_hascenter(self):
        if self.hascenter.isChecked():
            self.send(CMD_SET_AACENTER, self.axis_num, self.center.value())
        else:
            self.send(CMD_SET_AACENTER, self.axis_num, -32768)

    def _on_outdis(self):
        self.send(CMD_SET_ODTRIM, self.axis_num,
                  1 if self.outdis.isChecked() else 0, self.trim.currentIndex())

    def _on_trim(self):
        self.send(CMD_SET_ODTRIM, self.axis_num,
                  1 if self.outdis.isChecked() else 0, self.trim.currentIndex())

    def _set_min(self):
        if self.raw.value() < self.max.value():
            self.send(CMD_SET_AALIMITS, self.axis_num, self.raw.value(),
                      self.max.value())

    def _set_max(self):
        if self.min.value() < self.raw.value():
            self.send(CMD_SET_AALIMITS, self.axis_num, self.min.value(),
                      self.raw.value())

    def _set_center(self):
        if (self.min.value() < self.raw.value() < self.max.value()):
            self.send(CMD_SET_AACENTER, self.axis_num, self.raw.value())


def _mk_button(text):
    return QPushButton(text)


class GainFrame(QWidget):
    def __init__(self, index, title, on_send):
        super().__init__()
        self.index = index
        self.send = on_send

        lay = QHBoxLayout(self)
        lay.setContentsMargins(4, 0, 4, 0)
        self.title = QLabel(title)
        f = self.title.font()
        f.setBold(True)
        self.title.setFont(f)
        self.title.setFixedWidth(110)
        self.value = QLineEdit("0")
        self.value.setFixedWidth(53)
        self.value.setAlignment(Qt.AlignRight)
        self.percent = QLabel("0%")
        self.percent.setFixedWidth(45)
        self.trackbar = QSlider(Qt.Horizontal)
        self.trackbar.setRange(0, 1000)
        self.trackbar.setValue(500)

        lay.addWidget(self.title)
        lay.addWidget(self.value)
        lay.addWidget(self.percent)
        lay.addWidget(self.trackbar, 1)

        self.trackbar.valueChanged.connect(self._on_track)
        self.value.textEdited.connect(self._on_value)

    def _pos_to_val(self, pos):
        if pos <= 500:
            return round(pos * 1024 / 500)
        return 1024 + round((pos - 500) * (4096 - 1024) / 500)

    def _val_to_pos(self, val):
        if val <= 1024:
            return round(val * 500 / 1024)
        return 500 + round((val - 1024) * 500 / (4096 - 1024))

    def apply_value(self, val):
        if not (self.value.hasFocus() or self.trackbar.hasFocus()):
            self.value.setText(str(val))
            self.percent.setText("%d%%" % round(val * 100 / 1024))
            self.trackbar.blockSignals(True)
            self.trackbar.setValue(self._val_to_pos(val))
            self.trackbar.blockSignals(False)

    def _on_track(self, pos):
        if not self.trackbar.hasFocus():
            return
        val = self._pos_to_val(pos)
        self.value.setText(str(val))
        self.percent.setText("%d%%" % round(val * 100 / 1024))
        self.send(CMD_SET_GAIN, self.index, val)

    def _on_value(self):
        v = self.value.value()
        if 0 <= v < 16383:
            self.send(CMD_SET_GAIN, self.index, v)


# --------------------------------------------------------------- main window ---

class MainWindow(QWidget):
    def __init__(self, mock=False):
        super().__init__()
        self.setWindowTitle("AFFBWheel settings")
        self.resize(820, 780)
        self.setMinimumWidth(560)

        self.mock = mock
        self.mock_dev = MockDevice() if mock else None
        self.devices = []          # list of HidDevice/MockDevice
        self.selected = -1
        self.bridge = DeviceBridge()
        self.bridge.data.connect(self.on_data)

        self.current_data_type = CMD_GET_VER
        self.current_data_index = 0

        root = QVBoxLayout(self)
        root.setContentsMargins(6, 6, 6, 6)
        self.tabs = QTabWidget()
        root.addWidget(self.tabs, 1)
        self.tabs.addTab(self._build_inputs_tab(), "Inputs")
        self.tabs.addTab(self._build_ff_tab(), "Force Feedback")

        # bottom control panel
        bottom = QHBoxLayout()
        self.dev_list = QComboBox()
        self.dev_list.setMinimumWidth(160)
        self.dev_list.activated.connect(self._on_dev_selected)
        self.version_label = QLabel("Version: 1.0")
        self.load_defaults = _mk_button("Reset settings to defaults")
        self.load_ee = _mk_button("Load settings from EEPROM")
        self.save_ee = _mk_button("Save settings to EEPROM")
        self.load_defaults.clicked.connect(
            lambda: self.send_command(CMD_DEFAULT))
        self.load_ee.clicked.connect(lambda: self.send_command(CMD_EELOAD))
        self.save_ee.clicked.connect(lambda: self.send_command(CMD_EESAVE))
        bottom.addWidget(self.dev_list)
        bottom.addWidget(self.version_label)
        bottom.addStretch(1)
        bottom.addWidget(self.load_defaults)
        bottom.addWidget(self.load_ee)
        bottom.addWidget(self.save_ee)
        root.addLayout(bottom)

        # timers
        self.poll_timer = QTimer(self)
        self.poll_timer.setInterval(5)
        self.poll_timer.timeout.connect(self._poll)
        self.poll_timer.start()
        self.scan_timer = QTimer(self)
        self.scan_timer.setInterval(1000)
        self.scan_timer.timeout.connect(self.rescan)
        self.scan_timer.start()

        self.make_visible(False)
        self.rescan()

    # ------------------------------------------------------------ tab build ---
    def _build_inputs_tab(self):
        scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        content = QWidget()
        scroll.setWidget(content)
        lay = QVBoxLayout(content)

        # steering group
        steer_grp = QGroupBox("Axis #0 (X - Steering)")
        sg = QGridLayout(steer_grp)
        sg.setContentsMargins(8, 4, 8, 4)

        sg.addWidget(QLabel("Range:"), 0, 0)
        self.steer_range = QComboBox()
        self.steer_range.setEditable(True)
        self.steer_range.addItems(STEER_RANGES)
        self.steer_range.setCurrentText("900")
        self.steer_range.setFixedWidth(70)
        self.steer_range.activated.connect(self._on_steer_range)
        self.steer_range.editTextChanged.connect(self._on_steer_range_text)
        sg.addWidget(self.steer_range, 0, 1)
        self.steer_center_btn = _mk_button("Center")
        self.steer_center_btn.clicked.connect(
            lambda: self.send_command(CMD_CENTER))
        sg.addWidget(self.steer_center_btn, 0, 2)
        self.steer_percent = QLabel("0%")
        self.steer_percent.setAlignment(Qt.AlignRight)
        sg.addWidget(self.steer_percent, 0, 3)

        self.steer_bar = BarWidget(bipolar=True)
        sg.addWidget(self.steer_bar, 1, 0, 1, 4)

        self.wheel = WheelWidget()
        sg.addWidget(self.wheel, 2, 0)
        self.steer_angle = LabeledEdit("Angle:", width=55, readonly=True)
        sg.addWidget(self.steer_angle, 2, 1)
        self.steer_raw = LabeledEdit("Raw:", width=60, readonly=True)
        self.steer_val = LabeledEdit("Value:", width=60, readonly=True)
        self.steer_vel = LabeledEdit("Velocity:", width=60, readonly=True)
        self.steer_acc = LabeledEdit("Acceleration:", width=60, readonly=True)
        sg.addWidget(self.steer_raw, 2, 2)
        sg.addWidget(self.steer_val, 2, 3)
        sg.addWidget(self.steer_vel, 2, 4)
        sg.addWidget(self.steer_acc, 2, 5)

        lay.addWidget(steer_grp)

        # analog axes
        self.analog_frames = []
        for i, title in enumerate(ANALOG_TITLES):
            f = AnalogAxisFrame(i, title, self.send_command)
            self.analog_frames.append(f)
            lay.addWidget(f)

        # buttons group
        btn_grp = QGroupBox("Buttons")
        bg = QHBoxLayout(btn_grp)
        left = QVBoxLayout()
        row = QHBoxLayout()
        row.addWidget(QLabel("Center button:"))
        self.center_button = QComboBox()
        self.center_button.addItem("none")
        for i in range(1, 33):
            self.center_button.addItem("%02d" % i)
        self.center_button.setFixedWidth(60)
        self.center_button.activated.connect(self._on_center_button)
        row.addWidget(self.center_button)
        row.addStretch(1)
        left.addLayout(row)
        self.debounce = LabeledEdit("Debounce:")
        self.debounce.edit.textEdited.connect(self._on_debounce)
        left.addWidget(self.debounce)
        left.addStretch(1)
        bg.addLayout(left)

        self.button_indicators = []
        btn_grid = QGridLayout()
        btn_grid.setSpacing(4)
        for i in range(32):
            lab = QLabel("%02d" % (i + 1))
            lab.setFixedSize(30, 22)
            lab.setAlignment(Qt.AlignCenter)
            lab.setStyleSheet(
                "background: %s; border: 1px solid #808080;" % CL_BTNFACE.name())
            self.button_indicators.append(lab)
            btn_grid.addWidget(lab, i // 16, i % 16)
        bg.addLayout(btn_grid, 1)
        lay.addWidget(btn_grp)
        lay.addStretch(1)
        return scroll

    def _build_ff_tab(self):
        widget = QWidget()
        h = QHBoxLayout(widget)

        gains_grp = QGroupBox("Effect gains")
        gg = QVBoxLayout(gains_grp)
        self.gain_frames = []
        for i, title in enumerate(GAIN_TITLES):
            f = GainFrame(i, title, self.send_command)
            self.gain_frames.append(f)
            gg.addWidget(f)
        h.addWidget(gains_grp, 1)

        misc_grp = QGroupBox("Misc")
        mg = QGridLayout(misc_grp)
        mg.setContentsMargins(8, 4, 8, 4)

        self.maxVD = LabeledEdit("Max velocity for Damper effect:")
        self.maxVF = LabeledEdit("Max velocity for Friction effect:")
        self.maxAcc = LabeledEdit("Max acceleration for Inertia effect:")
        self.maxVD.edit.textEdited.connect(lambda: self._misc_edit(MISC_MAXVD, self.maxVD, 32767))
        self.maxVF.edit.textEdited.connect(lambda: self._misc_edit(MISC_MAXVF, self.maxVF, 32767))
        self.maxAcc.edit.textEdited.connect(lambda: self._misc_edit(MISC_MAXACC, self.maxAcc, 32767))
        mg.addWidget(self.maxVD, 0, 0, 1, 3)
        mg.addWidget(self.maxVF, 1, 0, 1, 3)
        mg.addWidget(self.maxAcc, 2, 0, 1, 3)

        self.min_force = LabeledEdit("Min force:", width=50)
        self.max_force = LabeledEdit("Max force:", width=50)
        self.cut_force = LabeledEdit("Cut force:", width=50)
        self.min_force_tb = QSlider(Qt.Horizontal)
        self.max_force_tb = QSlider(Qt.Horizontal)
        self.cut_force_tb = QSlider(Qt.Horizontal)
        for tb in (self.min_force_tb, self.max_force_tb, self.cut_force_tb):
            tb.setRange(0, 16383)
        self.min_force_pct = QLabel("0%")
        self.max_force_pct = QLabel("0%")
        self.cut_force_pct = QLabel("0%")
        mg.addWidget(self.min_force, 3, 0)
        mg.addWidget(self.min_force_tb, 3, 1)
        mg.addWidget(self.min_force_pct, 3, 2)
        mg.addWidget(self.max_force, 4, 0)
        mg.addWidget(self.max_force_tb, 4, 1)
        mg.addWidget(self.max_force_pct, 4, 2)
        mg.addWidget(self.cut_force, 5, 0)
        mg.addWidget(self.cut_force_tb, 5, 1)
        mg.addWidget(self.cut_force_pct, 5, 2)

        self.min_force.edit.textEdited.connect(
            lambda: self._misc_edit(MISC_MINF, self.min_force, 16383))
        self.max_force.edit.textEdited.connect(
            lambda: self._misc_edit(MISC_MAXF, self.max_force, 16383))
        self.cut_force.edit.textEdited.connect(
            lambda: self._misc_edit(MISC_CUTF, self.cut_force, 16383))
        self.min_force_tb.valueChanged.connect(
            lambda v: self._force_track(self.min_force, self.min_force_tb,
                                        self.min_force_pct, MISC_MINF, v))
        self.max_force_tb.valueChanged.connect(
            lambda v: self._force_track(self.max_force, self.max_force_tb,
                                        self.max_force_pct, MISC_MAXF, v))
        self.cut_force_tb.valueChanged.connect(
            lambda v: self._force_track(self.cut_force, self.cut_force_tb,
                                        self.cut_force_pct, MISC_CUTF, v))

        self.ffbBD = QComboBox()
        self.ffbBD.addItems(FFB_BD_ITEMS)
        self.ffbBD.activated.connect(
            lambda i: self.send_command(CMD_SET_MISC, MISC_FFBBD, i + 8))
        mg.addWidget(QLabel("FFB PWM bitdepth/frequency:"), 6, 0)
        mg.addWidget(self.ffbBD, 6, 1, 1, 2)

        self.endstop_offset = LabeledEdit("Endstop offset:")
        self.endstop_width = LabeledEdit("Endstop width:")
        self.endstop_offset.edit.textEdited.connect(self._on_endstop)
        self.endstop_width.edit.textEdited.connect(self._on_endstop)
        mg.addWidget(self.endstop_offset, 7, 0, 1, 3)
        mg.addWidget(self.endstop_width, 8, 0, 1, 3)

        misc_wrap = QWidget()
        mw = QVBoxLayout(misc_wrap)
        mw.setContentsMargins(0, 0, 0, 0)
        mw.addWidget(misc_grp)
        mw.addStretch(1)
        h.addWidget(misc_wrap)
        return widget

    # ------------------------------------------------------------- devices ---
    def rescan(self):
        if self.mock:
            if not self.devices:
                self.devices = [self.mock_dev]
                self._refresh_dev_list()
            return
        found = {}
        denied = False
        for path in sorted(glob.glob("/dev/hidraw*")):
            try:
                with open("/sys/class/hidraw/%s/device/report_descriptor"
                          % os.path.basename(path), "rb") as f:
                    desc = f.read()
            except OSError:
                denied = True
                continue
            if desc and looks_like_affbwheel(desc):
                found[path] = desc
        new_devices = []
        for path in found:
            dev = None
            for d in self.devices:
                if d.path == path:
                    dev = d
                    break
            if dev is None:
                try:
                    dev = HidDevice(path)
                except OSError:
                    denied = True
                    continue
                dev.start(self._device_data)
            new_devices.append(dev)
        for d in self.devices:
            if d.path not in found and not isinstance(d, MockDevice):
                d.stop()
        if [d.path for d in new_devices] != [d.path for d in self.devices]:
            self.devices = new_devices
            self._refresh_dev_list()
        elif denied and not self.devices:
            self.version_label.setText(
                "No hidraw access - install udev rule (see README)")

    def _refresh_dev_list(self):
        prev = self.devices[self.selected].path if 0 <= self.selected < len(self.devices) else None
        self.dev_list.blockSignals(True)
        self.dev_list.clear()
        for d in self.devices:
            self.dev_list.addItem(d.name)
        self.dev_list.blockSignals(False)
        if prev:
            for i, d in enumerate(self.devices):
                if d.path == prev:
                    self.dev_list.setCurrentIndex(i)
                    self.selected = i
                    self.make_visible(True)
                    break
        else:
            self.selected = -1

    def _on_dev_selected(self, index):
        self.selected = index
        self.make_visible(index != -1)

    def _device_data(self, path, buf):
        try:
            self.bridge.data.emit(path, buf)
        except RuntimeError:
            pass

    # ---------------------------------------------------------- data handler ---
    def on_data(self, path, buf):
        if len(buf) < 4 or buf[0] != DATA_REPORT_ID:
            return
        rep_type = buf[1]
        rep_index = struct.unpack_from("<h", buf, 2)[0]
        data = buf[4:4 + 28]

        if self.selected == -1:
            if rep_type != CMD_GET_VER:
                return
            vid, ver = parse_version(data)
            if vid != b"AFFBW":
                return
            for i, d in enumerate(self.devices):
                if d.path == path:
                    self.selected = i
                    self.dev_list.setCurrentIndex(i)
                    break
            self.version_label.setText("FW: " + ver)
            self.make_visible(True)
            return

        dev = self.devices[self.selected]
        if dev.path != path:
            return

        if rep_type == CMD_GET_VER:
            vid, ver = parse_version(data)
            if vid == b"AFFBW":
                self.version_label.setText("FW: " + ver)

        elif rep_type == CMD_GET_STEER:
            raw, val, rng, vel, acc = parse_steer(data)
            if not self.steer_raw.hasFocus():
                self.steer_raw.setText(str(raw))
            if not self.steer_val.hasFocus():
                self.steer_val.setText(str(val))
            self.steer_vel.setText(str(vel))
            self.steer_acc.setText(str(acc))
            if not self.steer_range.hasFocus():
                self.steer_range.blockSignals(True)
                self.steer_range.setCurrentText(str(rng))
                self.steer_range.blockSignals(False)
            self.steer_percent.setText("%d%%" % round(val * 100 / 32768))
            self.steer_bar.set_state(val, True, False)
            angle = (rng / 2) * val / 32768
            self.steer_angle.setText("%.2f\u00b0" % angle)
            self.wheel.set_state(rng, val)

        elif rep_type == CMD_GET_ANALOG:
            if 0 <= rep_index < len(self.analog_frames):
                self.analog_frames[rep_index].apply_report(parse_analog(data))

        elif rep_type == CMD_GET_BUTTONS:
            mask, centerbtn, debounce = parse_buttons(data)
            if not self.center_button.hasFocus():
                self.center_button.setCurrentIndex(centerbtn + 1)
            if not self.debounce.hasFocus():
                self.debounce.setText(str(debounce))
            for i in range(32):
                if mask & (1 << i):
                    color = QColor(0xFF, 0x00, 0x00)
                elif i == centerbtn:
                    color = CL_CENTERBTN
                else:
                    color = CL_BTNFACE
                self.button_indicators[i].setStyleSheet(
                    "background: %s; border: 1px solid #808080;" % color.name())

        elif rep_type == CMD_GET_GAINS:
            gains = parse_gains(data)
            for i in range(13):
                self.gain_frames[i].apply_value(gains[i])

        elif rep_type == CMD_GET_MISC:
            m = parse_misc(data)
            for edit, key in ((self.maxVD, "maxVD"), (self.maxVF, "maxVF"),
                              (self.maxAcc, "maxAcc")):
                if not edit.hasFocus():
                    edit.setText(str(m[key]))
            for edit, tb, pct, key in (
                    (self.min_force, self.min_force_tb, self.min_force_pct, "minF"),
                    (self.max_force, self.max_force_tb, self.max_force_pct, "maxF"),
                    (self.cut_force, self.cut_force_tb, self.cut_force_pct, "cutF")):
                if not (edit.hasFocus() or tb.hasFocus()):
                    edit.setText(str(m[key]))
                    pct.setText("%d%%" % round(m[key] * 100 / 16383))
                    tb.blockSignals(True)
                    tb.setValue(m[key])
                    tb.blockSignals(False)
            if not self.ffbBD.hasFocus():
                self.ffbBD.setCurrentIndex(m["ffbBD"] - 8)
            if not self.endstop_offset.hasFocus():
                self.endstop_offset.setText(str(m["endstopOffset"]))
            if not self.endstop_width.hasFocus():
                self.endstop_width.setText(str(m["endstopWidth"]))

    # --------------------------------------------------------------- sending ---
    def send_command(self, command, a1=0, a2=0, a3=0):
        if self.selected == -1 or not (0 <= self.selected < len(self.devices)):
            return
        self.devices[self.selected].write_command(command, a1, a2, a3)
        if isinstance(self.devices[self.selected], MockDevice):
            for buf in self.devices[self.selected].poll_responses():
                self.on_data("mock", buf)

    def _poll(self):
        if self.selected == -1:
            for d in self.devices:
                d.write_command(CMD_GET_VER)
                if isinstance(d, MockDevice):
                    for buf in d.poll_responses():
                        self.on_data(d.path, buf)
            return
        self.send_command(self.current_data_type, self.current_data_index)
        t, idx = self.current_data_type, self.current_data_index
        if t == CMD_GET_VER:
            self.current_data_type = CMD_GET_STEER
        elif t == CMD_GET_STEER:
            self.current_data_type = CMD_GET_ANALOG
        elif t == CMD_GET_ANALOG:
            idx += 1
            if idx > 6:
                self.current_data_type = CMD_GET_BUTTONS
                idx = 0
            self.current_data_index = idx
        elif t == CMD_GET_BUTTONS:
            self.current_data_type = CMD_GET_GAINS
        elif t == CMD_GET_GAINS:
            self.current_data_type = CMD_GET_MISC
        elif t == CMD_GET_MISC:
            self.current_data_type = CMD_GET_VER

    # --------------------------------------------------------- edit handlers ---
    def _on_steer_range(self):
        try:
            self.send_command(CMD_SET_RANGE, int(self.steer_range.currentText()))
        except ValueError:
            pass

    def _on_steer_range_text(self, text):
        try:
            self.send_command(CMD_SET_RANGE, int(text))
        except ValueError:
            pass

    def _on_center_button(self, index):
        self.send_command(CMD_SET_CENTERBTN, index - 1)

    def _on_debounce(self):
        v = self.debounce.value()
        if 0 <= v < 255:
            self.send_command(CMD_SET_DEBOUNCE, v)

    def _misc_edit(self, idx, edit, limit):
        if not edit.hasFocus():
            return
        v = edit.value()
        if 0 <= v < limit:
            self.send_command(CMD_SET_MISC, idx, v)

    def _force_track(self, edit, tb, pct, idx, v):
        if not tb.hasFocus():
            return
        edit.setText(str(v))
        pct.setText("%d%%" % round(v * 100 / 16384))
        self.send_command(CMD_SET_MISC, idx, v)

    def _on_endstop(self):
        off = self.endstop_offset.value()
        width = self.endstop_width.value()
        if (0 <= off < 16383) and (0 <= width < 32767):
            self.send_command(CMD_SET_MISC, MISC_ENDSTOP, off, width)

    def make_visible(self, visible):
        self.tabs.setVisible(visible)
        self.version_label.setVisible(True)
        self.load_ee.setEnabled(visible)
        self.save_ee.setEnabled(visible)
        self.load_defaults.setEnabled(visible)

    def _shutdown(self):
        for d in self.devices:
            try:
                d.stop()
            except Exception:
                pass


# --------------------------------------------------------------------- main ---

def main():
    ap = argparse.ArgumentParser(description="AFFBWheel settings GUI (Linux)")
    ap.add_argument("--mock", action="store_true",
                    help="use a virtual device (no hardware needed)")
    args = ap.parse_args()

    app = QApplication(sys.argv)
    win = MainWindow(mock=args.mock)
    win.show()
    app.aboutToQuit.connect(win._shutdown)
    sys.exit(app.exec())


if __name__ == "__main__":
    main()