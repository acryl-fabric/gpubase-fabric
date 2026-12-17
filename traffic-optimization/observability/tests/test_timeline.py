# Copyright 2026 ACRYL Inc. and the JONATHAN GPUBASE Fabric contributors
# SPDX-License-Identifier: MPL-2.0
#
# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""모니터링 페이지: collect --html 이 수집 중 별도 프로세스로 다시 쓰고, 끝나면 새로고침 없이 마지막으로 쓴다.
page 명령과 series.csv 꼬리 읽기."""
import json
import re

import pytest

from observability import page, timeline
from observability.run import write_atomic

from test_collect import FakeTime, host, run      # noqa: F401  (host 는 fixture)


class Done:
    """끝난 페이지 프로세스 흉내."""
    returncode, errfile = 0, None

    def poll(self):
        return 0

    def wait(self, timeout=None):
        return 0


def test_collect_writes_the_monitoring_page(host, tmp_path):
    h, env, stats = host
    calls = []

    def render(out, html, window_s, refresh_s):           # 수집 중 페이지: 같은 함수를 그 자리에서 부른다
        calls.append((window_s, refresh_s))
        write_atomic(html, page.render_run(out, window_s, refresh_s))
        assert "http-equiv='refresh' content='10'" in open(html).read()
        return Done()
    out, html = tmp_path / "r", tmp_path / "mon.html"
    ft = FakeTime()
    c, status = run(env, out, ft, duration_s=25, html=str(html), html_every_s=10, render=render)
    assert calls == [(1800, 10.0)] * len(calls) and len(calls) >= 2               # 수집 중 10초마다
    text = html.read_text()                                                       # 끝: 이 프로세스가 마지막 판
    assert "http-equiv='refresh'" not in text and "상태 <b>finished</b>" in text and "수집 끝 — 마지막 30분" in text
    for title in ("RNIC 17:00.0", "nvme0 98:00.0", "노드 압박 (PSI)"):           # NVMe 는 커널 이름
        assert title in text
    assert text.count("<svg") == 2                                                # 토폴로지 + 타임라인


def test_a_page_still_drawing_is_not_started_again_and_is_awaited_at_the_end(host, tmp_path):
    h, env, stats = host
    log = []

    class Busy:
        returncode, errfile = None, None

        def poll(self):
            return self.returncode

        def wait(self, timeout=None):            # 기다릴 때 run.json 은 아직 수집 중이어야 한다
            log.append(("wait", timeout, json.load(open(tmp_path / "r" / "run.json"))["status"]))
            self.returncode = 0
            return 0
    procs = []

    def render(out, html, window_s, refresh_s):
        procs.append(Busy())
        return procs[-1]
    ft = FakeTime()
    c, status = run(env, tmp_path / "r", ft, duration_s=35, html=str(tmp_path / "p.html"), html_every_s=10, render=render)
    assert status == "finished" and len(procs) == 1                 # 앞의 판이 안 끝나 다시 띄우지 않았다
    assert log == [("wait", 30, "running")]              # 끝낼 때 먼저 거두고, 그다음 최종 run.json·마지막 판
    assert "상태 <b>finished</b>" in (tmp_path / "p.html").read_text()


def test_a_failed_page_process_is_recorded_and_collection_goes_on(host, tmp_path):
    import io as _io
    h, env, stats = host

    class Failed(Done):
        returncode = 1

        def __init__(self):
            self.errfile = _io.BytesIO(b"Traceback ...\nValueError: broken\n")

        def poll(self):
            return 1
    ft = FakeTime()
    c, status = run(env, tmp_path / "r", ft, duration_s=25, html=str(tmp_path / "p.html"), html_every_s=10,
                    render=lambda *a: Failed())
    assert status == "finished"
    ev = [json.loads(x) for x in open(tmp_path / "r" / "events.jsonl")]
    errs = [e for e in ev if e["kind"] == "html_error"]
    assert errs and errs[0]["returncode"] == 1 and errs[0]["error"].endswith("ValueError: broken")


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


def test_gpu_device_state_is_drawn_against_its_limit():
    def col(name, metric, unit, dims):
        return {"col": name, "role": "value", "kind": "gauge", "group": "gpu", "channel": "gpu", "target": "0000:ca:00.0",
                "metric": metric, "unit": unit, "dims": dims}
    cols = [col("m", "mem_used", "GiB", {"limit": 48.0}), col("p", "power", "W", {"limit": 300.0}),
            col("c", "sm_clock", "MHz", {}), col("t", "temperature", "degC", {})]
    topo = {"devices": [{"id": "0000:ca:00.0", "kind": "gpu", "physfn": None, "link": None}], "links": []}
    charts = timeline.strips(topo, cols)[0][3]
    assert [(t, y, u) for t, y, u, _ in charts] == [("메모리 사용량 (축 = 전체)", 48.0, "GiB"), ("전력 (축 = 한도)", 300.0, "W"),
                                                    ("SM 클럭", None, "MHz"), ("온도", 100, "°C")]
    rows = [{"tick_ms": "1000", "win.gpu.start_ms": "0", "win.gpu.end_ms": "1000", "m": "12", "p": "150", "c": "1800", "t": "61"}]
    svg = timeline.timeline_svg(topo, cols, rows)
    assert "48 GiB" in svg and "300 W" in svg and "평균 61" in svg


def test_nvme_latency_is_queue_depth_over_requests_and_empty_without_requests():
    def col(name, metric, unit):
        return {"col": name, "role": "value", "kind": "rate", "group": "link", "channel": "link", "target": "0000:98:00.0",
                "metric": metric, "unit": unit, "dims": {}}
    cols = [col("ri", "read_iops", "per_s"), col("rq", "read_qdepth", "reqs"), col("wi", "write_iops", "per_s"),
            col("wq", "write_qdepth", "reqs")]
    topo = {"devices": [{"id": "0000:98:00.0", "kind": "nvme", "physfn": None, "link": None}], "links": []}
    charts = timeline.strips(topo, cols)[0][3]
    assert [t for t, *_ in charts] == ["평균 지연 (요청당)", "큐 깊이 (평균 처리 중 요청)"]
    assert charts[0][3][0] == ("읽기", ("div", "rq", "ri", 1000.0), False)
    rows = [{"tick_ms": str(t), "win.link.start_ms": str(t - 1000), "win.link.end_ms": str(t), "ri": "10000", "rq": "8",
             "wi": "0", "wq": "0"} for t in (1000, 2000)]
    svg = timeline.timeline_svg(topo, cols, rows)
    assert "읽기: 평균 0.8 · p95 0.8 · 최대 0.8" in svg and "쓰기: 값 없음" in svg     # 쓰기 요청이 없으면 지연도 없다


def test_socket_strip_has_node_cpu_against_its_cpu_count():
    def col(name, metric):
        return {"col": name, "role": "value", "kind": "rate", "group": "cpu", "channel": "kernel", "target": "socket:1",
                "metric": metric, "unit": "cores", "dims": {"limit": 64}}
    cols = [col("b", "cpu_busy"), col("s", "cpu_system"), col("q", "cpu_softirq"), col("w", "cpu_iowait"), col("u", "cpu_user")]
    topo = {"devices": [], "links": [], "sockets": [{"id": "socket:1", "numa": ["numa:1"]}]}
    title, sub, kind, charts = timeline.strips(topo, cols)[0]
    assert title == "소켓 1" and sub.startswith("NUMA 1")
    assert charts == [("CPU 사용 (축 = CPU 수)", 64, "코어", [("사용", "b", False), ("커널", "s", True),
                                                             ("softirq", "q", True), ("I/O 대기", "w", True)])]


def test_lines_break_at_two_empty_windows_and_a_lone_value_is_a_dot():
    cols = [{"col": "v", "role": "value", "kind": "rate", "group": "link", "channel": "link", "target": "0000:98:00.0",
             "metric": "read", "unit": "GBps", "dims": {}}]
    topo = {"devices": [{"id": "0000:98:00.0", "kind": "nvme", "physfn": None, "link": None}], "links": []}
    vals = ["1", "2", "", "", "3", "4", "", "5", "", "", "6"]          # 빈 창 하나(4→5)는 잇는다
    rows = [{"tick_ms": str(1000 * (i + 1)), "win.link.start_ms": str(1000 * i), "win.link.end_ms": str(1000 * (i + 1)), "v": v}
            for i, v in enumerate(vals)]
    svg = timeline.timeline_svg(topo, cols, rows)
    assert svg.count("<polyline") == 2 and svg.count("<circle") == 1
    # 5초마다 읽는 묶음: 사이 줄은 status=skip 이라 끊지 않는다
    rows = [{"tick_ms": str(1000 * (i + 1)), "status.link": "ok" if i % 5 == 4 else "skip",
             "win.link.start_ms": str(1000 * (i - 4)) if i % 5 == 4 else "", "win.link.end_ms": str(1000 * (i + 1)) if i % 5 == 4 else "",
             "v": "2" if i % 5 == 4 else ""} for i in range(15)]
    svg = timeline.timeline_svg(topo, cols, rows)
    assert svg.count("<polyline") == 1 and svg.count("<circle") == 0


def test_nic_strip_uses_the_line_rate_and_shows_pcie_stalls():
    def col(name, metric, unit, kind, channel="pause"):
        return {"col": name, "role": "value", "kind": kind, "group": "ethtool", "channel": channel, "target": "netdev:e0",
                "metric": metric, "unit": unit, "dims": {}}
    cols = [col("b", "tx_phy", "GBps", "rate", channel="link"), col("s", "pcie_stalled_wr", "pct", "gauge"),
            col("o", "rx_buffer_over_85pct", "count", "increment")]
    topo = {"devices": [{"id": "0000:17:00.0", "kind": "nic", "rdma": False, "physfn": None, "link": "link:c",
                         "netdevs": ["netdev:e0"], "rdma_ports": [], "block_devices": []}],
            "links": [{"id": "link:c", "cap_GBps": 31.5}], "netdevs": [{"id": "netdev:e0", "line_GBps": 25.0}]}
    charts = {t: (y, u) for t, y, u, _ in timeline.strips(topo, cols)[0][3]}
    assert charts["netdev·포트 바이트 (추정)"] == (25.0, "GB/s")                # PCIe 31.5 가 아니라 회선 25
    assert charts["NIC PCIe 정체 (%)"] == (100, "%") and "NIC 버퍼 압박·버림 (초당)" in charts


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


def test_live_pages_are_drawn_by_a_separate_process_without_skipping_ticks(host, tmp_path, monkeypatch):
    """*1 실험에서 페이지를 수집 프로세스의 스레드로 그리자 그리는 동안 GIL 을 쥐어 0.1초 간격에서 틱의 1.4%를
    놓쳤다. 이제 수집 중 페이지는 실제로 별도 프로세스(python -m observability page)가 그린다. 실제 시계로 돈다."""
    import csv
    from observability.collect import Collector
    h, env, stats = host
    spawned = []
    orig = page.spawn

    def spy(*a, **kw):
        spawned.append(a)
        return orig(*a, **kw)
    monkeypatch.setattr(page, "spawn", spy)
    out = tmp_path / "live"
    c = Collector(env, str(out), interval_ms=50, duration_s=1.5, channels=["link"], tools=False,
                  html=str(tmp_path / "live.html"), html_every_s=0.2)
    assert c.run() == "finished"
    rows = list(csv.DictReader(open(out / "series.csv")))
    assert spawned and sum(int(r["skipped_ticks"]) for r in rows) <= 2
    assert not [x for x in open(out / "events.jsonl") if "html_error" in x]
    assert "상태 <b>finished</b>" in (tmp_path / "live.html").read_text()


def test_spawned_page_process_draws_a_live_page(host, tmp_path):
    h, env, stats = host
    ft = FakeTime()
    run(env, tmp_path / "r", ft, duration_s=5)
    p = page.spawn(str(tmp_path / "r"), str(tmp_path / "x.html"), 60, 10)
    assert p.wait(timeout=60) == 0, (p.errfile.seek(0), p.errfile.read())
    p.errfile.close()
    text = (tmp_path / "x.html").read_text()
    assert "<meta http-equiv='refresh' content='10'>" in text and "수집 중 — 최근 1분, 10초마다 갱신" in text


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


def test_spawn_passes_absolute_paths_after_options_and_runs_from_the_package(tmp_path, monkeypatch):
    import os
    import subprocess
    seen = {}

    class P:
        pass

    def fake_popen(cmd, **kw):
        seen.update(cmd=cmd, **kw)
        return P()
    monkeypatch.setattr(subprocess, "Popen", fake_popen)
    monkeypatch.chdir(tmp_path)
    p = page.spawn("-run", "-page.html", 1800, 10)
    cmd = seen["cmd"]
    assert cmd[cmd.index("--") + 1] == str(tmp_path / "-run")            # '-'로 시작하는 폴더도 위치 인자
    assert f"--html={tmp_path / '-page.html'}" in cmd and "--window=1800" in cmd and "--refresh=10" in cmd
    assert seen["cwd"] == os.path.dirname(os.path.dirname(page.__file__)) and seen["start_new_session"]
    assert seen["stderr"] is p.errfile                                     # 파이프가 아니라 파일
    p.errfile.close()


def test_a_real_page_process_that_fails_is_recorded(host, tmp_path):
    h, env, stats = host
    ft = FakeTime()
    c, _ = run(env, tmp_path / "r", ft, duration_s=3)
    c._render = page.spawn(str(tmp_path / "nope"), str(tmp_path / "x.html"), 60, 10)   # 실행 폴더가 아니다
    c.events = __import__("observability.collect", fromlist=["Events"]).Events(str(tmp_path / "ev.jsonl"))
    assert c._reap(wait_s=60)
    c.events.close()
    ev = [json.loads(x) for x in open(tmp_path / "ev.jsonl")]
    assert ev[0]["kind"] == "html_error" and ev[0]["returncode"] == 2 and "run.json 가 없다" in ev[0]["error"]


def test_a_page_process_that_does_not_finish_is_killed(host, tmp_path):
    import subprocess
    h, env, stats = host
    log = []

    class Stuck:
        returncode, errfile = None, None

        def poll(self):
            return self.returncode

        def wait(self, timeout=None):
            if self.returncode is None and timeout == 30:
                log.append("waited")
                raise subprocess.TimeoutExpired("page", timeout)
            return self.returncode

        def kill(self):
            log.append("kill")
            self.returncode = -9
    ft = FakeTime()
    c, status = run(env, tmp_path / "r", ft, duration_s=15, html=str(tmp_path / "p.html"), html_every_s=10,
                    render=lambda *a: Stuck())
    assert status == "finished" and log == ["waited", "kill"]
    kinds = [json.loads(x)["kind"] for x in open(tmp_path / "r" / "events.jsonl")]
    assert "html_timeout" in kinds and "html_error" in kinds              # 죽인 것도 실패로 남는다
    assert not (tmp_path / "r" / ".lock").exists()


def test_a_final_page_that_cannot_be_drawn_leaves_a_static_notice(host, tmp_path, monkeypatch):
    h, env, stats = host

    def broken(*a, **kw):
        raise ValueError("깨진 줄")
    monkeypatch.setattr(page, "render_run", broken)
    ft = FakeTime()
    c, status = run(env, tmp_path / "r", ft, duration_s=15, html=str(tmp_path / "p.html"), html_every_s=10,
                    render=lambda *a: Done())
    text = (tmp_path / "p.html").read_text()
    assert status == "finished" and "페이지를 그리지 못했다" in text and "http-equiv" not in text
    assert not (tmp_path / "r" / ".lock").exists()
    assert json.load(open(tmp_path / "r" / "run.json"))["status"] == "finished"


def test_a_page_path_that_is_a_run_folder_file_is_refused(host, tmp_path):
    from observability.__main__ import main
    h, env, stats = host
    out = tmp_path / "r"
    assert main(["collect", "--out", str(out), "--duration", "1", "--html", str(out / "series.csv")], env=env) == 2
    assert not out.exists()                                                # 폴더를 만들기 전에 거부
    ft = FakeTime()
    run(env, out, ft, duration_s=3)
    assert main(["page", str(out), "--html", str(out / "run.json")]) == 2


@pytest.mark.parametrize("opts", [["--html-every", "0"], ["--html-every", "0.5"], ["--html-window", "0"]])
def test_page_refresh_options_are_checked_before_the_run_folder_is_made(host, tmp_path, opts):
    from observability.__main__ import main
    h, env, stats = host
    out = tmp_path / "r"
    assert main(["collect", "--out", str(out), "--duration", "1", "--html", str(tmp_path / "p.html"), *opts],
                env=env) == 2
    assert not out.exists()


def test_page_command_checks_window_and_refresh(host, tmp_path):
    from observability.__main__ import main
    h, env, stats = host
    ft = FakeTime()
    run(env, tmp_path / "r", ft, duration_s=3)
    for opts in (["--window", "0"], ["--refresh", "0"]):
        assert main(["page", str(tmp_path / "r"), "--html", str(tmp_path / "p.html"), *opts]) == 2


def test_a_sub_second_refresh_never_becomes_zero(host, tmp_path):
    h, env, stats = host
    c, _ = run(env, tmp_path / "r", FakeTime(), duration_s=2)
    text = timeline.page(c.topo, c.run_doc(), [], "t", "s", refresh_s=0.2)
    assert "<meta http-equiv='refresh' content='1'>" in text


def test_tail_rows_skips_broken_rows_instead_of_failing(tmp_path):
    p = tmp_path / "s.csv"
    p.write_text("tick_ms,t_end,v\n1000,x,1\n2000,x\nabc,x,3\n3000,x,3,extra\n4000,x,4\n\xff\xfe\n")
    assert [r["tick_ms"] for r in page.tail_rows(str(p))] == ["1000", "4000"]
    assert [r["tick_ms"] for r in page.tail_rows(str(p), window_ms=5000, chunk=8)] == ["1000", "4000"]
