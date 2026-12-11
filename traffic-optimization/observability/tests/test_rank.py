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
from observability.rank import rank, table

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


def _corun(tmp_path, blocks=BLOCKS, extra=None, marks=()):
    s = {"g0_out": during(blocks, 15.8, {"INT": 29.6, "EXT": 5.4}),
         "g0_in": during(blocks, 3.2, {"INT": 1.9, "EXT": 1.1}),
         "tx_phy": during(blocks, 13.4, {"INT": 8.0, "EXT": 18.0}),
         "g1_out": during(blocks, 0.0, {"CTRL": 29.3}),
         "dram0_r": during(blocks, 1.0, {"INT": 27.0, "EXT": 22.0, "CTRL": 27.0})}
    s.update(extra or {})
    rate = during(blocks, 100.0, {"INT": 60.0, "EXT": 33.0})
    return corun(str(tmp_path / "co"), "V", blocks, s, n=200, vrate=lambda i: rate(i, None), extra_marks=marks)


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
    assert "상한 아래에서 수요 미달" in erow[LINE]["why"] and erow[NPCIE]["why"][0].startswith("같은 경로")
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


def test_merged_slowdown_skips_windows_without_progress(tmp_path):
    """같은 조합의 첫 창이 진행 점 없는 조각(작업이 막 뜨고 끊긴 수백 ms)이어도 합친 저하를 낸다."""
    blip = [(tick(5) + 100, "start", "INT/run"), (tick(5) + 300, "end", "INT/run")]
    co = _corun(tmp_path, blocks=[("INT", 20, 55), ("EXT", 65, 100)], marks=blip)
    doc = rank(predict(list(_alones(tmp_path))), co, "V")
    m = [x for x in doc["merged"] if [j for j, _ in x["active"]] == ["INT"]][0]
    assert m["windows"] == 2
    assert m["reference_slowdown"] == pytest.approx(-0.4, abs=0.02)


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


def _int_progress(rate):
    """INT 가 같이 돈 구간마다 초당 rate 만큼 진행량을 남긴다(누적)."""
    out, cum = [], 0.0
    for a, b in [(20, 55), (155, 190)]:
        for k in range(a, b):
            out.append((tick(k), "progress", "INT/run", round(cum, 6), "steps"))
            cum += rate
    return out


def test_job_table_shows_alone_use_corun_change_and_share_of_the_first_resources(tmp_path, capsys):
    v, _, e, c = _alones(tmp_path)
    i = alone(str(tmp_path / "INT2"), "INT", {"g0_out": lambda k, t: 29.3 if k >= 10 else 0.0,
                                               "dram0_r": lambda k, t: 27.0 if k >= 10 else 1.0},
              cpus="40-47", rate=50.0, rss=10.0)
    doc = rank(predict([v, i, e, c]), _corun(tmp_path, marks=_int_progress(25.0)), "V")
    w = _by_active(doc, "INT")[0]
    jv, ji = w["jobs"]
    assert (jv["job"], jv["victim"], ji["job"], ji["victim"]) == ("V", True, "INT", False)
    assert jv["corun"]["change"] == pytest.approx(w["reference_slowdown"])
    assert ji["corun"]["change"] == pytest.approx(-0.5, abs=0.02)
    assert ji["alone"]["rss_gib_max"] == 10.0 and ji["alone"]["cores_p50"] == pytest.approx(1.5)
    top = ji["alone"]["uses"][0]
    assert top["resource"] == GOUT and top["ratio_p50"] == pytest.approx(29.3 / 31.5, rel=1e-3)
    assert jv["first_share"][GOUT]["share"] == pytest.approx(15.8 / (15.8 + 29.3), rel=1e-3)
    assert ji["first_share"][GOUT]["share"] == pytest.approx(29.3 / (15.8 + 29.3), rel=1e-3)
    m = [x for x in doc["merged"] if [j for j, _ in x["active"]] == ["INT"]][0]
    assert m["jobs"][1]["corun"]["change"] == pytest.approx(-0.5, abs=0.02)
    ext = _by_active(doc, "EXT")[0]["jobs"][1]
    assert ext["job"] == "EXT" and ext["corun"]["change"] is None      # EXT 는 진행량을 안 남김
    text = table(doc)
    assert "작업별(사용은 혼자 프로파일, 변화는 이 창):" in text
    assert "INT: 같이 -50.0%, 코어 1.5(평균 1.5), 상주 10.0 GiB" in text and "EXT: 같이 진행 모름" in text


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


