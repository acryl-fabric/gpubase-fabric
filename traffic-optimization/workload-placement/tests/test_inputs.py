# Copyright 2026 ACRYL Inc. and the JONATHAN GPUBASE Fabric contributors
# SPDX-License-Identifier: MPL-2.0
#
# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""입력 읽기: 스키마 확인, 엄격한 JSON, CPU 목록, 토폴로지 → 노드 모형."""
import pytest

from fab import G0, G1, G2, ND, NV, topology, write
from workload_placement.inputs import InputError, format_cpulist, load, node_from_topology, parse_cpulist


def test_load_checks_schema(tmp_path):
    p = write(tmp_path / "t.json", topology())
    assert load(p, "topology")["node"] == "n1"
    with pytest.raises(InputError, match="prediction 형식이 아니다"):
        load(p, "prediction")


def test_load_rejects_nan_and_missing(tmp_path):
    p = tmp_path / "bad.json"
    p.write_text('{"schema": "gpubase-fabric.topology/v1alpha1", "x": NaN}')
    with pytest.raises(InputError, match="유한하지 않은"):
        load(str(p), "topology")
    with pytest.raises(InputError):
        load(str(tmp_path / "none.json"), "topology")
    (tmp_path / "text.json").write_text("not json")
    with pytest.raises(InputError, match="JSON 이 아니다"):
        load(str(tmp_path / "text.json"), "topology")


@pytest.mark.parametrize("text,cpus", [("0-3,8", {0, 1, 2, 3, 8}), ("", set()), ("5", {5}), ("0-1, 4-5", {0, 1, 4, 5})])
def test_cpulist(text, cpus):
    assert parse_cpulist(text) == cpus
    assert parse_cpulist(format_cpulist(cpus)) == cpus


def test_cpulist_bad():
    with pytest.raises(InputError):
        parse_cpulist("3-1")
    with pytest.raises(InputError):
        parse_cpulist("a-b")
    assert format_cpulist({3, 0, 1, 2, 7, 9, 10}) == "0-3,7,9-10"


def test_node_model():
    n = node_from_topology(topology())
    assert n.name == "n1" and n.sockets() == ["socket:0", "socket:1"]
    assert n.numa["numa:0"].cpus == parse_cpulist("0-7,16-23") and n.numa["numa:0"].mem_gib == 64
    assert {b: (g.index, g.numa) for b, g in n.gpus.items()} == {G0: (0, "numa:0"), G1: (1, "numa:0"), G2: (2, "numa:1")}
    assert n.nvmes[NV].numa == "numa:1"
    assert n.ports[ND].numa == "numa:0" and n.ports[ND].line_GBps == 25.0 and n.ports[ND].device == "mlx5_0"
    assert n.numa_of_cpus({1, 9}) == ["numa:0", "numa:1"]
    assert n.socket_of("numa:1") == "socket:1" and n.numa_by_node(1).id == "numa:1"
    assert n.shared == {} and n.notes == []


def test_node_shared_links_and_unknown_index():
    t = topology(gpus=((G0, None, "numa:0"), (G1, 1, "numa:0")), shared=((G0, G1),))
    n = node_from_topology(t)
    assert n.shared[frozenset((G0, G1))] == [("link:sw-up", 31.5)]
    assert any("GPU 번호" in x for x in n.notes)


def test_node_single_numa_fallback():
    t = topology()
    t["numa"] = t["numa"][:1]
    for d in t["devices"]:
        d["numa"] = None
    n = node_from_topology(t)
    assert all(g.numa == "numa:0" for g in n.gpus.values())


def test_node_needs_numa():
    t = topology()
    t["numa"] = []
    with pytest.raises(InputError, match="NUMA"):
        node_from_topology(t)
