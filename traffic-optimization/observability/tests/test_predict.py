# Copyright 2026 ACRYL Inc. and the JONATHAN GPUBASE Fabric contributors
# SPDX-License-Identifier: MPL-2.0
#
# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""predict: 작업·단계별 자원 사용, 배경, 진행 속도, 경합 자원 목록과 등급, 이름, 설정, 출력 형식·보호."""
import json
import os

import pytest

from contention_fab import G0, ND, alone
from observability.__main__ import main
from observability.contention import DEFAULTS, load_config, predict, uses


def _strict(text):
    def bad(x):
        raise ValueError(x)
    return json.loads(text, parse_constant=bad)


def _pair(tmp_path):
    v = alone(str(tmp_path / "V"), "V", {"g0_out": 15.8, "g0_in": 3.2, "tx_phy": 13.4,
                                         "dram0_r": lambda i, t: 1.0}, rate=100.0)
    x = alone(str(tmp_path / "INT"), "INT", {"g0_out": lambda i, t: 29.3 if i >= 10 else 0.0,
                                             "dram0_r": lambda i, t: 27.0 if i >= 10 else 1.0}, cpus="40-47")
    return v, x


def test_usage_background_and_progress(tmp_path):
    v, x = _pair(tmp_path)
    p = predict([v, x])
    ph = p["jobs"]["V"][0]
    assert ph["phase"] == "run" and ph["instance"] == 1
    assert ph["progress"]["rate_per_s"] == pytest.approx(100.0) and ph["progress"]["unit"] == "steps"
    g = ph["resources"][f"n1/gpu_link:{G0}/out"]
    assert g["p50"] == pytest.approx(15.8) and g["spec_GBps"] == 31.5 and g["active"] == 1.0
    d = p["jobs"]["INT"][0]["resources"]["n1/dram:socket:0"]
    assert d["background"] == pytest.approx(1.0) and d["p50"] == pytest.approx(26.0)   # 배경 1 을 뺀다
    assert d["spec_GBps"] is None                                                     # spec.json 없음
    assert ph["cpu"]["sets"][0]["cpus"] == "32-39" and ph["cpu"]["set_size"] == 8


def test_contention_list_grades(tmp_path):
    v, x = _pair(tmp_path)
    p = predict([v, x])
    by = {c["resource"]: c for c in p["contention"]}
    g = by[f"n1/gpu_link:{G0}/out"]
    assert g["grade"] == "candidate" and g["ratio_p50"] == pytest.approx((15.8 + 29.3) / 31.5, rel=1e-3)
    assert f"n1/nic_line:{ND}/tx" not in by                  # INT 는 회선을 안 쓴다
    assert "n1/dram:socket:0" not in by                      # V 는 배경만(메모리를 안 쓴다)
    assert p["not_additive"] == []                           # CPU 집합이 겹치지 않는다


def test_spec_file_and_cpu_overlap(tmp_path):
    v = alone(str(tmp_path / "V"), "V", {"dram0_r": lambda i, t: 20.0 if i >= 10 else 1.0})
    m = alone(str(tmp_path / "M"), "M", {"dram0_r": lambda i, t: 30.0 if i >= 10 else 1.0}, cpus="36-39")
    sp = tmp_path / "spec.json"
    sp.write_text(json.dumps({"node": "n1", "resources": {"socket:0/dram": {"GBps": 42.7, "kind": "physical_upper_bound"}}}))
    p = predict([v, m], spec_path=str(sp))
    c = {c["resource"]: c for c in p["contention"]}["n1/dram:socket:0"]
    assert c["grade"] == "candidate" and c["sum_p50"] == pytest.approx(1.0 + 19.0 + 29.0)   # 배경은 한 번
    assert p["not_additive"][0]["jobs"] == ["V", "M"] and p["not_additive"][0]["overlap_cpus"] == 4


def test_names_rename_and_duplicates(tmp_path):
    a = alone(str(tmp_path / "a"), "A", {"g0_out": 5.0})
    b = alone(str(tmp_path / "b"), "A", {"g0_out": 5.0})
    with pytest.raises(ValueError, match="두 실행"):
        predict([a, b])
    p = predict([a, b], names=["A", "B"])
    assert set(p["jobs"]) == {"A", "B"}


def test_uses_rule():
    # "쓴다" = p95 가 그 노드의 유휴 잡음 문턱(유휴 중앙값 + 2 × 잡음)을 넘는다. 사양 비율로 거르지 않는다
    cfg = DEFAULTS
    assert uses({"p95": 0.5, "use_threshold_GBps": 0.2}, cfg)               # 사양의 2% 도 안 되지만 잡음 위
    assert not uses({"p95": 3.0, "use_threshold_GBps": 4.0}, cfg)           # 잡음 큰 노드(*2 소켓1 메모리 꼴)
    assert uses({"p95": 0.01}, cfg)                                         # 문턱이 없으면 해상도 2배(0.002)
    assert uses({"p95": None}, cfg) is None and uses(None, cfg) is None


