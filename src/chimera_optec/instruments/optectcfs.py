# SPDX-FileCopyrightText: 2006-present Paulo Henrique Silva <ph.silva@gmail.com>
# SPDX-License-Identifier: GPL-2.0-or-later
"""Driver for the Optec TCF-S / NGF-S focuser over a serial line."""

import os
import threading
import time

import serial
from chimera.core.constants import SYSTEM_CONFIG_DIRECTORY
from chimera.core.lock import lock
from chimera.instruments.focuser import FocuserBase
from chimera.interfaces.focuser import (
    FocuserAxis,
    FocuserFeature,
    InvalidFocusPositionException,
)
from chimera.util.enum import Enum

__all__ = ["OptecTCFS"]

# a lost reply is retried, but a silent focuser must not hold the lock forever
POSITION_ATTEMPTS = 3


class Mode(Enum):
    MANUAL = "Manual"
    FREE = "Free"
    AUTO_A = "Auto_A"
    AUTO_B = "Auto_B"


class Direction(Enum):
    IN = "IN"
    OUT = "OUT"


class OptecTCFS(FocuserBase):
    def __init__(self):
        FocuserBase.__init__(self)

        self.tty = None

        self._directions = {Direction.IN: "FI", Direction.OUT: "FO"}

        self._modes = {
            Mode.MANUAL: "M",
            Mode.FREE: "F",
            Mode.AUTO_A: "A",
            Mode.AUTO_B: "B",
        }

        self._supports = {
            FocuserFeature.TEMPERATURE_COMPENSATION: True,
            FocuserFeature.POSITION_FEEDBACK: True,
            FocuserFeature.ENCODER: True,
            FocuserFeature.CONTROLLABLE_X: False,
            FocuserFeature.CONTROLLABLE_Y: False,
            FocuserFeature.CONTROLLABLE_Z: True,
            FocuserFeature.CONTROLLABLE_U: False,
            FocuserFeature.CONTROLLABLE_V: False,
            FocuserFeature.CONTROLLABLE_W: False,
        }

        # debug log
        self._debug_log = None
        try:
            self._debug_log = open(
                os.path.join(SYSTEM_CONFIG_DIRECTORY, "optec-debug.log"), "w"
            )
        except OSError as e:
            self.log.warning(f"Could not create Optec debug file ({e})")

    def __start__(self):
        try:
            self.open()
        except Exception:
            # the Manager does not call __stop__ after a failed start
            self.close()
            raise
        self["model"] = "Optec NGF-S"
        return True

    def __stop__(self):
        self.close()
        return True

    @lock
    def open(self):
        self.tty = serial.Serial(
            self["device"],
            baudrate=19200,  # MUST be 19200 bits
            bytesize=serial.EIGHTBITS,
            parity=serial.PARITY_NONE,
            stopbits=serial.STOPBITS_ONE,
            timeout=None,
            xonxoff=False,
            rtscts=False,
        )

        self.tty.timeout = self["open_timeout"]
        self.tty.reset_input_buffer()
        self.tty.reset_output_buffer()

        self._set_mode(Mode.MANUAL)

        self["focuser_model"] = "Optec NGF-S"

        return True

    @lock
    def close(self):
        if self.tty is not None and self.tty.is_open:
            self.tty.close()
            return True

    @lock
    def get_temperature(self):
        self.tty.timeout = self["open_timeout"]

        self._write("FTMPRO")

        temp = self._readline()

        if not temp:
            raise OSError("Error getting focuser temperature (read timeout).")

        temp = temp[2:-1]
        try:
            return float(temp)
        except ValueError:
            return -300

    @lock
    def move_in(self, n, axis=FocuserAxis.Z):
        self._check_axis(axis)

        return self._move(Direction.IN, n)

    @lock
    def move_out(self, n, axis=FocuserAxis.Z):
        self._check_axis(axis)

        return self._move(Direction.OUT, n)

    @lock
    def move_to(self, position, axis=FocuserAxis.Z):
        self._check_axis(axis)

        current = self.get_position()

        delta = position - current

        #   0 ------- 7000
        #  IN          OUT

        try:
            if delta > 0:
                return self._move(Direction.OUT, abs(delta))
            elif delta < 0:
                return self._move(Direction.IN, abs(delta))
            else:
                return True
        except InvalidFocusPositionException as e:
            raise InvalidFocusPositionException(
                f"Moving to {position} is outside the limits"
            ) from e

    def _in_range(self, direction, n):
        current = self.get_position()

        if direction == Direction.IN:
            target = current - n
        else:
            target = current + n

        min_pos, max_pos = self.get_range()

        return min_pos <= target <= max_pos

    def _move(self, direction, steps):
        steps = int(steps)

        if not self._in_range(direction, steps):
            raise InvalidFocusPositionException(
                f"Moving {steps} steps {direction} is outside focuser limits."
            )

        if direction not in Direction:
            raise ValueError(f"Invalid direction '{direction}'.")

        cmd = f"{self._directions[direction]}{steps:04d}"

        self.tty.timeout = self["move_timeout"]

        self.log.debug(
            f"Moving focuser {steps} steps on {self._directions[direction]!r} direction"
        )

        self._write(cmd)

        ack = self._readline()

        if not ack:
            raise OSError("Error moving the focuser (read timeout).")

        if ack.startswith("ER=2"):
            # boundary problem... when moving to an upper or lower bound,
            # ER=2 is returned and the usual * ack comes later
            ack = self._readline()

            if not ack:
                raise OSError("Error moving the focuser (read timeout).")

        if not ack.startswith("*"):
            raise ValueError("Error moving the focuser (bad ack).")

        return True

    @lock
    def get_position(self, axis=FocuserAxis.Z):
        self._check_axis(axis)

        self.tty.timeout = self["open_timeout"]

        for _ in range(POSITION_ATTEMPTS):
            self._write("FPOSRO")
            ack = self._readline()
            if ack:
                break
        else:
            raise OSError(
                f"Error getting focuser position (no reply to {POSITION_ATTEMPTS} "
                f"requests of {self['open_timeout']} s each)."
            )

        # parse ack and return
        try:
            return int(ack.split("=")[1])
        except (ValueError, IndexError) as e:
            raise OSError(
                f"Error getting focuser position. Invalid position returned '{ack}'"
            ) from e

    def get_range(self, axis=FocuserAxis.Z):
        self._check_axis(axis)

        return 0, 7000

    def _set_mode(self, mode):
        if mode not in Mode:
            raise ValueError(f"Invalid mode '{mode}'.")

        cmd = f"F{mode.value}MODE"

        # FIXME: bad protocol design: different modes have different ack
        # messages, we only support M mode right now.
        if mode != Mode.MANUAL:
            raise NotImplementedError(f"{mode} mode not supported.")

        self.tty.timeout = self["open_timeout"]

        self._write(cmd)

        ack = self._readline()

        if not ack:
            raise OSError(
                f"Error trying to set focuser mode to '{self._modes[mode]}' "
                "(read timeout)."
            )

        if not ack.startswith("!"):
            raise OSError(f"Error setting focuser mode to '{mode}' (bad ack {ack!r}).")

        return True

    #
    # tty
    #

    def _debug(self, msg):
        if self._debug_log:
            self._debug_log.write(
                f"{time.time()} {threading.current_thread().name} {msg}\n"
            )
            self._debug_log.flush()

    def _read(self, n=1):
        if not self.tty.is_open:
            raise OSError("Device not open")

        self.tty.reset_input_buffer()

        return self.tty.read(n)

    def _readline(self):
        if not self.tty.is_open:
            raise OSError("Device not open")

        self.tty.reset_input_buffer()

        ret = self.tty.readline().decode(errors="replace")
        if ret.startswith("ER=1"):
            self.log.error("Focuser temperature probe seems not properly attached")
            ret = ret.split("\n")[-2]
            self._debug(f"[read ] {ret!r}")

        return ret if ret else ""

    def _readbool(self, n=1):
        ret = int(self._read(1).decode() or 0)

        return bool(ret)

    def _write(self, data, eol=""):
        if not self.tty.is_open:
            raise OSError("Device not open")

        self.tty.reset_output_buffer()

        self._debug(f"[write] {(data + eol)!r}")

        return self.tty.write(f"{data}{eol}".encode())
