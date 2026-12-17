# Copyright 2026 ACRYL Inc. and the JONATHAN GPUBASE Fabric contributors
# SPDX-License-Identifier: MPL-2.0
#
# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""clock: 단조 시계 기반 UTC, 틱 격자, 건너뛴 틱."""
import pytest

from observability.clock import Clock, TickGrid, iso_utc

WALL0 = 1_800_000_000.250   # 2027-01-15T08:00:00.250Z


class FakeTime:
    def __init__(self, mono=100.0, wall=WALL0):
        self.mono, self.wall = mono, wall

    def monotonic(self):
        return self.mono

    def time(self):
        return self.wall


@pytest.fixture
def t():
    return FakeTime()


def test_utc_follows_the_monotonic_clock_after_start(t):
    c = Clock(t.monotonic, t.time)
    t.mono += 1.5
    t.wall += 3600          # 시작 뒤 벽시계가 바뀌어도 영향이 없다
    assert c.utc_ms(c.now()) == round((WALL0 + 1.5) * 1000)
    assert c.mono_of(c.utc_ms(t.mono)) == pytest.approx(t.mono)


def test_iso_utc_has_milliseconds_and_z():
    assert iso_utc(1_800_000_000_250) == "2027-01-15T08:00:00.250Z"
    assert iso_utc(5) == "1970-01-01T00:00:00.005Z"


def test_first_tick_is_the_next_grid_point(t):
    g = TickGrid(Clock(t.monotonic, t.time), 1000)
    assert g.next_ms == 1_800_000_001_000
    g = TickGrid(Clock(t.monotonic, t.time), 100)
    assert g.next_ms == 1_800_000_000_300


def test_advance_moves_one_interval_when_on_time(t):
    c = Clock(t.monotonic, t.time)
    g = TickGrid(c, 1000)
    first = g.next_ms
    t.mono = c.mono_of(first) + 0.05     # 패스가 50 ms 걸렸다
    assert g.advance(t.mono) == 0
    assert g.next_ms == first + 1000


def test_late_pass_skips_grid_points_without_catching_up(t):
    c = Clock(t.monotonic, t.time)
    g = TickGrid(c, 100)
    first = g.next_ms
    t.mono = c.mono_of(first) + 0.35     # 다음 격자점 3개를 넘겼다
    assert g.advance(t.mono) == 3
    assert g.next_ms == first + 400


def test_sleep_until_next_waits_for_the_grid_point(t):
    c = Clock(t.monotonic, t.time)
    g = TickGrid(c, 1000)
    slept = []
    g.sleep_until_next(slept.append)
    assert slept == [pytest.approx(0.75)]
    t.mono += 2
    g.sleep_until_next(slept.append)     # 이미 지났으면 자지 않는다
    assert len(slept) == 1


def test_interval_below_10_ms_is_rejected(t):
    with pytest.raises(ValueError, match="10 ms"):
        TickGrid(Clock(t.monotonic, t.time), 5)
