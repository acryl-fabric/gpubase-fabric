# Copyright 2026 ACRYL Inc. and the JONATHAN GPUBASE Fabric contributors
# SPDX-License-Identifier: MPL-2.0
#
# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""plan: 예상 사용률(배경 한 번, 사양 모름, 소켓 CPU), 사전식 정렬과 B1 동점 깨기, 제약(GPU 나눔, CPU·메모리 소켓,
메모리 용량), 상태 파일, 탐욕 탐색, 명령 줄.

시나리오는 README 의 실측 사례를 합성 값으로 옮긴 것이다(실장비 값이 아니다)."""
import json

import pytest

from fab import G0, G1, G2, ND, NV, job, prediction, topology, write
from workload_placement.__main__ import main
from workload_placement.candidates import Choice, Fixed, options, resolve
from workload_placement.config import DEFAULTS, load_config
from workload_placement.demand import demand_of
from workload_placement.inputs import InputError, node_from_topology, parse_cpulist
from workload_placement.plan import Engine, plan, table
from workload_placement.score import resource_name, violations

S0, S1 = "0-7,16-23", "8-15,24-31"
OFFLOAD = dict(dram={"socket:0": (35.0, 57.0)}, cores=12.0, cpus=S0, rss=(20.0, 12.0, 8.0))
MEMORY = dict(dram={"socket:0": (35.0, 57.0)}, cores=2.0, cpus=S0, rss=(20.0, 12.0, 8.0))
NOMEM = {"socket:0": (0.0, 0.0)}      # 메모리 대역을 안 쓰는 CPU 작업(프로파일에 행은 있다)


def cfg(**kw):
    c = dict(DEFAULTS)
    c.update(kw)
    return c


def use(r, key):
    return next(u for u in r["usage"] if u["resource"] == key)


def sock(j):
    return j["cpu_numa"][-1]


def test_memory_heavy_jobs_go_to_different_sockets_and_background_counts_once():
    # ZeRO-2 둘(실측: 소켓 메모리 혼자 p95 합 / 사양 1.36 에서 −34%, 한쪽을 다른 소켓으로 옮기면 89~95% 회복)
    p = prediction({"A": job(gpu={G0: (0.3, 4.0, 4.0)}, **MEMORY), "B": job(gpu={G1: (0.3, 4.0, 4.0)}, **MEMORY)})
    p["jobs"]["A"][0]["resources"]["n1/dram:socket:0"]["background"] = 1.0
    p["jobs"]["B"][0]["resources"]["n1/dram:socket:0"]["background"] = 3.0
    out = plan(topology(), p, cfg=cfg())
    b1 = out["baselines"]["B1"]
    m = use(b1, "dram:socket:0")
    assert b1["busiest"]["resource"] == "dram:socket:0" and b1["busiest"]["name"] == "소켓0 메모리"
    assert m["background"] == 2.0 and m["total"] == pytest.approx(57 * 2 + 2.0)      # 배경은 중앙값 한 번
    assert m["ratio"] == pytest.approx((114 + 2) / 85, abs=1e-3) and m["jobs"] == {"A": 57.0, "B": 57.0}
    ch = out["chosen"]["jobs"]
    assert ch["A"]["mem_numa"] != ch["B"]["mem_numa"]
    assert out["chosen"]["busiest"]["ratio"] == pytest.approx(59 / 85, abs=1e-3)       # 배경이 있는 소켓0 쪽
    assert out["search"]["exhaustive"] and "탐색 불완전" not in " ".join(out["notes"])


def test_cpu_heavy_partner_is_moved_off_the_inference_socket():
    # CPU 오프로드 학습 + GPU 상주 추론(실측: 같은 소켓 CPU 에서 추론 −41%, 다른 소켓이면 96~100% 회복)
    p = prediction({"Z": job(gpu={G0: (0.3, 4.4, 4.6)}, dram={"socket:0": (10.0, 12.0)}, cores=7.0, cpus=S0),
                    "I": job(gpu={G1: (0.4, 0.1, 0.0)}, cores=1.0, cpus=S0)})
    out = plan(topology(), p, cfg=cfg())
    c = use(out["baselines"]["B1"], "cpu:socket:0")
    assert c["ratio"] == 1.0 and c["total"] == 8.0 and c["spec"] == 8 and c["unit"] == "바쁜 코어"   # 물리 코어 8개
    assert out["baselines"]["B1"]["busiest"]["name"] == "소켓0 CPU"
    ch = out["chosen"]["jobs"]
    assert sock(ch["Z"]) != sock(ch["I"]) and out["chosen"]["busiest"]["ratio"] == pytest.approx(7 / 8)


def test_busiest_resource_decides_then_the_next_then_fewer_changes_from_b1():
    # A 의 소켓 메모리 0.8 은 어디에 두어도 같다 → 다음으로 붐비는 소켓 CPU 가 가른다: B(4코어)를 혼자 두면 0.5,
    # A·B 를 같이 두면 0.625. 같은 점수의 소켓 맞바꿈은 B1(모두 노드0)에서 덜 바꾼 쪽
    p = prediction({"A": job(dram={"socket:0": (60.0, 68.0)}, cores=1.0, cpus=S0),
                    "B": job(dram=NOMEM, cores=4.0, cpus=S0), "C": job(dram=NOMEM, cores=2.4, cpus=S0)})
    out = plan(topology(), p, cfg=cfg())
    ch = out["chosen"]["jobs"]
    assert (sock(ch["A"]), sock(ch["B"]), sock(ch["C"])) == ("0", "1", "0")
    assert out["chosen"]["vector"] == [0.8, 0.5, 0.425] and out["chosen"]["moved_from_B1"] == 2
    r = out["runner_up"]["jobs"]
    assert (sock(r["A"]), sock(r["B"]), sock(r["C"])) == ("1", "0", "1") and out["runner_up"]["vector"] == [0.8, 0.5, 0.425]
    assert out["diff"] == {"jobs_differ": ["A", "B", "C"], "decided_by": "B1 에서 바꾼 항목 수", "chosen": 2, "runner_up": 4}
    third = out["alternatives"][0]
    assert third["vector"][:2] == [0.8, 0.625]
    eng = Engine(topology(), p, cfg())
    for n in "ABC":
        eng.demand(n)
    together = eng.score([], ["A", "B", "C"], [Choice((), "numa:0", "whole", "numa:0", "preferred")] * 3)
    assert together["vector"] == (0.925, 0.8)                                     # 7.4 코어 / 8
    assert "갈린 곳: B1 에서 바꾼 항목 수 — 선택 2, 차선 4" in table(out)


def test_runner_up_names_the_resource_where_it_parts():
    # 소켓0 메모리에 배경 5 GB/s: 큰 작업 A 를 소켓1 로 보내면 가장 붐비는 자원이 57/85, 반대면 62/85
    p = prediction({"A": job(gpu={G0: (0.3, 4.0, 4.0)}, **MEMORY),
                    "B": job(dram={"socket:0": (25.0, 30.0)}, cores=1.0, cpus=S0)})
    p["jobs"]["A"][0]["resources"]["n1/dram:socket:0"]["background"] = 5.0
    out = plan(topology(gpus=((G0, 0, "numa:0"),)), p, cfg=cfg())
    ch, ru = out["chosen"]["jobs"], out["runner_up"]["jobs"]
    assert (sock(ch["A"]), sock(ch["B"]), sock(ru["A"]), sock(ru["B"])) == ("1", "0", "0", "1")
    d = out["diff"]
    assert d["decided_by"] == "사용률" and d["position"] == 1
    assert d["chosen"] == {"resource": "dram:socket:1", "name": "소켓1 메모리", "ratio": round(57 / 85, 3)}
    assert d["runner_up"] == {"resource": "dram:socket:0", "name": "소켓0 메모리", "ratio": round(62 / 85, 3)}
    assert "갈린 곳: 1번째로 붐비는 자원 — 선택 소켓1 메모리 0.67, 차선 소켓0 메모리 0.73" in table(out)


def test_unknown_spec_is_left_out_of_the_score_and_listed():
    p = prediction({"A": job(gpu={G0: (0.3, 0, 0)}, dram={"socket:0": (25.0, 32.0)}),
                    "B": job(gpu={G1: (0.3, 0, 0)}, dram={"socket:0": (25.0, 32.0)})})
    out = plan(topology(), p, cfg=cfg())
    assert use(out["baselines"]["B1"], "dram:socket:0")["ratio"] == pytest.approx(64 / 85, abs=1e-3)
    p["resources"]["n1/dram:socket:0"]["spec_GBps"] = None
    for j in "AB":
        p["jobs"][j][0]["resources"]["n1/dram:socket:0"]["spec_GBps"] = None
    out = plan(topology(), p, cfg=cfg())
    b1 = out["baselines"]["B1"]
    assert not any(u["resource"] == "dram:socket:0" for u in b1["usage"])
    assert b1["unknown_spec"] == [{"resource": "dram:socket:0", "name": "소켓0 메모리", "total": 64.0, "jobs": ["A", "B"]}]
    assert "소켓0 메모리 사양 모름(점수에서 뺌)" in table(out)


def test_gpu_sharing_is_never_allowed_and_no_feasible_placement_is_reported(tmp_path):
    t = topology(gpus=((G0, 0, "numa:0"),))
    p = prediction({"A": job(gpu={G0: (0.5, 1, 1)}), "B": job(gpu={G0: (0.5, 1, 1)})})
    out = plan(t, p, cfg=cfg())
    assert out["result"] == "배치 불가" and out["chosen"] is None and out["target"] is None
    assert out["search"]["infeasible"] == {"GPU 나눔": out["search"]["candidates"]}
    assert "배치 불가" in table(out)
    tp, pp = write(tmp_path / "t.json", t), write(tmp_path / "p.json", p)
    assert main(["plan", "--topology", tp, "--prediction", pp, "--out", str(tmp_path / "o.json")]) == 3


def test_cpu_and_memory_of_a_new_job_stay_on_one_socket():
    # 실측: 가중치 오프로드 추론의 CPU 를 GPU 소켓에, 메모리를 다른 소켓에 두면 −30.6%, −32.8%
    t = topology()
    node = node_from_topology(t)
    p = prediction({"W": job(gpu={G1: (0.4, 10.0, 1.0)}, dram={"socket:0": (28.0, 33.0)}, cores=1.0, cpus=S0)})
    d = demand_of(p, "W", node, DEFAULTS)
    assert {(c.cpu_numa, c.mem_numa) for c in options(node, d, 1, DEFAULTS)} == {("numa:0", "numa:0"), ("numa:1", "numa:1")}
    split = [Choice((G1,), "numa:0", "whole", "numa:1", "preferred")]
    masks, _ = resolve(node, ["W"], split, [])
    assert violations(node, ["W"], split, masks, {"W": d}, DEFAULTS, {"W"}) == ["CPU·메모리 다른 소켓: W"]
    assert violations(node, ["W"], split, masks, {"W": d}, DEFAULTS, set()) == []      # 고정 작업은 보지 않는다
    state = {"node": "n1", "jobs": {"W": {"gpus": [G1], "cpus": S0, "mem": {"node": 1, "policy": "preferred"}}}}
    p["jobs"]["A"] = job(gpu={G0: (0.3, 1.0, 1.0)}, cores=1.0, cpus=S0)
    out = plan(t, p, ["A"], state, cfg=cfg())
    assert out["result"] == "선택" and out["chosen"]["jobs"]["W"]["mem_numa"] == "numa:1"


def test_memory_capacity_is_a_limit_for_preferred_too():
    # ZeRO-3 둘을 한 노드에(실측: bind 에서 커널 메모리 부족으로 한쪽 종료). 노드 64 GiB, 작업마다 상주 40 GiB
    big = dict(dram={"socket:0": (10.0, 12.0)}, cores=2.0, cpus=S0, rss=(40.0, 22.0, 18.0))
    p = prediction({"A": job(gpu={G0: (0.3, 1, 1)}, **big), "B": job(gpu={G1: (0.3, 1, 1)}, **big)})
    for policy in ("preferred", "bind"):
        out = plan(topology(), p, cfg=cfg(mem_policy=policy))
        assert out["search"]["infeasible"].get("메모리 용량", 0) > 0
        ch = out["chosen"]["jobs"]
        assert ch["A"]["mem_numa"] != ch["B"]["mem_numa"] and ch["A"]["mem_policy"] == policy
    assert out["baselines"]["B1"]["hard"] == ["메모리 용량: numa:0 상주 합 80 > 0.9 × 64 GiB"]


def test_capacity_is_checked_only_where_new_memory_goes():
    # 고정 작업이 이미 노드0 을 60 GiB 채웠어도 새 작업을 노드1 에 두면 된다
    p = prediction({"F": job(gpu={G0: (0.3, 1, 1)}, cores=1.0, cpus=S0, rss=(60.0, 50.0, 10.0)),
                    "N": job(dram=NOMEM, cores=1.0, cpus=S0, rss=(4.0, 3.0, 1.0))})
    state = {"node": "n1", "jobs": {"F": {"gpus": [G0], "cpus": S0, "mem": {"node": 0, "policy": "preferred"}}}}
    out = plan(topology(), p, ["N"], state, cfg=cfg())
    assert out["result"] == "선택" and out["chosen"]["jobs"]["N"]["mem_numa"] == "numa:1"
    assert out["search"]["infeasible"] == {"메모리 용량": 1}


def test_running_job_load_counts_and_a_mask_across_sockets_is_split_by_cpus():
    p = prediction({"F": job(dram=NOMEM, cores=8.0, cpus="0-31"), "N": job(dram=NOMEM, cores=2.0, cpus=S0)})
    state = {"node": "n1", "jobs": {"F": {"gpus": [], "cpus": "0-31", "mem": {"policy": "default"}}}}
    out = plan(topology(), p, ["N"], state, cfg=cfg())
    c = out["chosen"]
    assert use(c, "cpu:socket:0")["jobs"]["F"] == 4.0 and use(c, "cpu:socket:1")["jobs"]["F"] == 4.0
    assert c["busiest"]["ratio"] == pytest.approx(6 / 8) and c["jobs"]["F"]["cpu_mode"] == "given"


def test_running_state_is_fixed_and_narrow_masks_are_exclusive():
    t = topology()
    p = prediction({"I": job(gpu={G1: (0.4, 0, 0)}, cores=1.0, cpus="0,16"), "Z": job(gpu={G0: (0.3, 4, 4)}, **OFFLOAD)})
    state = {"schema": "gpubase-fabric.placement-state/v1alpha1", "node": "n1",
             "jobs": {"I": {"gpus": [G1], "cpus": "0,16", "mem": {"node": 0, "policy": "preferred"}}}}
    out = plan(t, p, ["Z"], state, cfg=cfg())
    z = out["chosen"]["jobs"]["Z"]
    assert z["gpus"] != [G1] and "I" in out["chosen"]["jobs"] and out["chosen"]["jobs"]["I"]["cpu_mode"] == "given"
    if z["cpu_numa"] == "numa:0":
        assert not set(parse_cpulist(z["cpus"])) & {0, 16}             # 고정 작업의 좁은 마스크는 피한다
    assert out["target"]["jobs"]["Z"]["cpus"] == z["cpus"] and out["target"]["schema"].endswith("placement-state/v1alpha1")
    with pytest.raises(InputError, match="이미 상태"):
        plan(t, p, ["I"], state, cfg=cfg())
    with pytest.raises(InputError, match="노드"):
        plan(t, p, ["Z"], dict(state, node="other"), cfg=cfg())


@pytest.mark.parametrize("jobs, msg", [
    (["I"], "jobs"),
    ({"I": "GPU1"}, "객체"),
    ({"I": {"gpus": [G1], "cpus": 16}}, "cpus"),
    ({"I": {"gpus": G1, "cpus": "0,16"}}, "gpus"),
    ({"I": {"gpus": [G1], "cpus": "0,16", "mem": [0]}}, "mem"),
    ({"I": {"gpus": [G1], "cpus": "0,16", "mem": {"node": "x", "policy": "bind"}}}, "메모리 노드"),
    ({"I": {"gpus": [G1], "cpus": "0,16", "mem": {"node": 0, "policy": "interleave"}}}, "메모리 정책"),
])
def test_malformed_state_is_an_input_error(tmp_path, capsys, jobs, msg):
    t = topology()
    p = prediction({"I": job(gpu={G1: (0.4, 0, 0)}, cores=1.0, cpus="0,16"), "Z": job(gpu={G0: (0.3, 4, 4)}, **OFFLOAD)})
    state = {"schema": "gpubase-fabric.placement-state/v1alpha1", "node": "n1", "jobs": jobs}
    with pytest.raises(InputError, match=msg):
        plan(t, p, ["Z"], state, cfg=cfg())
    tp, pp, sp = (write(tmp_path / f, d) for f, d in (("t.json", t), ("p.json", p), ("s.json", state)))
    assert main(["plan", "--topology", tp, "--prediction", pp, "--running", sp, "--job", "Z", "--out", "-"]) == 2
    assert msg in capsys.readouterr().err


def test_greedy_when_too_many_candidates_and_determinism():
    p = prediction({"A": job(gpu={G0: (0.3, 4, 4)}, **OFFLOAD), "B": job(gpu={G1: (0.3, 4, 4)}, **OFFLOAD)})
    full = plan(topology(), p, cfg=cfg())
    again = plan(topology(), p, cfg=cfg())
    assert full["chosen"]["jobs"] == again["chosen"]["jobs"] and full["search"]["exhaustive"]
    g = plan(topology(), p, cfg=cfg(max_candidates=3))
    assert not g["search"]["exhaustive"] and any("탐색 불완전" in n for n in g["notes"])
    assert g["chosen"]["jobs"]["A"]["mem_numa"] != g["chosen"]["jobs"]["B"]["mem_numa"]


def test_job_summary_and_gpu_count_override():
    p = prediction({"A": job(gpu={G0: (0.6, 3.0, 1.0)}, dram={"socket:0": (8.0, 9.0)}, cores=2.0, cpus="0-1")})
    out = plan(topology(smt=False), p, jobs_cfg={"A": {"gpus": 2}}, cfg=cfg())
    j = out["jobs"]["A"]
    assert j["gpus_needed"] == 2 and j["main"] == "gpu" and j["denominators_GBps"]["dram:socket:0"] == 85.0
    assert len(out["chosen"]["jobs"]["A"]["gpus"]) == 2
    assert not any("GPU 수를 프로파일" in n for n in out["notes"])


def test_cli_writes_json_and_protects_inputs(tmp_path, capsys):
    tp = write(tmp_path / "t.json", topology(smt=False))
    pp = write(tmp_path / "p.json", prediction({"A": job(gpu={G0: (0.5, 1, 1)}, cores=2.0, cpus="0-1")}))
    out = tmp_path / "plan.json"
    assert main(["plan", "--topology", tp, "--prediction", pp, "--out", str(out)]) == 0
    doc = json.loads(out.read_text(), parse_constant=lambda x: (_ for _ in ()).throw(ValueError(x)))
    assert doc["schema"] == "gpubase-fabric.placement-plan/v1alpha1" and doc["result"] == "선택"
    assert "③ 배치" in capsys.readouterr().out
    assert main(["plan", "--topology", tp, "--prediction", pp, "--out", pp]) == 2
    assert "입력 파일과 같다" in capsys.readouterr().err
    assert main(["plan", "--topology", pp, "--prediction", pp]) == 2


def test_output_file_follows_umask_and_temp_name_has_the_command(tmp_path, monkeypatch):
    import os
    import tempfile
    from workload_placement import __main__ as cli
    tp = write(tmp_path / "t.json", topology(smt=False))
    pp = write(tmp_path / "p.json", prediction({"A": job(gpu={G0: (0.5, 1, 1)}, cores=2.0, cpus="0-1")}))
    out = tmp_path / "plan.json"
    old = os.umask(0o027)
    try:
        assert main(["plan", "--topology", tp, "--prediction", pp, "--out", str(out)]) == 0
    finally:
        os.umask(old)
    assert out.stat().st_mode & 0o777 == 0o640
    seen, real_mkstemp = [], tempfile.mkstemp

    def mkstemp(**kw):
        seen.append(kw["prefix"])
        return real_mkstemp(**kw)
    monkeypatch.setattr(cli.tempfile, "mkstemp", mkstemp)
    cli._write(str(tmp_path / "f.json"), "{}\n", [], "fairness")
    assert seen == [".fairness-"] and [p.name for p in tmp_path.iterdir() if p.name.endswith(".tmp")] == []


def test_config_validation(tmp_path):
    c = tmp_path / "c.json"
    c.write_text('{"mem_capacity_share": 0.8}')
    assert load_config(str(c))["mem_capacity_share"] == 0.8
    for bad in ('{"nope": 1}', '{"mem_policy": "x"}', '{"max_candidates": -1}', '{"gpu_use_sm": true}', "[]"):
        c.write_text(bad)
        with pytest.raises(InputError):
            load_config(str(c))


def test_gpu_use_from_process_count_when_sm_is_missing():
    p = prediction({"A": job(gpu={G0: (None, 0, 0), G2: (None, 0, 0)}, procs={G0: 1.0, G2: 0.0})})
    d = demand_of(p, "A", node_from_topology(topology()), DEFAULTS)
    assert d.gpus == [G0] and any("프로세스 수" in n for n in d.notes)


def test_infeasible_reasons_count_each_candidate_once():
    # 두 작업이 GPU 두 장씩 원하면 후보마다 GPU 두 장 모두 나눔 → 사유는 후보당 한 번
    p = prediction({"A": job(gpu={G0: (0.5, 1, 1)}), "B": job(gpu={G1: (0.5, 1, 1)})})
    t = topology(gpus=((G0, 0, "numa:0"), (G1, 1, "numa:0")), smt=False)
    out = plan(t, p, jobs_cfg={"A": {"gpus": 2}, "B": {"gpus": 2}}, cfg=cfg())
    assert out["result"] == "배치 불가"
    assert out["search"]["infeasible"] == {"GPU 나눔": out["search"]["candidates"]}


def test_unknown_job_keys_are_rejected():
    p = prediction({"I": job(gpu={G1: (0.4, 0.1, 0.0)}, cores=1.0, cpus=S0)})
    with pytest.raises(InputError, match="I 의 모르는 키 cpus, nope"):
        plan(topology(), p, jobs_cfg={"I": {"gpus": 1, "nope": 1, "cpus": 6}}, cfg=cfg())


def test_hints_carry_gpu_nic_and_numactl():
    p = prediction({"R": job(gpu={G0: (0.2, 0, 0)}, nic={ND: {"rx": 20.0}}, dram={"socket:0": (11.0, 12.0)},
                             cores=1.0, cpus=S0)})
    out = plan(topology(), p, cfg=cfg())
    cmd = out["chosen"]["jobs"]["R"]["hints"]["command"]
    assert "CUDA_VISIBLE_DEVICES=0" in cmd and "NCCL_IB_HCA=mlx5_0:1" in cmd
    assert "numactl --physcpubind=0-7,16-23 --preferred=0" in cmd


def test_without_sibling_groups_the_socket_cpu_counts_each_cpu():
    p = prediction({"Z": job(gpu={G0: (0.3, 1, 1)}, cores=8.0, cpus=S0)})
    out = plan(topology(smt=False), p, cfg=cfg())
    assert use(out["chosen"], "cpu:socket:0")["spec"] == 16 and any("분모를 CPU 수로" in n for n in out["notes"])
    out = plan(topology(), p, cfg=cfg())
    assert use(out["chosen"], "cpu:socket:0")["spec"] == 8 and not any("분모를 CPU 수로" in n for n in out["notes"])


def test_devices_are_named_in_output_and_accepted_by_name_in_state():
    """표시와 상태 파일은 GPU0·nvme0 이름을 쓰고, 키(gpus, 자원 id)는 BDF 그대로."""
    t = topology()
    node = node_from_topology(t)                     # 이름 없는 옛 토폴로지: nvidia-smi 번호와 NVMe 블록 장치로
    assert [node.gpus[b].label for b in (G0, G1, G2)] == ["GPU0", "GPU1", "GPU2"] and node.nvmes[NV].label == "nvme0"
    t2 = topology()
    for d in t2["devices"]:
        if d["id"] == G2:
            d["label"] = "GPU5"                       # 토폴로지의 이름이 먼저
    assert node_from_topology(t2).gpu_ref("gpu5") == G2 and node_from_topology(t2).gpu_ref("GPU9") is None
    p = prediction({"I": job(gpu={G1: (0.4, 0, 0)}, cores=1.0, cpus="0,16"),
                    "A": job(gpu={G0: (0.3, 4, 4)}, **OFFLOAD), "B": job(gpu={G2: (0.3, 4, 4)}, **OFFLOAD)})
    state = {"node": "n1", "jobs": {"I": {"gpus": ["GPU1"], "cpus": "0,16", "mem": {"node": 0, "policy": "preferred"}}}}
    out = plan(t, p, ["A", "B"], state, cfg=cfg())
    assert out["chosen"]["jobs"]["I"]["gpus"] == [G1] and out["chosen"]["jobs"]["I"]["gpu_names"] == ["GPU1"]
    assert [resource_name(k, node) for k in (f"gpu_link:{G0}/out", f"nvme:{NV}/read", "dram:socket:1", "cpu:socket:0",
                                             f"nic_line:{ND}/tx")] == \
        ["GPU0 PCIe 링크 TX", "nvme0 읽기", "소켓1 메모리", "소켓0 CPU", "NIC eth0 회선 TX"]
    text = table(out)
    assert "  I: GPU1 | CPU" in text and "GPU 0000:" not in text
    with pytest.raises(InputError, match="GPU GPU7 가 토폴로지에 없다"):
        plan(t, p, ["A"], dict(state, jobs={"I": dict(state["jobs"]["I"], gpus=["GPU7"])}), cfg=cfg())
