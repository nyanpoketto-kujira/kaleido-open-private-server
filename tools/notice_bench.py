#!/usr/bin/env python3
"""Mode A: microbenchmark notice_sync loop tanpa socket / DB.

Bisa dijalankan terhadap source berbeda lewat env SRC untuk perbandingan:
  SRC=/tmp/opencode/phase1-src venv/bin/python tools/notice_bench.py
  venv/bin/python tools/notice_bench.py
"""

import json
import logging
import os
import re
import resource
import statistics
import sys
import time
from types import SimpleNamespace

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SRC = os.environ.get("SRC", ROOT)
sys.path.insert(0, SRC)

from config import Config

Config.PERF_LOG = True
Config.MAX_ONLINE_PLAYERS = 0

import utils.res_loader as res_loader

res_loader.init()

import server.notice_sync as ns
from server.scene_data import _session_list as session_list
from proto.net_pb2 import ChatChannelType

PLAYERS = int(os.environ.get("PLAYERS", "150"))
TICKS = int(os.environ.get("TICKS", "240"))


class StopTick(Exception):
    pass


class FakeSession:
    __slots__ = (
        "player_id", "logged_in", "running", "scene_id", "channel_id",
        "send_count",
    )

    def __init__(self, pid, scene, channel, logged=True, running=True):
        self.player_id = pid
        self.logged_in = logged
        self.running = running
        self.scene_id = scene
        self.channel_id = channel
        self.send_count = 0

    def send(self, *args, **kwargs):
        self.send_count += 1


class RefillingList(list):
    def __init__(self, factory):
        super().__init__()
        self._factory = factory
        self.extend(factory())

    def clear(self):
        super().clear()
        self.extend(self._factory())


class RefillingDict(dict):
    def __init__(self, factory):
        super().__init__()
        self._factory = factory
        self.update(factory())

    def clear(self):
        super().clear()
        self.update(self._factory())


def make_actions():
    return [
        [1, 1, SimpleNamespace(from_player_id=1010000 + i)]
        for i in range(4)
    ]


def make_scene_actions():
    return {
        1: {
            1: [
                SimpleNamespace(
                    data=[SimpleNamespace(player_id=1010000 + i) for i in range(3)]
                )
            ]
        },
        2: {
            3: [
                SimpleNamespace(
                    data=[SimpleNamespace(player_id=1010001 + i) for i in range(2)]
                )
            ]
        },
    }


def make_chat():
    notice = SimpleNamespace(
        type=ChatChannelType.ChatChannel_Default,
        msg=SimpleNamespace(player_id=1010000),
    )
    return [[0, 1, 1, notice]]


def main():
    sessions = []
    for i in range(PLAYERS):
        scene, channel = (1, 1) if i % 5 else (2, 3)
        logged = i % 17 != 0
        # running=False + logged_in=True 会触发 recover_drops，benchmark 不覆盖该路径。
        sessions.append(FakeSession(1000000 + i, scene, channel, logged, True))

    old_sessions = list(session_list)
    session_list[:] = sessions

    ns.sync_stop = False
    ns.rsend = lambda *args, **kwargs: None
    ns._rel_time = time.time()
    ns._last_send_time = 0.0
    ns._last_stamina_sync_time = time.time() + 1e9
    ns.action = RefillingList(make_actions)
    ns.scene_action = RefillingDict(make_scene_actions)
    ns.chat_msg = RefillingList(make_chat)

    tick_samples = []

    class Capture(logging.Handler):
        def emit(self, record):
            message = record.getMessage()
            if message.startswith("notice_sync tick:"):
                match = re.search(r"tick: ([0-9.]+) ms", message)
                if match:
                    tick_samples.append(float(match.group(1)))

    handler = Capture()
    ns.logger.addHandler(handler)
    ns.logger.setLevel(logging.DEBUG)

    count = 0

    def fake_sleep(_seconds):
        nonlocal count
        count += 1
        if count >= TICKS:
            raise StopTick()

    original_sleep = ns.time.sleep
    ns.time.sleep = fake_sleep

    started = time.perf_counter()
    try:
        ns.notice_sync_loop()
    except StopTick:
        pass
    finally:
        ns.time.sleep = original_sleep
        ns.logger.removeHandler(handler)

    elapsed = time.perf_counter() - started
    sends = sum(s.send_count for s in sessions)

    result = {
        "src": SRC,
        "players": PLAYERS,
        "ticks": count,
        "elapsed_s": round(elapsed, 4),
        "ms_per_tick": round(elapsed * 1000.0 / max(1, count), 4),
        "p50_tick_ms": round(statistics.median(tick_samples), 4) if tick_samples else None,
        "p95_tick_ms": (
            round(sorted(tick_samples)[int(len(tick_samples) * 0.95)], 4)
            if tick_samples else None
        ),
        "max_tick_ms": round(max(tick_samples), 4) if tick_samples else None,
        "notices_sent": sends,
        "rss_mb": round(resource.getrusage(resource.RUSAGE_SELF).ru_maxrss / 1024.0, 1),
    }
    print(json.dumps(result, sort_keys=True))

    session_list[:] = old_sessions


if __name__ == "__main__":
    main()