def _nvme_case(tmp_path, solo_qd):
    v = alone(str(tmp_path / "V"), "V", {"nvme_r": 1.2, "nvme_qd": solo_qd, "nvme_iops": 1000.0}, rate=10.0)
    n = alone(str(tmp_path / "N"), "N", {"nvme_r": lambda k, t: 1.5 if k >= 10 else 0.0}, cpus="40-47")
    blocks = [("N", 10, 60)]
    co = corun(str(tmp_path / "co"), "V", blocks, {"nvme_r": during(blocks, 1.2, {"N": 2.4}),
                                                   "nvme_qd": during(blocks, 0.6, {"N": 2.4}), "nvme_iops": 1000.0},
               n=70, vrate=lambda i: during(blocks, 10.0, {"N": 7.0})(i, None))
    w = _by_active(rank(predict([v, n]), co, "V"), "N")[0]
    return w, {r["kind"] + r["direction"]: r for r in w["rows"]}["nvmeread"]


def test_nvme_latency_over_solo_baseline_is_a_signal(tmp_path):
    w, row = _nvme_case(tmp_path, 0.6)                                   # 지연 0.6 → 2.4 ms, 4배
    assert row["exposure"] == 1.0 and row["met_s"].get("signal")
    assert w["first"]["resources"] == [row["resource"]]


def test_zero_solo_baseline_does_not_make_every_latency_a_signal(tmp_path):
    # 피해가 혼자 때 지연 0(큐가 빔)이면 "기준의 1.5배"를 쓸 수 없다 → 신호는 미상, 노출도로 세지 않는다
    w, row = _nvme_case(tmp_path, 0.0)
    assert not row["met_s"].get("signal") and row["tier"] == "관측 부족"
    assert row["resource"] not in w["first"]["resources"]


def test_neighbour_the_victim_does_not_use_is_not_added(tmp_path):
    from observability.resources import Resource
    from observability.rank import Meas, decide
    cfg = dict(predict.__globals__["DEFAULTS"])

    def res(rid, kind, nb=(), cols=("x",), additive=True):
        return Resource(rid, kind, rid, "node", "read", tuple({"col": c} for c in cols), "", 10.0, "t", "p", None, (),
                        nb, additive, False, False, (), (), ())
    a, b = res("A", "nvme", nb=("B",)), res("B", "nvme", nb=("A",))
    n = 20
    meas = {"A": Meas([6.0] * n, [], [True] * n, {"util": n}, [0.3] * n, None, None),
            "B": Meas([0.0] * n, [], [False] * n, {}, [0.0] * n, None, None)}
    v_items = {"A": {"p50": 3.0, "p95": 3.0, "active": 1.0, "spec_GBps": 10.0, "background": 0.0},
               "B": {"p50": 0.0, "p95": 0.0, "active": 0.0, "spec_GBps": 10.0, "background": 0.0}}
    k_items = {"A": [{"p50": 5.0, "p95": 5.0}], "B": [{"p50": 0.0, "p95": 0.0}]}
    rows, first, _ = decide([a, b], meas, v_items, k_items, None, [], cfg, "K")
    by = {r["resource"]: r for r in rows}
    assert by["A"]["compression"] == pytest.approx(0.75) and "상한 아래에서 수요 미달" in by["A"]["why"]
    assert first["resources"] == ["A"] and by["B"]["tier"] == "피해가 거의 안 씀"


def test_from_to_window_takes_the_overlapping_victim_phase(tmp_path):
    # 피해 작업의 단계가 둘(warmup·run)이면 --from/--to 와 가장 많이 겹친 단계를 쓴다
    from runfab import make_run
    from contention_fab import TOPO, fields
    marks = [(tick(0), "start", "V/warmup"), (tick(9), "end", "V/warmup"), (tick(10), "start", "V/run"),
             (tick(59), "end", "V/run")] + [(tick(i), "progress", "V/run", 10.0 * (i - 10), "steps") for i in range(10, 60)]
    task = {"start_ms": tick(0), "end_ms": tick(59), "placement": {"samples": 10, "affinity_sets": [
        {"cpus": "32-39", "cpu_s": 100.0, "cores": 1.5}]}}
    v = make_run(str(tmp_path / "V"), fields({"g0_out": lambda k, t: 1.0 if k < 10 else 15.8}, task=True), n=60,
                 marks=marks, topo=TOPO, task=task, mode="profile")
    blocks = [("X", 20, 60)]
    co = corun(str(tmp_path / "co"), "V", blocks, {"g0_out": during(blocks, 15.8, {"X": 29.6})}, n=70,
               vrate=lambda i: during(blocks, 10.0, {"X": 6.0})(i, None))
    w = rank(predict([v]), co, "V", frm=tick(20), to=tick(60))["windows"][0]
    assert w["victim_phase"] == "run" and w["first"]["resources"] == [GOUT]