def test_idle_run_sets_the_use_threshold(tmp_path):
    from runfab import make_run
    from contention_fab import TOPO, fields
    idle = make_run(str(tmp_path / "idle"), fields({"dram1_r": lambda i, t: 2.0 + (i % 5) * 0.5}), n=60, topo=TOPO)
    v = alone(str(tmp_path / "V"), "V", {"dram1_r": lambda k, t: 4.0 if k >= 10 else 2.0}, rate=10.0)
    it = predict([v], idle_paths=[idle])["jobs"]["V"][0]["resources"]["n1/dram:socket:1"]
    assert it["noise_source"] == "idle_run" and it["noise_GBps"] == pytest.approx(1.0, abs=0.05)   # p99 4.0 − 중앙값 3.0
    assert it["use_threshold_GBps"] == pytest.approx(2.0, abs=0.1) and it["p50"] == pytest.approx(2.0)
    assert not uses(it, DEFAULTS)                                           # 배경 위 2 GB/s 는 이 노드 잡음 안
    it2 = predict([v])["jobs"]["V"][0]["resources"]["n1/dram:socket:1"]     # 유휴 실행이 없으면 작업 전 구간
    assert it2["noise_source"] == "pre_window" and uses(it2, DEFAULTS)


def test_config_rejects_unknown_and_non_numbers(tmp_path):
    p = tmp_path / "c.json"
    p.write_text('{"busy": 0.8}')
    assert load_config(str(p))["busy"] == 0.8
    p.write_text('{"nope": 1}')
    with pytest.raises(ValueError, match="모르는"):
        load_config(str(p))
    p.write_text('{"busy": "high"}')
    with pytest.raises(ValueError, match="수여야"):
        load_config(str(p))


def test_cli_json_only_on_stdout_and_strict(tmp_path, capsys):
    v, x = _pair(tmp_path)
    assert main(["predict", v, x, "--out", "-"]) == 0
    doc = _strict(capsys.readouterr().out)
    assert doc["schema"] == "gpubase-fabric.contention-prediction/v1alpha1"
    assert [r["jobs"] for r in doc["runs"]] == [["V"], ["INT"]]


def test_cli_writes_file_and_refuses_inputs(tmp_path, capsys):
    v, x = _pair(tmp_path)
    out = str(tmp_path / "pred.json")
    assert main(["predict", v, x, "--out", out]) == 0
    assert "경합 자원 목록" in capsys.readouterr().out and os.path.exists(out)
    assert main(["predict", v, x, "--out", os.path.join(v, "run.json")]) == 2
    assert "입력" in capsys.readouterr().err


def test_no_marks_uses_task_window_and_name(tmp_path):
    from runfab import make_run
    from contention_fab import TOPO, fields, tick
    d = make_run(str(tmp_path / "plain"), fields({"g0_out": 7.0}), n=30, topo=TOPO,
                 task={"start_ms": tick(5), "end_ms": tick(29)})
    p = predict([d], names=["W"])
    assert list(p["jobs"]) == ["W"] and p["jobs"]["W"][0]["phase"] == ""


def test_several_idle_runs_of_a_node_use_the_median_noise(tmp_path):
    # 세 번 잰 유휴 가운데 한 번만 시끄러우면(다른 활동) 중앙값은 조용한 두 번 쪽이다
    from runfab import make_run
    from contention_fab import TOPO, fields
    quiet = lambda i, t: 0.2 + (i % 5) * 0.05                       # 잡음 약 0.1
    loud = lambda i, t: 0.2 + (i % 5) * 2.0                         # 잡음 약 4
    idles = [make_run(str(tmp_path / f"idle{k}"), fields({"dram1_r": f}), n=60, topo=TOPO)
             for k, f in enumerate((quiet, loud, quiet))]
    v = alone(str(tmp_path / "V"), "V", {"dram1_r": lambda k, t: 1.5 if k >= 10 else 0.2}, rate=10.0)
    p = predict([v], idle_paths=idles)
    it = p["jobs"]["V"][0]["resources"]["n1/dram:socket:1"]
    assert it["noise_GBps"] == pytest.approx(0.1, abs=0.02) and uses(it, DEFAULTS)
    assert len(p["idle"]) == 3 and p["idle"][1]["noise"]["n1/dram:socket:1"]["noise"] == pytest.approx(4.0, abs=0.3)
    one_loud = predict([v], idle_paths=idles[1:2])["jobs"]["V"][0]["resources"]["n1/dram:socket:1"]
    assert not uses(one_loud, DEFAULTS)                             # 시끄러운 한 번만 쓰면 1.3 GB/s 사용이 잡음 안


def test_jobs_whose_memory_does_not_fit_one_numa_node_are_flagged(tmp_path):
    # X-04 의 OOM 꼴: 두 작업이 같은 노드(CPU 32-39, 40-47 = numa:1)에 상주 82 GiB 씩, 노드 125 GiB
    a = alone(str(tmp_path / "A"), "A", {"g0_out": 1.0}, rss=82.0)
    b = alone(str(tmp_path / "B"), "B", {"g1_out": 1.0}, cpus="40-47", rss=82.0)
    c = alone(str(tmp_path / "C"), "C", {"g1_out": 1.0}, cpus="40-47", rss=20.0)
    cap = {x["node"]: x for x in predict([a, b])["capacity"]}["numa:1"]
    assert cap["grade"] == "capacity" and cap["rss_sum_gib"] == pytest.approx(164) and cap["node_gib"] == 125.0
    ok = {x["node"]: x for x in predict([a, c])["capacity"]}["numa:1"]
    assert ok["grade"] == "ok" and ok["ratio"] == pytest.approx(102 / 125)
