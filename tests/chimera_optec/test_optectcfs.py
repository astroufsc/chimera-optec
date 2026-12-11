# SPDX-FileCopyrightText: 2006-present Paulo Henrique Silva <ph.silva@gmail.com>
# SPDX-License-Identifier: GPL-2.0-or-later
"""OptecTCFS in a Manager, talking to a TCF-S emulator on a pty."""

import os
import random
import re
import select
import sys
import threading
import time
import tty

import pytest
from chimera.controllers.imageserver.imagerequest import ImageRequest
from chimera.core.bus import Bus
from chimera.core.exceptions import ChimeraObjectException
from chimera.core.manager import Manager
from chimera.core.site import Site

from chimera_optec.instruments import optectcfs
from chimera_optec.instruments.optectcfs import OptecTCFS

pytestmark = pytest.mark.skipif(sys.platform == "win32", reason="needs a pty")

LOCATION = "/OptecTCFS/focuser"
COMMAND = re.compile(rb"FPOSRO|FTMPRO|F[IO]\d{4}|F\w+?MODE")


class TCFS(threading.Thread):
    """Answers the commands the driver sends, framed like the focuser (LF CR)."""

    def __init__(self):
        super().__init__(daemon=True)
        self.master, self.slave = os.openpty()
        tty.setraw(self.slave)
        self.path = os.ttyname(self.slave)
        self.position = 3500
        self.silent = False
        self.received = []
        self._buffer = b""
        self._done = threading.Event()

    def run(self):
        while not self._done.is_set():
            if not select.select([self.master], [], [], 0.05)[0]:
                continue
            self._buffer += os.read(self.master, 64)
            while match := COMMAND.search(self._buffer):
                self._buffer = self._buffer[match.end() :]
                self.received.append(match.group())
                if not self.silent:
                    self._answer(match.group())

    def _answer(self, command):
        if command.endswith(b"MODE"):
            reply = b"!"
        elif command == b"FPOSRO":
            reply = b"P=%04d" % self.position
        elif command == b"FTMPRO":
            reply = b"T=+21.5"
        else:
            steps = int(command[2:])
            self.position += steps if command[1:2] == b"O" else -steps
            reply = b"*"
        # a real focuser needs a few ms; the driver flushes its input after writing
        time.sleep(0.05)
        os.write(self.master, reply + b"\n\r")

    def close(self):
        self._done.set()
        self.join(timeout=5)
        os.close(self.master)
        os.close(self.slave)


@pytest.fixture(autouse=True)
def debug_log_in_tmp(monkeypatch, tmp_path):
    # the driver truncates optec-debug.log in the config directory on every __init__
    monkeypatch.setattr(optectcfs, "SYSTEM_CONFIG_DIRECTORY", str(tmp_path))


@pytest.fixture
def tcfs():
    emulator = TCFS()
    emulator.start()
    yield emulator
    emulator.close()


@pytest.fixture
def manager():
    bus = Bus(f"tcp://127.0.0.1:{random.randint(20000, 60000)}")
    bus_thread = threading.Thread(target=bus.run_forever, daemon=True)
    bus_thread.start()
    assert bus._bus_started.wait(5)
    manager = Manager(bus, site=Site())
    yield manager
    manager.shutdown()
    bus.shutdown()
    bus_thread.join(timeout=10)


def start(manager, tcfs):
    return manager.add_class(
        OptecTCFS,
        "focuser",
        {"device": tcfs.path, "open_timeout": 1, "move_timeout": 2},
    )


def instance(manager):
    return manager.resources.get(LOCATION).instance


def call_within(seconds, function, *args):
    """Return (finished, outcome) without waiting more than `seconds`."""
    outcome = {}

    def target():
        try:
            outcome["result"] = function(*args)
        except Exception as e:
            outcome["error"] = e

    thread = threading.Thread(target=target, daemon=True)
    thread.start()
    thread.join(seconds)
    return not thread.is_alive(), outcome


def test_reads_position_temperature_and_metadata(manager, tcfs):
    focuser = start(manager, tcfs)
    assert focuser["model"] == "Optec NGF-S"
    assert focuser.get_position() == 3500
    assert focuser.get_temperature() == 21.5
    cards = {card[0]: card[1] for card in focuser.get_metadata(ImageRequest())}
    assert cards == {"FOCUSER": "Optec NGF-S", "FOCUS": 3500, "FOCUSTEM": 21.5}


def test_moves_track_the_position(manager, tcfs):
    focuser = start(manager, tcfs)
    assert focuser.move_to(3600)
    assert focuser.move_in(100)
    assert focuser.move_out(50)
    assert focuser.get_position() == 3550
    assert [c for c in tcfs.received if c[:2] in (b"FI", b"FO")] == [
        b"FO0100",
        b"FI0100",
        b"FO0050",
    ]


def test_float_positions_move(manager, tcfs):
    focuser = start(manager, tcfs)
    assert focuser.move_to(3700.0)
    assert focuser.move_in(25.0)
    assert focuser.get_position() == 3675
    assert b"FO0200" in tcfs.received and b"FI0025" in tcfs.received


def test_out_of_range_is_rejected(manager, tcfs):
    focuser = start(manager, tcfs)
    for position in (8000, -5):
        with pytest.raises(Exception, match="InvalidFocusPositionException"):
            focuser.move_to(position)
    assert not [c for c in tcfs.received if c[:2] in (b"FI", b"FO")]


def test_silent_focuser_gives_up_and_releases_the_lock(manager, tcfs):
    focuser = start(manager, tcfs)
    tcfs.received.clear()
    tcfs.silent = True
    t0 = time.monotonic()
    finished, outcome = call_within(15, focuser.get_position)
    # an unbounded retry gets its answer now and lets teardown run
    tcfs.silent = False
    assert finished, "get_position was still retrying after 15 s"
    assert time.monotonic() - t0 < 10
    assert "no reply to 3 requests of 1 s each" in str(outcome.get("error"))
    assert tcfs.received == [b"FPOSRO"] * 3
    assert instance(manager).acquire(blocking=False)
    instance(manager).release()
    assert focuser.get_position() == 3500


def test_stop_before_start():
    assert OptecTCFS().__stop__()


def test_failed_start_closes_the_port(manager, tcfs):
    tcfs.silent = True
    with pytest.raises(ChimeraObjectException):
        start(manager, tcfs)
    assert not instance(manager).tty.is_open


def test_stop_closes_the_port(manager, tcfs):
    start(manager, tcfs)
    assert instance(manager).tty.is_open
    manager.stop(LOCATION)
    assert not instance(manager).tty.is_open
