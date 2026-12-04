# Copyright 2026 ACRYL Inc. and the JONATHAN GPUBASE Fabric contributors
# SPDX-License-Identifier: MPL-2.0
#
# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""rank 의 덧붙은 근거: 대조 실험 회복분(처리량·지연, 절대·비율, 분모 경계)과 상대 노드 흐름 제어."""
import pytest

from contention_fab import ND, alone, corun, during, tick
from observability.__main__ import main
from observability.contention import DEFAULTS, predict
from observability.rank import control_recovery, peer_evidence, rank

BLOCKS = [("X", 20, 60)]


def _setup(tmp_path, co_rate=60.0, ct_rate=95.0):
    v = alone(str(tmp_path / "V"), "V", {"g0_out": 15.8}, rate=100.0)
    x = alone(str(tmp_path / "X"), "X", {"g0_out": lambda k, t: 29.3 if k >= 10 else 0.0}, cpus="40-47")
    lat = lambda d, ms: [(tick(i), "mark", "V/latency", ms if 20 <= i < 60 else 10.0, "ms") for i in range(70)]
    s = {"g0_out": during(BLOCKS, 15.8, {"X": 29.6})}
    co = corun(str(tmp_path / "co"), "V", BLOCKS, s, n=70, vrate=lambda i: during(BLOCKS, 100.0, {"X": co_rate})(i, None),
               extra_marks=lat("co", 20.0))
    ct = corun(str(tmp_path / "ct"), "V", BLOCKS, s, n=70, vrate=lambda i: during(BLOCKS, 100.0, {"X": ct_rate})(i, None),
               extra_marks=lat("ct", 12.0))
    return predict([v, x]), co, ct


def test_throughput_and_latency_recovery(tmp_path):
    pred, co, ct = _setup(tmp_path)
    rec = control_recovery(pred, co, ct, "GPU0 링크", "V", DEFAULTS)
    it = [x for x in rec["per_combination"] if x["active"] == [["X", "run"]]][0]
    assert it["rate_corun"] == pytest.approx(60.0, rel=0.02) and it["rate_control"] == pytest.approx(95.0, rel=0.02)
    assert it["throughput_recovery"] == pytest.approx(35.0, rel=0.05)
    assert it["recovery_share"] == pytest.approx(35.0 / 40.0, rel=0.05)
    assert it["latency_recovery_ms"] == pytest.approx(8.0) and it["unit"] == "steps"


def test_small_slowdown_gives_absolute_only_and_odd_share_is_noted(tmp_path):
    pred, co, ct = _setup(tmp_path, co_rate=99.5, ct_rate=100.0)
    it = [x for x in control_recovery(pred, co, ct, "r", "V", DEFAULTS)["per_combination"] if x["active"]][0]
    assert it["recovery_share"] is None and it["throughput_recovery"] == pytest.approx(0.5, abs=0.1)
    assert any("절대 회복만" in n for n in it["notes"])
    pred, co, ct = _setup(tmp_path / "b", co_rate=60.0, ct_rate=120.0)
    it = [x for x in control_recovery(pred, co, ct, "r", "V", DEFAULTS)["per_combination"] if x["active"]][0]
    assert it["recovery_share"] > 1 and any("0~1 밖" in n for n in it["notes"])


def test_control_without_the_same_combination(tmp_path):
    pred, co, _ = _setup(tmp_path)
    other = corun(str(tmp_path / "ct2"), "V", [], {"g0_out": 15.8}, n=70, vrate=lambda i: 100.0)
    it = [x for x in control_recovery(pred, co, other, "r", "V", DEFAULTS)["per_combination"] if x["active"]][0]
    assert it["rate_control"] is None and "같은 조합의 창이 없다" in it["notes"][0]


def test_peer_pause_attached_as_unaligned_hint(tmp_path):
    pred, co, _ = _setup(tmp_path)
    peer = corun(str(tmp_path / "peer"), "P", [], {"tx_pause": during(BLOCKS, 0.0, {"X": 4.0})}, n=70, node="n2")
    doc = peer_evidence(rank(pred, co, "V"), peer)
    w = [x for x in doc["windows"] if x["active"]][0]
    assert w["peer"]["peer_paused_us_pct"] == pytest.approx(4.0) and w["peer"]["aligned"] is False
    assert "미정렬" in w["peer"]["note"] and doc["peer"]["port"] == ND
    with pytest.raises(ValueError, match="흐름 제어 열이 없다"):
        peer_evidence(rank(pred, co, "V"), peer, port="nope")


def test_cli_control_needs_both_flags(tmp_path, capsys):
    pred, co, ct = _setup(tmp_path)
    import json
    pj = tmp_path / "p.json"
    pj.write_text(json.dumps(pred))
    assert main(["rank", str(pj), co, "--victim", "V", "--control", ct, "--out", "-"]) == 2
    capsys.readouterr()
    assert main(["rank", str(pj), co, "--victim", "V", "--control", ct, "--control-changed", "GPU0 링크",
                 "--out", str(tmp_path / "r.json")]) == 0
    assert "처리량 회복" in capsys.readouterr().out
