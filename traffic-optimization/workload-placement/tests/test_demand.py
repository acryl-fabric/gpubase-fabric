# Copyright 2026 ACRYL Inc. and the JONATHAN GPUBASE Fabric contributors
# SPDX-License-Identifier: MPL-2.0
#
# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""작업 수요: 자원 id 나누기, "쓴다", 역할별 수요, 단계 중 가장 큰 것, 작업 요약, 다른 노드 행."""
import pytest

from fab import G0, G1, ND, NV, job, prediction, topology
from workload_placement.config import DEFAULTS
from workload_placement.demand import demand_of, split_id
from workload_placement.inputs import InputError, node_from_topology

NODE = node_from_topology(topology())


def test_split_id():
    assert split_id("n1/gpu_link:0000:31:00.0/in") == ("n1", "gpu_link", "0000:31:00.0/in")
    assert split_id("*2/dram:socket:0") == ("*2", "dram", "socket:0")
    with pytest.raises(InputError):
        split_id("dram:socket:0")


def test_offload_training_demand():
    p = prediction({"Z": job(gpu={G0: (0.4, 6.0, 5.0), G1: (0.0, 0.0, 0.0)}, dram={"socket:0": (35.0, 57.0)},
                             cores=25.0, cpus="0-7,16-23", rss=(82.0, 44.0, 38.0))})
    d = demand_of(p, "Z", NODE, DEFAULTS)
    assert d.gpus == [G0]                                   # G1 은 SM·링크 모두 0 → 안 씀
    assert d.gpu[0]["in"] == (6.0, pytest.approx(7.2)) and d.gpu[0]["out"][0] == 5.0
    assert d.dram == (35.0, 57.0) and d.dram_home == ["socket:0"]
    assert d.cores == 25.0 and d.cpu_numa == ["numa:0"]
    assert (d.rss_gib, d.anon_gib, d.shmem_gib) == (82.0, 44.0, 38.0)
    assert d.progress["rate_per_s"] == 10.0
    assert d.ratios["dram"] == pytest.approx(35 / 85)
    assert d.main == "cpu" and d.ratios["cpu"] == pytest.approx(25 / 16)   # 노드 CPU 16개 중 25코어어치


def test_uses_threshold_and_link_only_gpu():
    # SM 이 문턱 아래여도 링크를 쓰면 그 GPU 를 쓴다; 문턱 아래 링크·메모리는 수요가 아니다
    p = prediction({"C": job(gpu={G1: (0.01, 3.0, 0.01)}, dram={"socket:1": (0.01, 0.015)})})
    d = demand_of(p, "C", NODE, DEFAULTS)
    assert d.gpus == [G1] and d.gpu[0]["out"] == (0.0, 0.0)
    assert d.dram == (0.0, 0.0) and d.dram_home == []
    assert any("CPU 집합" in n for n in d.notes) and any("상주 메모리" in n for n in d.notes)


def test_nvme_nic_and_largest_phase():
    later = job(gpu={G0: (0.9, 1.0, 1.0)}, dram={"socket:0": (40.0, 60.0)}, cores=2.0, cpus="0-1")[0]
    later["phase"] = "eval"
    p = prediction({"R": job(gpu={G0: (0.5, 2.0, 0.5)}, dram={"socket:0": (10.0, 12.0)}, cores=8.0, cpus="0-7",
                             nvme={NV: {"read": 2.5}}, nic={ND: {"tx": 20.0}}, phases=[later])})
    d = demand_of(p, "R", NODE, DEFAULTS)
    assert d.dram == (40.0, 60.0)                           # 자원마다 p95 가 큰 단계
    assert d.gpu[0]["sm"][0] == 0.9 and d.gpu[0]["in"][0] == 2.0
    assert d.cores == 8.0                                   # CPU 는 코어가 많은 단계
    assert d.nvme == {NV: {"read": (2.5, 3.0)}} and d.nic == {ND: {"tx": (20.0, 24.0)}}
    assert d.ratios["nvme"] == pytest.approx(2.5 / 3.9) and d.ratios["nic"] == pytest.approx(0.8)
    assert d.main == "gpu"                                  # SM 0.9 가 가장 큼
    assert d.progress["name"] == "x/run"


def test_other_node_rows():
    p = prediction({"X": job(gpu={G0: (0.5, 1.0, 1.0)}, node="other")}, node="other")
    with pytest.raises(InputError, match="다른 노드: other"):
        demand_of(p, "X", NODE, DEFAULTS)
    with pytest.raises(InputError, match="없다"):
        demand_of(p, "Y", NODE, DEFAULTS)
