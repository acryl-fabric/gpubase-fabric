# Copyright 2026 ACRYL Inc. and the JONATHAN GPUBASE Fabric contributors
# SPDX-License-Identifier: MPL-2.0
#
# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""rank: 먼저 볼 묶음(단독·공동 우선·없음), 참고 줄, 행 묶음, 미설명 잔차, 창 나누기·합치기, CLI.

기대 결과에 정답 묶음과 공동 우선·미상을 함께 적는다(합성 데이터, 실제 장비 값이 아니다)."""
import json
import os

import pytest

from contention_fab import G0, G1, ND, alone, corun, during, tick
from observability.__main__ import main
from observability.contention import predict
from observability.rank import rank

GOUT, G1OUT, LINE, NPCIE = f"n1/gpu_link:{G0}/out", f"n1/gpu_link:{G1}/out", f"n1/nic_line:{ND}/tx", f"n1/nic_pcie:{ND}"
BLOCKS = [("INT", 20, 55), ("EXT", 65, 100), ("CTRL", 110, 145), ("INT", 155, 190)]


def _alones(tmp_path):
    v = alone(str(tmp_path / "V"), "V", {"g0_out": 15.8, "g0_in": 3.2, "tx_phy": 13.4, "dram0_r": 1.0}, rate=100.0)
    i = alone(str(tmp_path / "INT"), "INT", {"g0_out": lambda k, t: 29.3 if k >= 10 else 0.0,
                                             "dram0_r": lambda k, t: 27.0 if k >= 10 else 1.0}, cpus="40-47")
    e = alone(str(tmp_path / "EXT"), "EXT", {"tx_phy": lambda k, t: 24.0 if k >= 10 else 0.0,
                                             "dram0_r": lambda k, t: 22.4 if k >= 10 else 1.0}, cpus="48-55")
    c = alone(str(tmp_path / "CTRL"), "CTRL", {"g1_out": lambda k, t: 29.3 if k >= 10 else 0.0,
                                               "dram0_r": lambda k, t: 27.0 if k >= 10 else 1.0}, cpus="56-63")
    return v, i, e, c


def _corun(tmp_path, blocks=BLOCKS, extra=None):
    s = {"g0_out": during(blocks, 15.8, {"INT": 29.6, "EXT": 5.4}),
         "g0_in": during(blocks, 3.2, {"INT": 1.9, "EXT": 1.1}),
         "tx_phy": during(blocks, 13.4, {"INT": 8.0, "EXT": 18.0}),
         "g1_out": during(blocks, 0.0, {"CTRL": 29.3}),
         "dram0_r": during(blocks, 1.0, {"INT": 27.0, "EXT": 22.0, "CTRL": 27.0})}
    s.update(extra or {})
    rate = during(blocks, 100.0, {"INT": 60.0, "EXT": 33.0})
    return corun(str(tmp_path / "co"), "V", blocks, s, n=200, vrate=lambda i: rate(i, None))


def _by_active(doc, job):
    return [w for w in doc["windows"] if [j for j, _ in w["active"]] == [job]]


def test_internal_external_control_known(tmp_path):
    pred = predict(list(_alones(tmp_path)))
    doc = rank(pred, _corun(tmp_path), "V")
    internal = _by_active(doc, "INT")[0]
    assert internal["first"] == {"resources": [GOUT], "shape": "단독"}
    row = {r["resource"]: r for r in internal["rows"]}
    assert row[GOUT]["exposure"] == 1.0 and row[GOUT]["compression"] == pytest.approx(29.6 / (15.8 + 29.3), rel=1e-3)
    assert row[LINE]["tier"] == "공유 근거 없음"                       # INT 는 회선을 안 쓴다
    assert internal["reference_slowdown"] == pytest.approx(-0.4, abs=0.02)
    external = _by_active(doc, "EXT")[0]
    assert external["first"]["shape"] == "공동 우선" and external["first"]["resources"] == [LINE, NPCIE]
    erow = {r["resource"]: r for r in external["rows"]}
    assert "상한 아래에서 눌림" in erow[LINE]["why"] and erow[NPCIE]["why"][0].startswith("같은 경로")
    assert external["by_location"]["네트워크 쪽"] == 1.0
    control = _by_active(doc, "CTRL")[0]
    assert control["first"]["resources"] == []
    crow = {r["resource"]: r for r in control["rows"]}
    assert crow[G1OUT]["tier"] == "피해가 거의 안 씀" and crow[G1OUT]["util"] > 0.9
    assert control["unexplained"]["name"] == "관측 자원으로 설명 안 됨"


def test_same_combination_windows_are_merged(tmp_path):
    doc = rank(predict(list(_alones(tmp_path))), _corun(tmp_path), "V")
    m = [x for x in doc["merged"] if [j for j, _ in x["active"]] == ["INT"]]
    assert m and m[0]["windows"] == 2 and m[0]["first"]["resources"] == [GOUT]


def test_victim_only_windows_are_unknown_mode_and_quiet(tmp_path):
    doc = rank(predict(list(_alones(tmp_path))), _corun(tmp_path), "V")
    quiet = [w for w in doc["windows"] if not w["active"]]
    assert quiet and all(w["mode"] == "U" and w["first"]["resources"] == [] for w in quiet)


def test_unknown_corunner_uses_scaled_residual(tmp_path):
    v = _alones(tmp_path)[0]
    pred = predict([v])                                                # 피해 프로파일만
    doc = rank(pred, _corun(tmp_path), "V", frm=tick(20), to=tick(55))
    w = doc["windows"][0]
    assert w["mode"] == "U" and w["first"]["resources"] == [GOUT]
    row = {r["resource"]: r for r in w["rows"]}[GOUT]
    assert row["scale"] == pytest.approx(0.6, abs=0.03)
    assert row["residual_scaled"] == pytest.approx((29.6 - 15.8 * 0.6) / 31.5, abs=0.02)
    assert "미설명 잔차" in row["share_reason"] and row["compression"] is None


def test_util_only_leader_does_not_push_out_an_intermittent_bottleneck(tmp_path):
    # 설계 검토의 반례: GPU 가 4칸만 0.90 으로 막히고 NIC 은 내내 0.75(혼자 수요를 다 받음)
    v = alone(str(tmp_path / "V"), "V", {"g0_out": 17.3, "tx_phy": 11.25}, rate=10.0)
    b = alone(str(tmp_path / "B"), "B", {"g0_out": lambda k, t: 4.7 if k >= 10 else 0.0,
                                         "tx_phy": lambda k, t: 7.5 if k >= 10 else 0.0}, cpus="40-47")
    blocks = [("B", 10, 60)]
    gpu = lambda i, t: 28.35 if 10 <= i < 60 and i % 10 < 4 else (19.5 if 10 <= i < 60 else 17.3)
    co = corun(str(tmp_path / "co"), "V", blocks, {"g0_out": gpu, "tx_phy": during(blocks, 11.25, {"B": 18.75})},
               n=70, vrate=lambda i: 10.0)
    w = _by_active(rank(predict([v, b]), co, "V"), "B")[0]
    row = {r["resource"]: r for r in w["rows"]}
    assert row[LINE]["exposure"] == 1.0 and set(row[LINE]["met_s"]) == {"util"}
    assert 0.3 <= row[GOUT]["exposure"] <= 0.5
    assert w["first"]["shape"] == "공동 우선" and set(w["first"]["resources"]) == {LINE, GOUT}


def test_cpu_pressure_without_sharing_evidence_is_only_a_hint(tmp_path):
    v = alone(str(tmp_path / "V"), "V", {"g0_out": 2.0, "psi": 0.5}, rate=10.0)
    blocks = [("C8", 20, 60)]
    co = corun(str(tmp_path / "co"), "V", blocks, {"g0_out": 2.0, "psi": during(blocks, 0.5, {"C8": 20.0})},
               n=70, vrate=lambda i: 10.0)
    w = rank(predict([v]), co, "V", frm=tick(20), to=tick(60))["windows"][0]
    assert w["first"]["resources"] == []
    assert [h["kind"] for h in w["hints"]] == ["압박 단서(공유 근거 미확인)"]
    cpu = {r["kind"]: r for r in w["rows"]}["cpu"]
    assert cpu["tier"] == "공유 근거 없음"


def test_too_few_readable_bins_is_observation_shortage(tmp_path):
    pred = predict(list(_alones(tmp_path)))
    holes = {"g0_out": lambda i, t: (29.6 if i % 5 == 0 else None) if 20 <= i < 55 else 15.8}
    w = _by_active(rank(pred, _corun(tmp_path, extra=holes), "V"), "INT")[0]
    row = {r["resource"]: r for r in w["rows"]}[GOUT]
    assert row["tier"] == "관측 부족" and not row["eligible"] and GOUT not in w["first"]["resources"]


def test_victim_missing_and_no_segments(tmp_path):
    pred = predict(list(_alones(tmp_path)))
    co = _corun(tmp_path)
    with pytest.raises(ValueError, match="없다"):
        rank(pred, co, "NOPE")
    pw = predict([_alones(tmp_path)[0]], names=["W"])
    with pytest.raises(ValueError, match="구간이 없다"):
        rank(pw, co, "W")


def test_cli_rank_json_and_table(tmp_path, capsys):
    paths = list(_alones(tmp_path))
    pj = str(tmp_path / "prediction.json")
    assert main(["predict", *paths, "--out", pj]) == 0
    co = _corun(tmp_path)
    capsys.readouterr()
    assert main(["rank", pj, co, "--victim", "V", "--out", "-"]) == 0
    doc = json.loads(capsys.readouterr().out, parse_constant=lambda x: (_ for _ in ()).throw(ValueError(x)))
    assert doc["schema"] == "gpubase-fabric.contention-rank/v1alpha1" and doc["victim"] == "V"
    out = str(tmp_path / "rank.json")
    assert main(["rank", pj, co, "--victim", "V", "--out", out]) == 0
    text = capsys.readouterr().out
    assert "먼저 볼 묶음(단독)" in text and "관측 자원으로 설명 안 됨" in text and os.path.exists(out)
    assert main(["rank", pj, co, "--victim", "V", "--out", pj]) == 2               # 입력을 덮지 않는다
    assert main(["rank", pj, co, "--victim", "V", "--from", str(tick(20))]) == 2   # --to 없음