def test_nvme_write_by_a_known_job_is_sharing_evidence_for_the_victims_reads(tmp_path):
    v = alone(str(tmp_path / "V"), "V", {"nvme_r": 1.2, "nvme_qd": 0.6}, rate=10.0)
    wr = alone(str(tmp_path / "W"), "W", {"nvme_w": lambda k, t: 1.0 if k >= 10 else 0.0}, cpus="40-47")
    blocks = [("W", 10, 60)]
    co = corun(str(tmp_path / "co"), "V", blocks, {"nvme_r": during(blocks, 1.2, {"W": 0.9}),
                                                   "nvme_w": during(blocks, 0.0, {"W": 1.0}),
                                                   "nvme_qd": during(blocks, 0.6, {"W": 2.0})},
               n=70, vrate=lambda i: during(blocks, 10.0, {"W": 7.5})(i, None))
    w = _by_active(rank(predict([v, wr]), co, "V"), "W")[0]
    row = {r["kind"] + r["direction"]: r for r in w["rows"]}["nvmeread"]
    assert "반대 방향(write)" in row["share_reason"] and row["eligible"]
    assert w["first"]["resources"] == [row["resource"]] and row["met_s"].get("signal")


def test_pause_time_of_any_priority_is_a_port_level_cue(tmp_path):
    v = alone(str(tmp_path / "V"), "V", {"tx_phy": 13.4}, rate=10.0)
    e = alone(str(tmp_path / "E"), "E", {"tx_phy": lambda k, t: 8.0 if k >= 10 else 0.0}, cpus="40-47")
    blocks = [("E", 10, 60)]
    co = corun(str(tmp_path / "co"), "V", blocks, {"tx_phy": during(blocks, 13.4, {"E": 16.0}),
                                                   "rx_pause5": during(blocks, 0.0, {"E": 6.0})},
               n=70, vrate=lambda i: during(blocks, 10.0, {"E": 7.0})(i, None))
    w = _by_active(rank(predict([v, e]), co, "V"), "E")[0]
    line = {r["resource"]: r for r in w["rows"]}[LINE]
    sig = line["signals"][0]
    assert "포트 단서" in sig["name"] and sig["max"] == pytest.approx(6.0)
    assert line["met_s"].get("signal") and LINE in w["first"]["resources"]


def test_memory_without_spec_still_shows_squeezed_demand(tmp_path):
    # 소켓 메모리 사양(spec.json)이 없으면 사용률은 못 내도 혼자 수요 합 대비 미달은 낸다
    DR = "n1/dram:socket:1"
    v = alone(str(tmp_path / "V"), "V", {"dram1_r": lambda k, t: 20.0 if k >= 10 else 1.0}, rate=10.0)
    m = alone(str(tmp_path / "M"), "M", {"dram1_r": lambda k, t: 30.0 if k >= 10 else 1.0}, cpus="40-47")
    blocks = [("M", 10, 60)]
    co = corun(str(tmp_path / "co"), "V", blocks, {"dram1_r": during(blocks, 20.0, {"M": 38.0})},
               n=70, vrate=lambda i: during(blocks, 10.0, {"M": 8.0})(i, None))
    w = _by_active(rank(predict([v, m]), co, "V"), "M")[0]
    row = {r["resource"]: r for r in w["rows"]}[DR]
    assert row["util"] is None and row["compression"] == pytest.approx(38.0 / (1.0 + 19.0 + 29.0), rel=0.01)
    assert row["eligible"] and row["met_s"] == {"squeeze": row["bins"]} and w["first"]["resources"] == [DR]
    assert "사양 미상" in " ".join(row["notes"]) and "상한 아래에서 수요 미달" not in row["why"]


