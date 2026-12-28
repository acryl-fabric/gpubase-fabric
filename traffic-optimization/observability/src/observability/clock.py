# Copyright 2026 ACRYL Inc. and the JONATHAN GPUBASE Fabric contributors
# SPDX-License-Identifier: MPL-2.0
#
# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""시각과 틱 격자.

간격과 마감은 단조 시계로 재고, 파일에는 UTC epoch ms 를 쓴다. 시작할 때 단조 시각(mono0)과
UTC(wall0)를 한 번 함께 잡고, 이후의 UTC 는 wall0 + (mono − mono0) 로 만든다. 실행 중에 NTP 가
벽시계를 옮겨도 간격과 행 시각이 흔들리지 않는다.

틱은 UTC epoch 의 간격 배수(격자점)에 맞춘다. 노드가 달라도 같은 간격이면 같은 격자점을 쓰므로
merge 가 재집계 없이 행을 나란히 놓을 수 있다(노드 간 시계 동기를 보장하지는 않는다).
"""
import time
from datetime import datetime, timezone

MIN_INTERVAL_MS = 10


class Clock:
    def __init__(self, monotonic=time.monotonic, wall=time.time):
        self._monotonic, self._wall = monotonic, wall
        self.mono0 = monotonic()
        self.wall0 = wall()

    def skew_ms(self):
        """지금 벽시계 − 단조 시계로 만든 UTC(ms). 시작 뒤 NTP 가 벽시계를 옮긴 만큼."""
        return int(round(self._wall() * 1000)) - self.utc_ms(self.now())

    def now(self):
        """단조 시각(초)."""
        return self._monotonic()

    def utc_ms(self, mono):
        """단조 시각 → UTC epoch ms(정수)."""
        return int(round((self.wall0 + (mono - self.mono0)) * 1000))

    def mono_of(self, utc_ms):
        """UTC epoch ms → 단조 시각(초). 격자점까지 잠들 시간을 셀 때 쓴다."""
        return self.mono0 + (utc_ms / 1000 - self.wall0)


def iso_utc(ms):
    """UTC epoch ms → '2026-12-02T01:19:14.123Z'."""
    t = datetime.fromtimestamp(ms // 1000, timezone.utc)
    return t.strftime("%Y-%m-%dT%H:%M:%S") + f".{ms % 1000:03d}Z"


class TickGrid:
    """UTC 간격 배수의 격자점. next_ms 가 다음에 읽을 격자점이다.

    한 패스가 길어 다음 격자점을 넘기면 지난 격자점은 건너뛰고 만회하지 않는다.
    """

    def __init__(self, clock, interval_ms):
        interval_ms = int(interval_ms)
        if interval_ms < MIN_INTERVAL_MS:
            raise ValueError(f"간격은 {MIN_INTERVAL_MS} ms 이상이어야 한다: {interval_ms} ms")
        self.clock = clock
        self.interval_ms = interval_ms
        self.next_ms = self._after(clock.utc_ms(clock.now()))

    def _after(self, ms):
        """ms 보다 뒤인 첫 격자점."""
        return (ms // self.interval_ms + 1) * self.interval_ms

    def advance(self, now_mono):
        """next_ms 틱을 처리했다. 다음 격자점으로 옮기고, 그사이 건너뛴 격자점 수를 돌려준다."""
        nxt = self.next_ms + self.interval_ms
        now_ms = self.clock.utc_ms(now_mono)
        if nxt <= now_ms:
            nxt = self._after(now_ms)
        skipped = (nxt - self.next_ms) // self.interval_ms - 1
        self.next_ms = nxt
        return skipped

    def sleep_until_next(self, sleep=time.sleep):
        delay = self.clock.mono_of(self.next_ms) - self.clock.now()
        if delay > 0:
            sleep(delay)
