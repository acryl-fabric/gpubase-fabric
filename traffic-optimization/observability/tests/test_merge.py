# Copyright 2026 ACRYL Inc. and the JONATHAN GPUBASE Fabric contributors
# SPDX-License-Identifier: MPL-2.0
#
# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""merge 명령: 실행 폴더들을 tick_ms 로 외부 조인, 계보 파일, 거부하는 경우. 합성 실행 폴더로만."""
import csv
import json

from observability.__main__ import main


def run_folder(d, node, ticks, interval=1000, status="finished", value=lambda t: t // 1000 % 7, lock=False):
    d.mkdir(parents=True)
    cols = [{"col": "tick_ms", "role": "time"}, {"col": "t_end", "role": "time"}, {"col": "window_ok", "role": "time"},
            {"col": "skipped_ticks", "role": "time"},
            {"col": "link__x__read_GBps", "role": "value", "channel": "link", "metric": "read", "target": "x"}]
    (d / "run.json").write_text(json.dumps({"run_id": f"id-{node}", "node": node, "interval_ms": interval,
                                            "status": status, "columns": cols}))
    with open(d / "series.csv", "w", newline="") as f:
        w = csv.writer(f, lineterminator="\n")
        w.writerow([c["col"] for c in cols])
        for t in ticks:
            w.writerow([t, "x", 0 if t == ticks[0] else 1, 2 if t == ticks[-1] else 0, value(t)])
        if status == "running":
            f.write("99999,half")                       # 덜 쓴 마지막 줄
    if lock:
        (d / ".lock").write_text("")
    return d


def test_runs_are_joined_on_the_tick_grid_with_a_lineage_file(tmp_path, capsys):
    a = run_folder(tmp_path / "a", "n1", [1000, 2000, 3000])
    b = run_folder(tmp_path / "b", "n2", [2000, 3000, 4000], status="running", lock=True)
    out = tmp_path / "m" / "both.csv"
    assert main(["merge", str(a), str(b), "--out", str(out)]) == 0
    assert "아직 수집 중" in capsys.readouterr().err
    rows = list(csv.DictReader(open(out)))
    assert [r["tick_ms"] for r in rows] == ["1000", "2000", "3000", "4000"]
    assert rows[0]["n1/link__x__read_GBps"] == "1" and rows[0]["n2/link__x__read_GBps"] == ""     # 외부 조인
    assert rows[3]["t_end"] == "1970-01-01T00:00:04.000Z" and "n2/window_ok" in rows[0]
    doc = json.load(open(str(out) + ".merge.json"))
    assert doc["rows"] == 4 and "시계 동기" in doc["note"] and doc["csv"] == "both.csv"
    assert doc["columns"]["n2/link__x__read_GBps"]["run_id"] == "id-n2"
    assert doc["columns"]["n2/link__x__read_GBps"]["column"]["metric"] == "read"
    ins = {i["node"]: i for i in doc["inputs"]}
    assert ins["n1"]["window_not_ok_rows"] == 1 and ins["n1"]["skipped_ticks"] == 2 and ins["n2"]["rows"] == 3


def test_merge_refuses_what_it_cannot_join(tmp_path, capsys):
    a = run_folder(tmp_path / "a", "n1", [1000, 2000])
    b = run_folder(tmp_path / "b", "n1", [1000, 2000])
    c = run_folder(tmp_path / "c", "n3", [100, 200], interval=100)
    (tmp_path / "empty").mkdir()
    o = str(tmp_path / "o.csv")
    assert main(["merge", str(a), str(b), "--out", o]) == 2 and "노드 이름이 겹친다" in capsys.readouterr().err
    assert main(["merge", str(a), str(c), "--out", o]) == 2 and "간격이 다른" in capsys.readouterr().err
    assert main(["merge", str(a), str(tmp_path / "empty"), "--out", o]) == 2 and "run.json" in capsys.readouterr().err
    assert main(["merge", str(a), str(c), "--out", str(a / "series.csv")]) == 2          # 입력 파일을 덮지 않는다
    assert main(["merge", str(a), "--out", o]) == 2
