# Copyright 2026 ACRYL Inc. and the JONATHAN GPUBASE Fabric contributors
# SPDX-License-Identifier: MPL-2.0
#
# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""모니터링 페이지: collect --html 이 수집 중 다시 쓰고, 끝나면 새로고침 없이 마지막으로 쓴다."""
import re

import pytest

from observability import timeline

from test_collect import FakeTime, host, run      # noqa: F401  (host 는 fixture)


def test_collect_writes_the_monitoring_page(host, tmp_path, monkeypatch):
    h, env, stats = host
    writes = []
    orig = timeline.page

    def spy(*a, **kw):
        writes.append(kw.get("refresh_s"))
        return orig(*a, **kw)
    monkeypatch.setattr(timeline, "page", spy)
    page = tmp_path / "mon.html"
    ft = FakeTime()
    c, status = run(env, tmp_path / "r", ft, duration_s=25, html=str(page), html_every_s=10)
    assert writes[:-1] == [10] * (len(writes) - 1) and len(writes) >= 3     # 수집 중 10초마다
    assert writes[-1] is None                                                # 끝: 새로고침 없음
    text = page.read_text()
    assert "http-equiv='refresh'" not in text and "상태 <b>finished</b>" in text
    for title in ("RNIC 17:00.0", "NVMe 98:00.0", "노드 압박 (PSI)"):
        assert title in text
    assert text.count("<svg") == 2                                           # 토폴로지 + 타임라인


def test_live_page_refreshes_and_has_no_unquoted_self_closing_attributes(host, tmp_path):
    h, env, stats = host
    ft = FakeTime()
    c, _ = run(env, tmp_path / "r2", ft, duration_s=3)
    rows = list(__import__("csv").DictReader(open(tmp_path / "r2" / "series.csv")))
    doc = c.run_doc()
    text = timeline.page(c.topo, doc, rows, "제목 <x>", "부제", refresh_s=10)
    assert "<meta http-equiv='refresh' content='10'>" in text and "제목 &lt;x&gt;" in text
    # 따옴표 없는 속성 값 바로 뒤의 '/>' 는 HTML 이 값의 일부로 읽어 요소가 닫히지 않는다
    assert not re.search(r"=[A-Za-z0-9_#.\-]+/>", text)


def test_increments_are_drawn_per_second_of_their_own_window():
    cols = [{"col": "p", "role": "value", "kind": "increment", "group": "ethtool", "channel": "pause",
             "target": "netdev:x", "metric": "rx_global_pause_frames",
             "dims": {"measure": "frames", "direction": "rx", "priority": "global"}}]
    rows = [{"tick_ms": "5000", "win.ethtool.start_ms": "0", "win.ethtool.end_ms": "5000", "p": "50"}]
    topo = {"devices": [{"id": "0000:17:00.0", "kind": "nic", "rdma": False, "physfn": None, "link": None,
                         "netdevs": ["netdev:x"], "rdma_ports": [], "block_devices": []}], "links": []}
    svg = timeline.timeline_svg(topo, cols, rows)
    assert "평균 10 · p95 10 · 최대 10" in svg                               # 5초에 50번 = 초당 10


def test_no_rows_yet():
    assert "아직 수집된 줄이 없다" in timeline.timeline_svg({"devices": [], "links": []}, [], [])


def test_pause_is_one_series_per_direction_without_double_counting():
    def col(name, prio, xx=None, direction="rx"):
        dims = {"measure": "frames", "direction": direction, "priority": prio}
        if xx:
            dims["xon_xoff"] = xx
        return {"col": name, "role": "value", "kind": "increment", "group": "ethtool", "channel": "pause",
                "target": "netdev:x", "metric": name, "dims": dims}
    mlx5 = [col("all", "all"), col("global", "global"), col("tx_all", "all", direction="tx")]
    assert timeline._pause_series(mlx5, {"netdev:x"}) == [("rx pause", ["all"], False), ("tx pause", ["tx_all"], False)]
    ixgbe = [col("g_xon", "global", "xon"), col("g_xoff", "global", "xoff"), col("p3_xoff", "3", "xoff")]
    assert timeline._pause_series(ixgbe, {"netdev:x"}) == [("rx pause", ["g_xoff", "p3_xoff"], False)]
