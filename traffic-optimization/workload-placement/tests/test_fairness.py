# Copyright 2026 ACRYL Inc. and the JONATHAN GPUBASE Fabric contributors
# SPDX-License-Identifier: MPL-2.0
#
# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""fairness: 관측 실행 폴더(합성)로 데이터 이동 응용들의 대역 유지 공정성 WMMR.

실행 폴더는 관측 툴 형식(v1alpha1)의 필요한 키만 만든다. 값은 합성이다(실장비 값이 아니다)."""
import json

import pytest

from fab import G0, G1, NV, write
from workload_placement.__main__ import main
from workload_placement.fairness import fairness, read_apps, wmmr
from workload_placement.inputs import InputError

T0 = 1_000_000
PORT = "netdev:eth0"
COLS = {   # 열 이름 → (channel, target, scope, direction, dims)
    "g0_in": ("gpu", G0, "pcie_tlp_with_headers", "from_host", {}),
    "g0_out": ("gpu", G0, "pcie_tlp_with_headers", "to_host", {}),
    "g1_in": ("gpu", G1, "pcie_tlp_with_headers", "from_host", {}),
    "g1_out": ("gpu", G1, "pcie_tlp_with_headers", "to_host", {}),
    "tx": ("link", PORT, "phy_port_frames", "from_host", {}),
    "rx": ("link", PORT, "phy_port_frames", "to_host", {}),
    "tx1": ("link", PORT, "phy_port_priority", "from_host", {"priority": "1"}),
    "tx2": ("link", PORT, "phy_port_priority", "from_host", {"priority": "2"}),
    "nv_r": ("link", NV, "block_payload", "to_host", {}),
    "nv_w": ("link", NV, "block_payload", "from_host", {}),
}


def run_dir(tmp_path, rows, marks, progress=(), skew=0, windows=True):
    """rows = [(초, {열: GB/s})], 1초 격자. 초 s 줄의 창은 (s−1)초+5ms ~ s초+5ms. 표시는 벽시계 = 행 시각 + skew.
    progress = [(초, 이름, 누적값, 단위)]."""
    d = tmp_path / "run"
    d.mkdir()
    cols = [{"col": "tick_ms", "role": "time", "type": "int"}]
    if windows:
        cols += [{"col": f"win.w.{k}_ms", "role": "window", "type": "int", "group": "w"} for k in ("start", "end")]
    for name, (ch, tg, sc, dr, dims) in COLS.items():
        c = {"col": name, "role": "value", "type": "float", "channel": ch, "target": tg, "scope": sc,
             "direction": dr, "dims": dims, "unit": "GBps", "kind": "rate"}
        if windows:
            c.update(group="w", window="w")
        cols.append(c)
    write(d / "run.json", {"columns": cols, "clock": {} if skew is None else {"wall_minus_series_ms": skew}})
    lines = [",".join(c["col"] for c in cols)]
    for s, v in rows:
        vals = [str(T0 + 1000 * s)] + ([str(T0 + 1000 * (s - 1) + 5), str(T0 + 1000 * s + 5)] if windows else [])
        lines.append(",".join(vals + [str(v.get(n, 0.0)) for n in COLS]))
    (d / "series.csv").write_text("\n".join(lines) + "\n")
    sk = skew or 0
    text = "t_ms,kind,name,value,unit\n" + "".join(
        f"{T0 + 1000 * a + sk},start,{n}\n{T0 + 1000 * b + sk},end,{n}\n" for n, (a, b) in marks.items())
    text += "".join(f"{T0 + 1000 * s + sk},progress,{n},{v},{u}\n" for s, n, v, u in progress)
    (d / "marks.csv").write_text(text)
    return str(d)


def blocks(tmp_path, alone_a, alone_m, both_a, both_m, **kw):
    """A(GPU0 링크)와 M(진행량 GB): 혼자 A 0~20초, 혼자 M 20~40초, 함께 40~60초. 구간 앞 5초·뒤 2초를 빼면 각
    6~18초 줄(창이 구간 안에 온전히 든 줄)이 남는다. 가장자리 줄은 헛값(99)이라 섞이면 값이 바뀐다."""
    rows, prog, m = [], [], 0.0
    for s in range(0, 61):
        base, off = divmod(s, 20)
        edge = off < 6 or off > 18
        a = 99.0 if edge else (alone_a, 0.0, both_a)[min(base, 2)]
        rows.append((s, {"g0_in": a * 0.9, "g0_out": a * 0.1}))
        rate_m = 99.0 if edge else (0.0, alone_m, both_m)[min(base, 2)]
        m += rate_m
        prog.append((s, "M/run", m, "GB"))
    marks = {"alone/A": (0, 20), "alone/M": (20, 40), "both": (40, 60)}
    return run_dir(tmp_path, rows, marks, prog, **kw)


APPS = {"apps": {"A": {"path": f"gpu:{G0}", "alone": "alone/A"}, "M": {"path": "progress:M/run", "alone": "alone/M"}}}


def test_wmmr_is_min_over_max_retention():
    assert wmmr({"A": 0.6, "B": 0.75}) == pytest.approx(0.8)
    assert wmmr({"A": 0.5, "B": 0.5}) == 1.0
    assert wmmr({"A": 0.0, "B": 0.0}) is None


def test_retention_over_a_gpu_link_and_a_progress_counter(tmp_path):
    r = blocks(tmp_path, alone_a=10.0, alone_m=40.0, both_a=6.0, both_m=30.0)
    d = fairness(r, APPS, mark="both")
    assert d["window"] == {"from_ms": T0 + 45_000, "to_ms": T0 + 58_000}
    a, m = d["apps"]["A"], d["apps"]["M"]
    assert (a["together"], a["alone"], a["unit"]) == (pytest.approx(6.0), pytest.approx(10.0), "GB/s")
    assert (m["together"], m["alone"], m["unit"]) == (pytest.approx(30.0), pytest.approx(40.0), "GB/s")
    assert a["retention"] == pytest.approx(0.6) and m["retention"] == pytest.approx(0.75)
    assert d["wmmr"] == pytest.approx(0.8) and d["min_retention"] == pytest.approx(0.6) and d["worst_app"] == "A"
    assert a["relative"] == pytest.approx(0.8) and m["relative"] == 1.0
    assert d["notes"] == []


def test_equal_misery_scores_one_so_the_low_retention_comes_with_it(tmp_path):
    r = blocks(tmp_path, alone_a=10.0, alone_m=40.0, both_a=5.0, both_m=20.0)
    d = fairness(r, APPS, mark="both")
    assert d["wmmr"] == pytest.approx(1.0) and d["min_retention"] == pytest.approx(0.5)


def test_port_priority_nvme_and_given_alone(tmp_path):
    rows = [(s, {"tx": 9.0, "rx": 1.0, "tx1": 6.0, "tx2": 3.0, "nv_r": 1.5, "nv_w": 0.5}) for s in range(0, 31)]
    r = run_dir(tmp_path, rows, {"both": (0, 30)})
    doc = {"apps": {"R1": {"path": "port:eth0", "priority": 1, "alone": 12.0},
                    "R2": {"path": "port:eth0", "priority": 2, "alone": 4.0},
                    "N": {"path": f"nvme:{NV}", "alone": 2.5}}}
    d = fairness(r, doc, mark="both")
    ret = {n: x["retention"] for n, x in d["apps"].items()}
    assert ret == {"R1": pytest.approx(0.5), "R2": pytest.approx(0.75), "N": pytest.approx(0.8)}
    assert d["apps"]["R1"]["path"] == "port:netdev:eth0/prio1" and d["apps"]["N"]["alone_from"] == "given"
    whole = fairness(r, {"apps": {"P": {"path": "port:eth0", "alone": 20.0}, "N": {"path": f"nvme:{NV}", "alone": 2.0}}},
                     mark="both")
    assert whole["apps"]["P"]["together"] == pytest.approx(10.0)          # 포트는 양방향 합


def test_marks_move_to_row_time_and_rows_without_windows(tmp_path):
    rows = [(s, {"g0_in": 4.0, "g1_in": 2.0}) for s in range(0, 31)]
    r = run_dir(tmp_path, rows, {"both": (0, 30)}, skew=250_000, windows=False)
    doc = {"apps": {"A": {"path": f"gpu:{G0}", "alone": 8.0}, "B": {"path": f"gpu:{G1}", "alone": 2.0}}}
    d = fairness(r, doc, mark="both")
    assert d["window"]["from_ms"] == T0 + 5_000 and d["wmmr"] == pytest.approx(0.5)
    r2 = tmp_path / "b"
    r2.mkdir()
    unknown = run_dir(r2, rows, {"both": (0, 30)}, skew=None)
    assert any("wall_minus_series_ms" in n for n in fairness(unknown, doc, mark="both")["notes"])


def test_repeated_mark_names_are_numbered_like_the_observation_tool(tmp_path):
    rows = [(s, {"g0_in": 4.0 if s < 20 else 2.0, "g1_in": 2.0}) for s in range(0, 41)]
    r = run_dir(tmp_path, rows, {})
    (tmp_path / "run" / "marks.csv").write_text("t_ms,kind,name,value,unit\n" + "".join(
        f"{T0 + int(1000 * t)},{k},blk\n" for t, k in ((0, "start"), (5, "start"), (19, "end"), (19.5, "end"),
                                                        (20, "start"), (40, "end"))))
    doc = {"apps": {"A": {"path": f"gpu:{G0}", "alone": 4.0}, "B": {"path": f"gpu:{G1}", "alone": 2.0}}}
    assert fairness(r, doc, mark="blk")["wmmr"] == pytest.approx(1.0)          # 0~19초(두 번째 start 는 버림)
    assert fairness(r, doc, mark="blk (2)")["wmmr"] == pytest.approx(0.5)      # 20~40초(짝 없는 end 는 버림)


def test_faster_than_alone_and_progress_reset_are_noted_or_skipped(tmp_path):
    prog = [(s, "M/run", 10.0 * s if s < 15 else 10.0 * (s - 15), "GB") for s in range(0, 31)]
    rows = [(s, {"g0_in": 6.0}) for s in range(0, 31)]
    r = run_dir(tmp_path, rows, {"both": (0, 30)}, prog)
    d = fairness(r, {"apps": {"A": {"path": f"gpu:{G0}", "alone": 5.0}, "M": {"path": "progress:M/run", "alone": 10.0}}},
                 mark="both")
    assert d["apps"]["M"]["together"] == pytest.approx(10.0)              # 리셋 한 칸은 뺀다
    assert any(n.startswith("A: 함께 대역이 혼자의 1.20배") for n in d["notes"])


@pytest.mark.parametrize("doc, msg", [
    ({"apps": {"A": {"path": f"gpu:{G0}", "alone": 1.0}}}, "둘 이상"),
    ({"apps": {"A": {"path": "pcie:x", "alone": 1.0}, "B": {"path": f"gpu:{G1}", "alone": 1.0}}}, "path"),
    ({"apps": {"A": {"path": f"gpu:{G0}", "priority": 1, "alone": 1.0}, "B": {"path": f"gpu:{G1}", "alone": 1.0}}},
     "priority"),
    ({"apps": {"A": {"path": f"gpu:{G0}"}, "B": {"path": f"gpu:{G1}", "alone": 1.0}}}, "alone"),
    ({"apps": {"A": {"path": f"gpu:{G0}", "alone": 0}, "B": {"path": f"gpu:{G1}", "alone": 1.0}}}, "alone"),
    ({"apps": {"A": {"path": "port:eth0", "alone": 1.0}, "B": {"path": "port:netdev:eth0", "alone": 1.0}}}, "경로가 같다"),
    ({"schema": "x", "apps": {}}, "형식"),
])
def test_bad_app_lists(doc, msg):
    with pytest.raises(InputError, match=msg):
        read_apps(doc)


def test_missing_columns_marks_and_values(tmp_path):
    rows = [(s, {"g0_in": 4.0}) for s in range(0, 31)]
    r = run_dir(tmp_path, rows, {"both": (0, 30), "short": (0, 6)})
    ok = {"A": {"path": f"gpu:{G0}", "alone": 8.0}}
    with pytest.raises(InputError, match="대역 열이 없다"):
        fairness(r, {"apps": dict(ok, B={"path": "gpu:0000:ff:00.0", "alone": 1.0})}, mark="both")
    with pytest.raises(InputError, match="start·end"):
        fairness(r, {"apps": dict(ok, B={"path": f"gpu:{G1}", "alone": "nope"})}, mark="both")
    with pytest.raises(InputError, match="남지 않는다"):
        fairness(r, {"apps": dict(ok, B={"path": f"gpu:{G1}", "alone": 1.0})}, mark="short")
    with pytest.raises(InputError, match="값이 없다"):
        fairness(r, {"apps": dict(ok, B={"path": "progress:none", "alone": 1.0})}, mark="both")
    with pytest.raises(InputError, match="구간이 없다"):
        fairness(r, {"apps": dict(ok, B={"path": f"gpu:{G1}", "alone": 1.0})})


def test_cli_writes_json_and_a_table(tmp_path, capsys):
    r = blocks(tmp_path, alone_a=10.0, alone_m=40.0, both_a=6.0, both_m=30.0)
    apps = write(tmp_path / "apps.json", APPS)
    out = tmp_path / "f.json"
    assert main(["fairness", r, "--apps", apps, "--mark", "both", "--out", str(out)]) == 0
    assert json.loads(out.read_text())["wmmr"] == pytest.approx(0.8)
    assert "WMMR 0.800, 가장 낮은 유지율 0.600 (A)" in capsys.readouterr().out
    assert main(["fairness", r, "--apps", apps, "--mark", "none", "--out", str(out)]) == 2
    assert main(["fairness", r, "--apps", apps, "--mark", "both", "--out", apps]) == 2      # 입력을 덮어쓰지 않는다


def test_gpu_path_takes_the_device_name_from_the_run_topology(tmp_path):
    """apps.json 의 gpu 경로는 BDF 대신 토폴로지의 이름(GPU0)으로도 쓴다."""
    r = blocks(tmp_path, alone_a=10.0, alone_m=40.0, both_a=6.0, both_m=30.0)
    write(tmp_path / "run" / "topology.json", {"devices": [{"id": G0, "kind": "gpu", "label": "GPU0"},
                                                           {"id": G1, "kind": "gpu", "label": "GPU1"}]})
    apps = {"apps": {"A": {"path": "gpu:GPU0", "alone": "alone/A"}, "M": {"path": "progress:M/run", "alone": "alone/M"}}}
    d = fairness(r, apps, mark="both")
    assert d["apps"]["A"]["together"] == pytest.approx(6.0) and d["apps"]["A"]["path"] == "gpu:GPU0"
    apps["apps"]["A"]["path"] = "gpu:GPU7"
    with pytest.raises(InputError, match="대역 열이 없다"):
        fairness(r, apps, mark="both")
