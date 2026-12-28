# Copyright 2026 ACRYL Inc. and the JONATHAN GPUBASE Fabric contributors
# SPDX-License-Identifier: MPL-2.0
#
# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""예제 실행 폴더(tests/examples, 합성 데이터)가 출력 형식 v1alpha1(docs/FORMATS.md)대로이고 표준 csv·json 만으로
읽히는지. 형식을 바꾸면 make_examples.py 로 예제를 다시 만들고 문서를 함께 고친다."""
import csv
import json
import math
import os

import pytest

from observability.__main__ import main

EX = os.path.join(os.path.dirname(os.path.abspath(__file__)), "examples")
ROLES = {"time", "window", "status", "fail", "value", "quality"}
STATUS = {"ok", "partial", "error", "timeout", "reset", "skip"}


def load(name):
    d = os.path.join(EX, name)
    run = json.load(open(os.path.join(d, "run.json"), encoding="utf-8"))
    topo = json.load(open(os.path.join(d, "topology.json"), encoding="utf-8"))
    with open(os.path.join(d, "series.csv"), newline="", encoding="utf-8") as f:
        rows = list(csv.DictReader(f))
    events = [json.loads(line) for line in open(os.path.join(d, "events.jsonl"), encoding="utf-8")]
    return d, run, topo, rows, events


@pytest.mark.parametrize("name", ["normal", "partial", "idle"])
def test_example_run_folders_follow_the_format(name):
    d, run, topo, rows, events = load(name)
    assert run["schema"] == "gpubase-fabric.observation-run/v1alpha1" and run["status"] == "finished"
    assert topo["schema"] == "gpubase-fabric.topology/v1alpha1"
    cols = run["columns"]
    assert [c["col"] for c in cols] == list(rows[0])                       # 열 사전 = CSV 머리줄(순서까지)
    assert {c["role"] for c in cols} <= ROLES and run["rows"] == len(rows)
    ticks = [int(r["tick_ms"]) for r in rows]
    assert ticks == sorted(set(ticks)) and all(t % run["interval_ms"] == 0 for t in ticks)
    for c in cols:
        if c["role"] == "value":
            assert {"channel", "group", "target", "metric", "unit", "kind", "source", "verified"} <= set(c)
            for r in rows:
                v = r[c["col"]]
                assert v == "" or math.isfinite(float(v))                  # 빈 칸 = 값 없음, 0 은 0
        if c["role"] == "status":
            assert {r[c["col"]] for r in rows} <= STATUS
    for c in cols:                                                         # 값이 있으면 그 묶음의 창이 있다
        if c["role"] == "value":
            g = c["group"]
            assert all(r[f"win.{g}.end_ms"] for r in rows if r[c["col"]] != "")
    assert all({"t_ms", "kind"} <= set(e) for e in events)
    assert open(os.path.join(d, "marks.csv")).readline().strip() == "t_ms,kind,name,value,unit"


def test_partial_and_idle_show_the_two_kinds_of_nothing(tmp_path):
    _, _, _, rows, _ = load("partial")
    col = "link__netdev_ens9f1np1__rx_GBps"
    gone = [r for r in rows if r[col] == ""]
    assert gone and all(r["status.link"] == "partial" and "netdev:ens9f1np1=error" in r["fail.link"] for r in gone)
    _, _, _, rows, _ = load("idle")
    assert all(float(r["link__0000_98_00_0__read_GBps"]) == 0 for r in rows)     # 쉬는 노드는 0(빈 칸이 아니다)
    _, _, _, rows, _ = load("normal")
    assert float(rows[-1]["link__0000_98_00_0__read_GBps"]) == pytest.approx(1.024)
    out = tmp_path / "s.json"
    assert main(["summarize", os.path.join(EX, "normal"), "--out", str(out)]) == 0
    assert json.load(open(out))["schema"] == "gpubase-fabric.observation-summary/v1alpha1"
