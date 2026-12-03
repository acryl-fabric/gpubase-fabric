# Copyright 2026 ACRYL Inc. and the JONATHAN GPUBASE Fabric contributors
# SPDX-License-Identifier: MPL-2.0
#
# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""구간 표시(PROF_MARK): 줄 형식, 덧붙는 만큼 읽기, 구간 짝 맞추기, mark 명령, 감싼 작업이 남긴 표시의 요약."""
import json

import pytest

from observability import marks as mk
from observability import summary as sm
from observability.__main__ import main

from test_collect import host        # noqa: F401  (fixture)


def test_lines_are_epoch_ms_kind_and_a_plain_name():
    assert mk.parse_line("1796220084381,start,train\n") == (1796220084381, "start", "train")
    assert mk.parse_line("1796220084381,mark, epoch 3 ") == (1796220084381, "mark", "epoch 3")
    for bad in ("t_ms,kind,name", "", "12.5,start,a", "1,begin,a", "1,start,", "1,start,a,b", '1,start,"a"'):
        assert mk.parse_line(bad) is None


def test_reader_takes_only_complete_lines_and_counts_broken_ones(tmp_path):
    p = tmp_path / "m.csv"
    p.write_text(mk.HEADER + "10,start,a\n11,sta")
    r = mk.Reader(str(p))
    assert r.new() == [(10, "start", "a")]
    with open(p, "a") as f:
        f.write("rt,b\nnot a mark\n12,end,a\n")
    assert r.new() == [(11, "start", "b"), (12, "end", "a")] and r.bad == 1
    assert r.new() == []


def test_segments_pair_by_name_and_close_what_is_left_open():
    entries = [(100, "start", "load"), (150, "start", "load"), (200, "end", "load"), (210, "end", "nope"),
               (300, "start", "train"), (320, "mark", "epoch1"), (400, "start", "eval"), (450, "end", "eval"),
               (500, "start", "load")]
    segs, points = mk.segments(entries, end_ms=900)
    assert [(s["name"], s["start_ms"], s["end_ms"], s["open"]) for s in segs] == [
        ("load", 100, 200, False), ("train", 300, 900, True), ("eval", 400, 450, False), ("load (2)", 500, 900, True)]
    assert points == [("epoch1", 320)]


def test_mark_command_appends_to_prof_mark_and_does_nothing_without_it(tmp_path, monkeypatch):
    p = tmp_path / "m.csv"
    monkeypatch.delenv(mk.ENV, raising=False)
    assert main(["mark", "start", "train"]) == 0 and not p.exists()      # 감싸지 않고 돌림
    monkeypatch.setenv(mk.ENV, str(p))
    assert main(["mark", "start", "train"]) == 0 and main(["mark", "end", "train"]) == 0
    assert [e[1:] for e in mk.read(str(p))[0]] == [("start", "train"), ("end", "train")]
    assert main(["mark", "start", "a,b"]) == 2


def test_a_wrapped_job_gets_prof_mark_and_its_segments_are_summarized(host, tmp_path, capsys):
    h, env, stats = host
    out = tmp_path / "r"
    job = ('echo "$(date +%s%3N),start,warm" >> "$PROF_MARK"; sleep 0.2; echo "$(date +%s%3N),end,warm" >> "$PROF_MARK"; '
           'echo "$(date +%s%3N),mark,half" >> "$PROF_MARK"; echo broken >> "$PROF_MARK"; sleep 0.1')
    assert main(["collect", "--out", str(out), "-i", "0.05", "--channels", "link", "--no-tools", "--pre", "0.1",
                 "--post", "0.1", "--", "sh", "-c", job], env=env) == 0
    run = json.load(open(out / "run.json"))
    assert run["marks"] == {"file": "marks.csv", "env": "PROF_MARK", "bad_lines": 1}
    s = json.load(open(out / "summary.json"))
    assert [i["name"] for i in s["intervals"]] == ["run", "warm"]            # 작업 구간 대신 표시한 구간
    assert s["segments"][0]["name"] == "warm" and s["points"][0]["name"] == "half"
    warm = s["intervals"][1]
    assert 150 <= warm["to_ms"] - warm["from_ms"] <= 1000 and "task__task__cpu_cores_cores" in warm["columns"]
    assert main(["summarize", str(out), "--out", str(tmp_path / "s.json")]) == 0
    assert "[warm]" in capsys.readouterr().out
    # 표시가 없으면 지금처럼 작업 구간
    out2 = tmp_path / "r2"
    assert main(["collect", "--out", str(out2), "-i", "0.05", "--channels", "link", "--no-tools", "--pre", "0.1",
                 "--post", "0.1", "--", "sh", "-c", "sleep 0.1"], env=env) == 0
    assert [i["name"] for i in json.load(open(out2 / "summary.json"))["intervals"]] == ["run", "task"]


def test_a_segment_named_like_a_reserved_interval_is_renamed():
    run = {"task": {"start_ms": 0, "end_ms": 100}}
    rows = [{"tick_ms": "100", "win.g.start_ms": "0"}]
    names = [i[0] for i in sm.intervals_for(run, rows, [{"name": "task", "start_ms": 10, "end_ms": 20, "open": False}])]
    assert names == ["run", "task (구간)"]
