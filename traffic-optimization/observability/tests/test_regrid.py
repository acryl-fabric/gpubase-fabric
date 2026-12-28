# Copyright 2026 ACRYL Inc. and the JONATHAN GPUBASE Fabric contributors
# SPDX-License-Identifier: MPL-2.0
#
# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""1초 칸 재집계: 양 보존, 긴 창 펼침, 결측과 0, 덮음 부족, increment·state, 묶음 상태, 중복 창, 분위수."""
import os

import pytest

from observability.regrid import Index, integral, regrid, regrid_sum, stats, values
from observability.runin import RunIn
from runfab import T0, F, const, make_run


def _run(tmp_path, fields, **kw):
    r = RunIn(make_run(str(tmp_path / "r"), fields, **kw))
    return r, Index(r)


def _col(r, metric):
    return r.find(metric)[0]


def test_rate_is_conserved_on_aligned_and_shifted_bins(tmp_path):
    f = F("link", "link", "d", "read", "GBps", "rate", lambda i, t: 1.0 + (i % 3))
    r, idx = _run(tmp_path, [f], n=20)
    c = _col(r, "read")
    a, b = T0 + 2000, T0 + 12_000
    cells = regrid(idx, c, a, b)
    assert sum(x.value for x in cells) == pytest.approx(integral(idx, c, a, b))
    # 칸을 300 ms 밀어도(창과 어긋남) 덮인 시간 가중 합이 적분과 같다
    sa, sb = a + 300, b + 300
    cells2 = regrid(idx, c, sa, sb)
    assert sum(x.value * x.cover_ms / 1000 for x in cells2) == pytest.approx(integral(idx, c, sa, sb))
    assert all(x.value is not None for x in cells2)


def test_long_window_is_spread_and_marked(tmp_path):
    f = F("link", "nvme_temp", "d", "temp", "degC", "gauge", const(40.0))
    r, idx = _run(tmp_path, [f], n=20, periods={"nvme_temp": 5000})
    cells = regrid(idx, _col(r, "temp"), T0 + 5000, T0 + 15_000)
    assert values(cells) == [40.0] * 10 and all(x.spread for x in cells)


def test_missing_is_none_and_zero_is_zero(tmp_path):
    f = F("link", "link", "d", "read", "GBps", "rate", lambda i, t: None if i in (3, 4) else 0.0)
    r, idx = _run(tmp_path, [f], n=8)
    v = values(regrid(idx, _col(r, "read"), T0, T0 + 8000))
    assert v[3] is None and v[4] is None and v[0] == 0.0 and v[5] == 0.0


def test_bin_needs_half_cover(tmp_path):
    f = F("link", "link", "d", "read", "GBps", "rate", const(2.0))
    r, idx = _run(tmp_path, [f], n=5)
    cells = regrid(idx, _col(r, "read"), T0 + 4700, T0 + 6700)     # 데이터는 T0+5000 까지
    assert cells[0].cover_ms == 300 and cells[0].value is None and cells[1].value is None


def test_increment_becomes_per_second(tmp_path):
    f = F("pause", "ethtool", "netdev:e", "tx_pause_frames", "count", "increment", const(10.0))
    r, idx = _run(tmp_path, [f], n=20, periods={"ethtool": 5000})
    assert values(regrid(idx, _col(r, "tx_pause_frames"), T0 + 5000, T0 + 10_000)) == [2.0] * 5


def test_state_goes_only_to_the_bin_of_its_window_end(tmp_path):
    f = F("pause", "ethtool", "netdev:e", "pcie_stalled_rd", "pct", "state", lambda i, t: float(i))
    r, idx = _run(tmp_path, [f], n=20, periods={"ethtool": 5000})
    v = values(regrid(idx, _col(r, "pcie_stalled_rd"), T0 + 5000, T0 + 10_000))
    assert v == [None, None, None, None, 9.0]


def test_partial_and_reset_rows_keep_values_skip_is_ignored(tmp_path):
    f = F("link", "link", "d", "read", "GBps", "rate", const(1.0))
    st = {(2, "link"): "partial", (3, "link"): "reset"}
    r, idx = _run(tmp_path, [f], n=6, statuses=st)
    assert values(regrid(idx, _col(r, "read"), T0, T0 + 6000)) == [1.0] * 6


def test_late_rows_are_marked_degraded(tmp_path):
    f = F("link", "link", "d", "read", "GBps", "rate", const(1.0))
    r, idx = _run(tmp_path, [f], n=6, late_rows={2})
    cells = regrid(idx, _col(r, "read"), T0, T0 + 6000)
    assert [x.degraded for x in cells] == [False, False, True, False, False, False]


def test_duplicate_windows_count_once(tmp_path):
    f = F("link", "link", "d", "read", "GBps", "rate", const(1.0))
    d = make_run(str(tmp_path / "r"), [f], n=4)
    p = os.path.join(d, "series.csv")
    lines = open(p).read().splitlines()
    with open(p, "w") as fh:
        fh.write("\n".join(lines[:3] + [lines[2]] + lines[3:]) + "\n")     # 같은 줄이 두 번
    r = RunIn(d)
    idx = Index(r)
    assert integral(idx, r.find("read")[0], T0, T0 + 4000) == pytest.approx(4.0)


def test_sum_of_columns_and_stats(tmp_path):
    fs = [F("memory", "imc", "socket:0", "dram_read", "GBps", "rate", const(3.0)),
          F("memory", "imc", "socket:0", "dram_write", "GBps", "rate", lambda i, t: None if i == 1 else 1.0)]
    r, idx = _run(tmp_path, fs, n=4)
    v = values(regrid_sum(idx, r.find("dram_read") + r.find("dram_write"), T0, T0 + 4000))
    assert v == [4.0, None, 4.0, 4.0]
    s = stats([1.0, 2.0, 3.0, 4.0, None])
    assert s["n"] == 4 and s["p50"] == pytest.approx(2.5) and s["p95"] == pytest.approx(3.85)
    assert regrid_sum(idx, [], T0, T0 + 1000) is None
