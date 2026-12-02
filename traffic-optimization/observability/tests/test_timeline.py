# Copyright 2026 ACRYL Inc. and the JONATHAN GPUBASE Fabric contributors
# SPDX-License-Identifier: MPL-2.0
#
# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""모니터링 페이지: collect --html 이 수집 중 다시 쓰고, 끝나면 새로고침 없이 마지막으로 쓴다.
page 명령과 series.csv 꼬리 읽기."""
import re

import pytest

from observability import page, timeline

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


def test_a_slow_page_does_not_make_collection_skip_ticks(host, tmp_path, monkeypatch):
    """*1 실험에서 100 ms 간격에 페이지를 5초마다 다시 쓰자 실행마다 틱을 6~17개 놓쳤다. 그리기를 수집
    스레드에서 빼면 놓치지 않는다. 실제 시계로 돈다: 그리기 한 번에 0.3초, 간격 0.05초, 1.2초 동안."""
    import csv
    import time as real_time
    from observability.collect import Collector
    h, env, stats = host
    orig = timeline.page

    def slow(*a, **kw):
        real_time.sleep(0.3)
        return orig(*a, **kw)
    monkeypatch.setattr(timeline, "page", slow)
    out = tmp_path / "slow"
    c = Collector(env, str(out), interval_ms=50, duration_s=1.2, channels=["link"], tools=False,
                  html=str(tmp_path / "slow.html"), html_every_s=0.1)
    assert c.run() == "finished"
    rows = list(csv.DictReader(open(out / "series.csv")))
    assert sum(int(r["skipped_ticks"]) for r in rows) <= 2       # 같은 스레드에서 그리면 10개 넘게 놓친다
    assert "상태 <b>finished</b>" in (tmp_path / "slow.html").read_text()


def test_page_command_draws_a_finished_run(host, tmp_path):
    from observability.__main__ import main
    h, env, stats = host
    ft = FakeTime()
    run(env, tmp_path / "r", ft, duration_s=20)
    assert main(["page", str(tmp_path / "r"), "--html", str(tmp_path / "all.html")]) == 0
    text = (tmp_path / "all.html").read_text()
    assert "실행 전체" in text and "줄 20" in text and "http-equiv" not in text
    assert main(["page", str(tmp_path / "r"), "--html", str(tmp_path / "w.html"), "--window", "5"]) == 0
    assert "줄 6" in (tmp_path / "w.html").read_text()            # 마지막 줄과 그 5초 전까지(양 끝 포함)
    assert main(["page", str(tmp_path / "nope"), "--html", str(tmp_path / "n.html")]) == 2


def _csv(path, ticks, partial=None):
    with open(path, "w") as f:
        f.write("tick_ms,t_end,v\n")
        for t in ticks:
            f.write(f"{t},x,{t // 1000}\n")
        if partial:
            f.write(partial)


@pytest.mark.parametrize("chunk", [16, 64, 1 << 20])
def test_tail_rows_reads_only_the_window_from_the_end(tmp_path, chunk):
    p = tmp_path / "s.csv"
    _csv(p, range(1000, 61000, 1000))
    rows = page.tail_rows(str(p), window_ms=10000, chunk=chunk)
    assert [int(r["tick_ms"]) for r in rows] == list(range(50000, 61000, 1000))
    assert rows[0] == {"tick_ms": "50000", "t_end": "x", "v": "50"}
    assert len(page.tail_rows(str(p), chunk=chunk)) == 60


def test_tail_rows_drops_a_half_written_last_line_and_handles_empty_files(tmp_path):
    p = tmp_path / "s.csv"
    _csv(p, [1000, 2000, 3000], partial="4000,x")
    assert [r["tick_ms"] for r in page.tail_rows(str(p))] == ["1000", "2000", "3000"]
    assert [r["tick_ms"] for r in page.tail_rows(str(p), window_ms=1000, chunk=8)] == ["2000", "3000"]
    _csv(p, [])
    assert page.tail_rows(str(p), window_ms=1000) == []
    p.write_text("tick_ms,t_e")                                  # 헤더도 덜 써졌다
    assert page.tail_rows(str(p)) == []