def test_without_spec_noise_level_use_is_not_use(tmp_path):
    # 작업 전 구간의 잡음(±0.1 GB/s) 안의 사용(0.07 GB/s)은 쓰는 것이 아니다 → 공유·수요 미달로 올라오지 않는다
    D0, D1 = "n1/dram:socket:0", "n1/dram:socket:1"
    v = alone(str(tmp_path / "V"), "V", {"dram0_r": lambda k, t: 1.07 if k >= 10 else 1.0 + 0.1 * (k % 2),
                                         "dram1_r": lambda k, t: 16.0 if k >= 10 else 1.0}, rate=10.0)
    m = alone(str(tmp_path / "M"), "M", {"dram0_r": lambda k, t: 1.12 if k >= 10 else 1.0,
                                         "dram1_r": lambda k, t: 19.0 if k >= 10 else 1.0}, cpus="40-47")
    blocks = [("M", 10, 60)]
    co = corun(str(tmp_path / "co"), "V", blocks, {"dram0_r": during(blocks, 1.07, {"M": 1.0}),
                                                   "dram1_r": during(blocks, 16.0, {"M": 25.0})},
               n=70, vrate=lambda i: during(blocks, 10.0, {"M": 8.5})(i, None))
    w = _by_active(rank(predict([v, m]), co, "V"), "M")[0]
    rows = {r["resource"]: r for r in w["rows"]}
    assert rows[D0]["tier"] == "피해가 거의 안 씀" and w["first"]["resources"] == [D1]


def test_squeeze_needs_a_known_job_on_that_resource(tmp_path):
    # 아는 동시 작업(EXT)이 GPU0 링크를 쓰지 않으면, 피해가 느려져 덜 쓴 것은 수요 미달이 아니다
    w = _by_active(rank(predict(list(_alones(tmp_path))), _corun(tmp_path), "V"), "EXT")[0]
    row = {r["resource"]: r for r in w["rows"]}[GOUT]
    assert "squeeze" not in row["met_s"] and row["compression"] is None


def _pipeline(tmp_path, nvme_signal=True):
    # NVMe 에서 읽어 메모리에서 푸는 두 작업: NVMe 가 막혀 둘 다 느려지면 메모리 사용도 함께 준다
    v = alone(str(tmp_path / "V"), "V", {"nvme_r": 1.9, "nvme_qd": 0.7, "dram0_r": 25.0}, rate=25.0)
    x = alone(str(tmp_path / "X"), "X", {"nvme_r": lambda k, t: 1.9 if k > 10 else 0.0,
                                         "dram0_r": lambda k, t: 26.0 if k > 10 else 0.0}, cpus="40-47")
    blocks = [("X", 10, 60)]
    co = corun(str(tmp_path / "co"), "V", blocks,
               {"nvme_r": during(blocks, 1.9, {"X": 2.5}), "nvme_qd": during(blocks, 0.7, {"X": 1.4 if nvme_signal else 0.7}),
                "dram0_r": during(blocks, 25.0, {"X": 34.0})},
               n=70, vrate=lambda i: during(blocks, 25.0, {"X": 16.0})(i, None))
    sp = tmp_path / "spec.json"
    sp.write_text(json.dumps({"node": "n1", "resources": {"socket:0/dram": {"GBps": 85.3, "kind": "physical_upper_bound"}}}))
    w = _by_active(rank(predict([v, x], spec_path=str(sp)), co, "V"), "X")[0]
    by = {r["resource"]: r for r in w["rows"]}
    return w, {"nvme": by["n1/nvme:0000:98:00.0/read"], "dram": by["n1/dram:socket:0"]}


def test_downstream_squeeze_far_from_capacity_leaves_the_first_group(tmp_path):
    w, rows = _pipeline(tmp_path)
    assert rows["nvme"]["met_s"].get("signal") and set(rows["dram"]["met_s"]) == {"squeeze"}
    assert rows["dram"]["util"] < 0.5
    assert w["first"] == {"resources": [rows["nvme"]["resource"]], "shape": "단독"}
    assert any(x.startswith("앞단 영향 가능") for x in rows["dram"]["why"])


def test_squeeze_only_rows_stay_when_nothing_has_direct_evidence(tmp_path):
    w, rows = _pipeline(tmp_path, nvme_signal=False)        # NVMe 도 수요 미달뿐이면 둘 다 남는다(가를 근거가 없다)
    assert not rows["nvme"]["met_s"].get("signal")
    assert {rows["nvme"]["resource"], rows["dram"]["resource"]} <= set(w["first"]["resources"])
