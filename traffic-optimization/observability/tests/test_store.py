# Copyright 2026 ACRYL Inc. and the JONATHAN GPUBASE Fabric contributors
# SPDX-License-Identifier: MPL-2.0
#
# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""series.csv 쓰기: 표시한 구간만 남기기(앞뒤 여유), 보관 한도 자르기, 감싼 작업의 사후 보고서."""
import csv
import json

from observability import page
from observability import store as st
from observability.__main__ import main

from test_collect import host        # noqa: F401  (fixture)

H = "tick_ms,v\n"


def ticks(path):
    return [int(r["tick_ms"]) for r in csv.DictReader(open(path))]


def feed(s, a, b, step=100):
    for t in range(a, b + 1, step):
        s.add(t, f"{t},1\n")


def test_without_marks_every_row_is_kept(tmp_path):
    s = st.RowStore(str(tmp_path / "s.csv"), H, 100)
    feed(s, 100, 1000)
    s.close()
    assert ticks(tmp_path / "s.csv") == list(range(100, 1001, 100))
    assert s.as_dict()["segments_only"] is False and s.rows == s.total == 10


def test_only_marked_segments_with_their_margins_are_kept(tmp_path):
    s = st.RowStore(str(tmp_path / "s.csv"), H, 100, pre_ms=200, post_ms=200)
    feed(s, 100, 3000)                                   # 표시 전: 다 쓴다
    s.on_marks([(3000, "start", "a")])                   # 첫 start: 그 전 줄을 지우고 앞 200 ms 부터
    feed(s, 3100, 4000)
    s.on_marks([(4000, "end", "a"), (4050, "mark", "p")])
    feed(s, 4100, 6000)                                  # 끝 + 200 ms 까지만
    s.on_marks([(6000, "start", "b")])                   # 다음 구간: 들고 있던 앞 여유분부터
    feed(s, 6100, 6500)
    s.close()
    kept = ticks(tmp_path / "s.csv")
    assert kept == list(range(2900, 4201, 100)) + list(range(5900, 6501, 100))   # 줄 4200 = (4100, 4200] 창
    assert s.segments_only and s.total == 65 and s.rows == len(kept)


def test_the_baseline_before_the_job_survives_the_first_start(tmp_path):
    s = st.RowStore(str(tmp_path / "s.csv"), H, 100, pre_ms=200, post_ms=200)
    feed(s, 100, 500)
    s.base_end_ms = 500                                  # 작업을 이 틱 뒤에 시작했다: 여기까지가 기준 구간
    feed(s, 600, 3000)
    s.on_marks([(3000, "start", "a")])                   # 기준 구간은 남기고 그 뒤만 지운다
    feed(s, 3100, 3300)
    s.on_marks([(3300, "end", "a")])
    feed(s, 3400, 3600)
    s.close()
    assert ticks(tmp_path / "s.csv") == list(range(100, 501, 100)) + list(range(2900, 3501, 100))
    assert s.rows == 5 + 7


def test_a_start_inside_the_baseline_margin_writes_no_row_twice(tmp_path):
    s = st.RowStore(str(tmp_path / "s.csv"), H, 100, pre_ms=300, post_ms=0)
    feed(s, 100, 500)
    s.base_end_ms = 500
    feed(s, 600, 700)
    s.on_marks([(650, "start", "a")])                    # 앞 여유(350~)가 기준 구간과 겹친다
    feed(s, 800, 900)
    s.close()
    assert ticks(tmp_path / "s.csv") == list(range(100, 901, 100))


def test_a_start_read_late_still_writes_the_rows_after_it(tmp_path):
    s = st.RowStore(str(tmp_path / "s.csv"), H, 100, pre_ms=0, post_ms=0)
    feed(s, 100, 1000)
    s.on_marks([(1000, "start", "a")])
    feed(s, 1100, 1500)
    s.on_marks([(1200, "end", "a")])                     # end 를 300 ms 늦게 읽었다: 이미 쓴 줄은 그대로
    feed(s, 1600, 2000)
    s.on_marks([(2500, "start", "b")])                   # 늦게 읽은 start(2500): 들고 있던 줄 중 뒤만
    s.close()
    assert ticks(tmp_path / "s.csv") == list(range(1100, 1501, 100))


def test_keep_trims_the_file_to_the_recent_window_and_readers_see_whole_files(tmp_path, monkeypatch):
    monkeypatch.setattr(st, "TRIM_SLACK_MS", 1000)
    p = tmp_path / "s.csv"
    s = st.RowStore(str(p), H, 100, keep_ms=2000)
    feed(s, 100, 3200)                                   # 가장 오래된 줄이 2000 + 1000 ms 를 넘는 순간 자른다
    assert s.trims == 1 and ticks(p)[0] == 1300 and ticks(p)[-1] == 3200
    feed(s, 3300, 6200)                                  # 4400, 5600 에서 다시 자른다
    s.close()
    rows = page.tail_rows(str(p))
    assert s.trims == 3 and [int(r["tick_ms"]) for r in rows] == list(range(3700, 6201, 100))
    assert s.as_dict()["keep_s"] == 2 and s.rows == len(rows) and s.total == 62
    assert not (tmp_path / "s.csv.trim").exists()


