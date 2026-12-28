# Copyright 2026 ACRYL Inc. and the JONATHAN GPUBASE Fabric contributors
# SPDX-License-Identifier: MPL-2.0
#
# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""rank 의 어려운 경우(설계 검토에서 나온 최소 사례 중 test_rank 밖의 것). 기대 결과에 묶음 없음·참고 줄·한계도 적는다.
합성 데이터다(실제 장비 값이 아니다)."""
import os

import pytest

from contention_fab import G0, ND, alone, corun, during, tick
from observability.contention import predict
from observability.rank import rank

GOUT, LINE, NVR = f"n1/gpu_link:{G0}/out", f"n1/nic_line:{ND}/tx", "n1/nvme:0000:98:00.0/read"


def _rows(w):
    return {r["resource"]: r for r in w["rows"]}


def test_unknown_mode_progress_scaling_removes_a_false_residual(tmp_path):
    # 피해 혼자 프로파일이 느린 상태(진행 10)였고 같이 돈 동안은 더 빠르다(13). 다른 작업은 없다.
    v = alone(str(tmp_path / "V"), "V", {"nvme_r": 1.0}, rate=10.0)
    co = corun(str(tmp_path / "co"), "V", [], {"nvme_r": 1.3}, n=60, vrate=lambda i: 13.0)
    w = rank(predict([v]), co, "V", frm=tick(5), to=tick(55))["windows"][0]
    row = _rows(w)[NVR]
    assert row["residual"] == pytest.approx(0.3 / 3.94, rel=0.05) and row["residual"] >= 0.05   # 보정 전엔 공유처럼
    assert abs(row["residual_scaled"]) < 0.01 and not row["shared"]                           # 보정 뒤 사라짐
    assert "진행 보정 전후의 공유 판단이 다르다" in row["notes"] and w["first"]["resources"] == []


def test_unknown_mode_misses_a_competitor_hidden_by_the_victims_drop(tmp_path):
    # 한계(문서화): 동시 작업이 0.8 을 쓰는 동안 피해가 진행 비례보다 0.8 덜 쓰면 잔차는 0 이다.
    # 진행 속도는 같게(보정비 1) 두고 피해의 단위 진행당 사용만 줄였다.
    v = alone(str(tmp_path / "V"), "V", {"nvme_r": 1.2}, rate=10.0)
    blocks = [("Y", 10, 50)]
    co = corun(str(tmp_path / "co"), "V", blocks, {"nvme_r": 1.2}, n=60, vrate=lambda i: 10.0)
    w = rank(predict([v]), co, "V", frm=tick(10), to=tick(50))["windows"][0]
    assert not _rows(w)[NVR]["shared"] and w["first"]["resources"] == []


def test_mixed_known_and_unknown_jobs(tmp_path):
    # 아는 작업 X 는 GPU 링크를, 모르는 작업은 NIC 회선을 쓴다(같은 시간)
    v = alone(str(tmp_path / "V"), "V", {"g0_out": 15.8, "tx_phy": 13.4}, rate=100.0)
    x = alone(str(tmp_path / "X"), "X", {"g0_out": lambda k, t: 29.3 if k >= 10 else 0.0}, cpus="40-47")
    blocks = [("X", 10, 60)]
    co = corun(str(tmp_path / "co"), "V", blocks, {"g0_out": during(blocks, 15.8, {"X": 29.6}),
                                                   "tx_phy": during(blocks, 13.4, {"X": 20.0})},
               n=70, vrate=lambda i: during(blocks, 100.0, {"X": 60.0})(i, None))
    w = [w for w in rank(predict([v, x]), co, "V")["windows"] if w["active"]][0]
    rows = _rows(w)
    assert rows[GOUT]["share_reason"].startswith("동시 작업이 씀")
    assert rows[LINE]["share_reason"] == "미설명 잔차" and rows[LINE]["compression"] is None   # 모르는 몫은 더하지 않는다
    assert set(w["first"]["resources"]) >= {GOUT}


def test_psi_from_another_cpu_set_is_only_a_hint_in_known_mode(tmp_path):
    v = alone(str(tmp_path / "V"), "V", {"g0_out": 2.0, "psi": 0.5}, rate=10.0, cpus="32-39")
    c = alone(str(tmp_path / "C"), "C", {"psi": 0.5}, cpus="48-55", cores=8.0)
    blocks = [("C", 10, 60)]
    co = corun(str(tmp_path / "co"), "V", blocks, {"g0_out": 2.0, "psi": during(blocks, 0.5, {"C": 20.0})},
               n=70, vrate=lambda i: 10.0)
    w = [w for w in rank(predict([v, c]), co, "V")["windows"] if w["active"]][0]
    cpu = {r["kind"]: r for r in w["rows"]}["cpu"]
    assert cpu["tier"] == "공유 근거 없음" and w["first"]["resources"] == []
    assert [h["kind"] for h in w["hints"]] == ["압박 단서(공유 근거 미확인)"]


def test_nvme_state_shift_without_a_sharer_is_not_contention(tmp_path):
    # 장치 상태가 바뀌어 지연이 두 배(0.3 → 0.6 ms)가 됐지만 아무도 NVMe 를 같이 쓰지 않는다
    v = alone(str(tmp_path / "V"), "V", {"nvme_r": 1.2}, rate=10.0)
    g = alone(str(tmp_path / "G"), "G", {"g1_out": lambda k, t: 20.0 if k >= 10 else 0.0}, cpus="40-47")
    blocks = [("G", 10, 60)]
    co = corun(str(tmp_path / "co"), "V", blocks, {"nvme_r": 1.2, "nvme_qd": 0.6}, n=70, vrate=lambda i: 10.0)
    for pred in (predict([v, g]), predict([v])):
        ws = [w for w in rank(pred, co, "V")["windows"]]
        assert all(w["first"]["resources"] == [] for w in ws)
        assert all(not _rows(w)[NVR]["shared"] for w in ws)


def test_old_marks_header_and_unit_mismatch(tmp_path):
    v = alone(str(tmp_path / "V"), "V", {"g0_out": 15.8}, rate=100.0)
    blocks = [("Z", 10, 60)]
    co = corun(str(tmp_path / "co"), "V", blocks, {"g0_out": during(blocks, 15.8, {"Z": 29.6})}, n=70,
               vrate=lambda i: 60.0)
    p = os.path.join(co, "marks.csv")
    lines = open(p).read().splitlines()
    body = [ln.replace(",steps", ",samples") for ln in lines[1:]]                 # 같이 돈 쪽 단위가 다르다
    open(p, "w").write("t_ms,kind,name\n" + "\n".join(b if b.count(",") == 4 else b for b in body) + "\n")
    w = rank(predict([v]), co, "V", frm=tick(10), to=tick(60))["windows"][0]
    row = _rows(w)[GOUT]
    assert row["scale"] is None and row["residual_scaled"] is None
    assert row["share_reason"] == "미설명 잔차(진행 보정 안 함)" and w["reference_slowdown"] is None


def _busy(cpus, v):
    return {f"cpu{c}": v for c in cpus}


def test_busy_cpu_set_of_the_victim_is_evidence_even_when_psi_stays_low(tmp_path):
    # X-04 의 놓친 꼴: 동시 작업이 피해의 CPU 집합(32-39)을 바쁘게 하는데 노드 PSI 는 1% 아래
    v = alone(str(tmp_path / "V"), "V", {"g0_out": 0.2, "psi": 0.06, **_busy(range(32, 40), 0.15)}, rate=10.0)
    blocks = [("X", 10, 60)]
    busy = {f"cpu{c}": during(blocks, 0.15, {"X": 0.9}) for c in range(32, 40)}
    co = corun(str(tmp_path / "co"), "V", blocks, {"g0_out": 0.2, "psi": during(blocks, 0.06, {"X": 0.9}), **busy},
               n=70, vrate=lambda i: during(blocks, 10.0, {"X": 6.0})(i, None))
    w = rank(predict([v]), co, "V", frm=tick(10), to=tick(60))["windows"][0]     # 동시 작업을 모른다(U)
    cpu = {r["kind"]: r for r in w["rows"]}["cpu"]
    assert cpu["share_reason"].startswith("CPU 집합 잔차") and cpu["met_s"].get("signal")
    assert w["first"]["resources"] == [cpu["resource"]]
    sig = {s["name"]: s for s in cpu["signals"]}["CPU 집합 사용률 %"]
    assert sig["base"] == pytest.approx(15.0) and sig["mean"] == pytest.approx(90.0)


def test_job_table_counts_cpu_share_only_for_jobs_on_the_victims_cpu_set(tmp_path):
    v = alone(str(tmp_path / "V"), "V", {"g0_out": 0.2, **_busy(range(32, 40), 0.15)}, rate=10.0, cores=1.5)
    x = alone(str(tmp_path / "X"), "X", {"dram1_r": 5.0}, cpus="32-39", cores=6.0)
    y = alone(str(tmp_path / "Y"), "Y", {"dram1_r": 5.0}, cpus="48-55", cores=4.0)
    blocks = [("X", 10, 60), ("Y", 10, 60)]
    busy = {f"cpu{c}": during(blocks, 0.15, {"X": 0.9}) for c in range(32, 40)}
    co = corun(str(tmp_path / "co"), "V", blocks, {"g0_out": 0.2, "dram1_r": during(blocks, 0.0, {"X": 10.0}), **busy},
               n=70, vrate=lambda i: during(blocks, 10.0, {"X": 6.0})(i, None))
    w = next(w for w in rank(predict([v, x, y]), co, "V")["windows"] if w["active"])
    cpu = {r["kind"]: r for r in w["rows"]}["cpu"]["resource"]
    assert w["first"]["resources"] == [cpu]
    share = {j["job"]: j["first_share"][cpu] for j in w["jobs"]}
    assert share["V"]["share"] == pytest.approx(0.2) and share["X"]["share"] == pytest.approx(0.8)
    assert share["Y"] == {"alone": 0.0, "share": 0.0}                     # 다른 CPU 집합에서 일함


def test_victim_gpu_activity_drop_without_gpu_sharing_is_a_symptom(tmp_path):
    v = alone(str(tmp_path / "V"), "V", {"procs0": 1.0, "sm0": 0.43, "g0_out": 0.2}, rate=10.0)
    blocks = [("X", 10, 60)]
    co = corun(str(tmp_path / "co"), "V", blocks, {"procs0": 1.0, "sm0": during(blocks, 0.43, {"X": 0.24}),
                                                   "g0_out": 0.2}, n=70,
               vrate=lambda i: during(blocks, 10.0, {"X": 6.0})(i, None))
    w = rank(predict([v]), co, "V", frm=tick(10), to=tick(60))["windows"][0]
    sym = [h for h in w["hints"] if h.get("symptom")]
    assert sym and "0.43 → 같이 0.24" in sym[0]["kind"]
    from observability.rank import table
    assert "증상: 피해 GPU 활동 감소" in table({"victim": "V", "notes": [], "windows": [w], "merged": []})