def test_a_marked_job_keeps_its_segment_and_gets_one_report_at_the_end(host, tmp_path, monkeypatch):
    h, env, stats = host
    spawned = []
    monkeypatch.setattr(page, "spawn", lambda *a, **k: spawned.append(a))
    out = tmp_path / "r"
    job = ('sleep 0.4; echo "$(date +%s%3N),start,hot" >> "$PROF_MARK"; sleep 0.4; '
           'echo "$(date +%s%3N),end,hot" >> "$PROF_MARK"; sleep 0.4')
    assert main(["collect", "--out", str(out), "-i", "0.05", "--channels", "link", "--no-tools", "--pre", "0.1",
                 "--post", "0.1", "--html", str(tmp_path / "p.html"), "--html-every", "1", "--", "sh", "-c", job],
                env=env) == 0
    assert spawned == [] and (tmp_path / "p.html").exists()        # 수집 중 페이지 없음, 끝날 때 한 장
    seg = json.load(open(out / "summary.json"))["segments"][0]
    kept = ticks(out / "series.csv")
    run = json.load(open(out / "run.json"))
    base = [t for t in kept if t <= run["task"]["start_ms"]]         # 작업 전 기준 구간(--pre)은 남는다
    rest = kept[len(base):]
    assert base and base[-1] <= run["task"]["start_ms"]
    assert rest[0] > seg["start_ms"] - 100 - 50 - 1 and rest[-1] < seg["end_ms"] + 100 + 50 + 51
    assert run["store"]["segments_only"] and run["rows"] == len(kept) < run["store"]["rows_total"]


def test_the_report_has_a_table_and_a_timeline_per_segment(host, tmp_path):
    h, env, stats = host
    out = tmp_path / "r"
    m = 'echo "$(date +%s%3N),{},{}" >> "$PROF_MARK"'
    job = "; ".join([m.format("start", "load"), "sleep 0.2", m.format("end", "load"), "sleep 0.3",
                     m.format("start", "train"), "sleep 0.1", m.format("mark", "step 1"), "sleep 0.2"])
    assert main(["collect", "--out", str(out), "-i", "0.05", "--channels", "link", "--no-tools", "--pre", "0.1",
                 "--post", "0.1", "--html", str(tmp_path / "p.html"), "--", "sh", "-c", job], env=env) == 0
    text = (tmp_path / "p.html").read_text()
    assert "표시한 구간 (2개)" in text and "표시한 구간만 저장" in text
    assert text.count("<h3>구간 ") == 2 and text.count("<svg") >= 3            # 토폴로지 + 구간마다 타임라인
    assert "끝 표시 없음(작업 끝에서 닫음)" in text                          # train 은 end 없이 작업이 끝났다
    assert "load 시작" in text and "load 끝" in text and "step 1" in text and "train 끝" not in text
    assert text.count("<table class=sum>") == 3                              # 목록 + 구간마다 요약 표
    assert main(["page", str(out), "--html", str(tmp_path / "again.html")]) == 0     # 사후에 다시 그려도 같다
    assert (tmp_path / "again.html").read_text().count("<h3>구간 ") == 2


def test_monitoring_keeps_the_last_30_minutes_by_default_and_keep_is_checked(host, tmp_path, monkeypatch):
    from test_collect import FakeTime, run
    h, env, stats = host
    monkeypatch.setattr(st, "TRIM_SLACK_MS", 2000)
    c, status = run(env, tmp_path / "k", FakeTime(), duration_s=12, keep_s=3)
    kept = ticks(tmp_path / "k" / "series.csv")
    doc = json.load(open(tmp_path / "k" / "run.json"))
    assert status == "finished" and doc["store"]["trims"] >= 1 and doc["store"]["keep_s"] == 3
    assert kept[-1] - kept[0] <= 3000 + 2000 and doc["rows"] == len(kept) < doc["store"]["rows_total"]
    # 명령줄: 기본 1800초, 0 이면 다 남김, 감싼 작업에는 쓰지 않는다
    assert main(["collect", "--out", str(tmp_path / "d"), "--duration", "1", "--channels", "link", "--no-tools"], env=env) == 0
    assert json.load(open(tmp_path / "d" / "run.json"))["store"]["keep_s"] == 1800
    assert main(["collect", "--out", str(tmp_path / "z"), "--duration", "1", "--channels", "link", "--no-tools",
                 "--keep", "0"], env=env) == 0
    assert json.load(open(tmp_path / "z" / "run.json"))["store"]["keep_s"] is None
    assert main(["collect", "--out", str(tmp_path / "x"), "--keep", "60", "--", "true"], env=env) == 2
    assert main(["collect", "--out", str(tmp_path / "y"), "--keep", "-1"], env=env) == 2
    assert not (tmp_path / "x").exists() and not (tmp_path / "y").exists()
