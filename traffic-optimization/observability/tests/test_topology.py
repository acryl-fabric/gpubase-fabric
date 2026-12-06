# Copyright 2026 ACRYL Inc. and the JONATHAN GPUBASE Fabric contributors
# SPDX-License-Identifier: MPL-2.0
#
# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""topology: sysfs PCI 트리 → 호스트 브리지·브리지·장치·링크. 가짜 호스트만 쓴다."""
import pytest

from observability import topology as tp
from observability.hostenv import HostEnv

from fakehost import FakeHost, dev_node


def by_id(items):
    return {x["id"]: x for x in items}


def build(h, **kw):
    return tp.build(HostEnv(root=h.root), **kw)


# --------------------------------------------------------------------------- 단위와 이름

def test_bdf_is_normalized_to_lowercase_with_at_least_four_domain_digits():
    assert tp.normalize_bdf("0000:CA:00.0") == "0000:ca:00.0"
    assert tp.normalize_bdf("00000000:31:00.0") == "0000:31:00.0"     # nvidia-smi 형식
    assert tp.normalize_bdf("10000:01:00.0") == "10000:01:00.0"       # VMD 도메인은 다섯 자리
    assert tp.normalize_bdf("31:00.0") is None


def test_lane_rate_uses_the_encoding_of_each_generation():
    assert tp.lane_GBps(2.5) == pytest.approx(0.25)
    assert tp.lane_GBps(5.0) == pytest.approx(0.5)
    assert tp.lane_GBps(16.0) == pytest.approx(16 * 128 / 130 / 8)
    assert tp.lane_GBps(64.0) is None          # Gen6 FLIT 방식은 계산하지 않는다


def test_capacity_takes_the_smaller_end_and_needs_both():
    assert tp.link_capacity(16.0, 8, 16.0, 16) == (16.0, 8, pytest.approx(15.754, abs=1e-3))
    assert tp.link_capacity(16.0, 16, 8.0, 4)[:2] == (8.0, 4)
    assert tp.link_capacity(None, 16, 16.0, 16) == (None, None, None)


# --------------------------------------------------------------------------- 개발 노드 축소판

@pytest.fixture
def node(tmp_path):
    return build(dev_node(tmp_path))


def test_dev_node_devices_and_kinds(node):
    devs = by_id(node["devices"])
    assert {k: v["kind"] for k, v in devs.items()} == {
        "0000:03:00.0": "display", "0000:17:00.0": "nic", "0000:17:00.1": "nic",
        "0000:31:00.0": "gpu", "0000:4b:00.0": "gpu", "0000:98:00.0": "nvme"}
    assert devs["0000:17:00.0"]["netdevs"] == ["netdev:ens9f0np0"]
    assert devs["0000:17:00.0"]["rdma_ports"] == ["rdma:mlx5_0/1"] and devs["0000:17:00.0"]["rdma"]
    port = {p["id"]: p for p in node["rdma_ports"]}["rdma:mlx5_0/1"]
    assert (port["netdev"], port["netdev_source"]) == ("netdev:ens9f0np0", "gid_attrs")
    assert devs["0000:98:00.0"]["block_devices"] == ["nvme0n1"]
    assert devs["0000:98:00.0"]["nvme_controllers"] == ["nvme0"] and devs["0000:31:00.0"]["nvme_controllers"] == []
    assert devs["0000:31:00.0"]["driver"] == "nvidia"
    assert devs["0000:98:00.0"]["numa"] == "numa:1"


def test_device_behind_a_pci_bridge_is_kept(node):
    """기존 도구는 바로 위 포트로 IIO stack 을 찾아 이런 장치를 목록에서 뺐다."""
    devs, bridges = by_id(node["devices"]), by_id(node["bridges"])
    assert devs["0000:03:00.0"]["parent"] == "0000:02:00.0"
    assert bridges["0000:02:00.0"]["role"] == "pci_bridge"
    assert bridges["0000:00:1c.3"]["role"] == "root_port"
    assert tp.path_to_host(node, "0000:03:00.0") == ["0000:03:00.0", "0000:02:00.0", "0000:00:1c.3", "hb:0000:00"]


def test_links_capacity_and_shared_functions(node):
    links = by_id(node["links"])
    gpu = links["link:0000:31:00"]
    assert (gpu["upstream"], gpu["gen"], gpu["width"]) == ("0000:30:02.0", 4, 16)
    assert gpu["cap_GBps"] == pytest.approx(31.508, abs=1e-3)
    assert links["link:0000:17:00"]["functions"] == ["0000:17:00.0", "0000:17:00.1"]
    nvme = links["link:0000:98:00"]          # 장치 Gen3 x4, 포트 Gen4 x4 → Gen3 x4
    assert (nvme["gen"], nvme["width"]) == (3, 4) and nvme["cap_GBps"] == pytest.approx(3.938, abs=1e-3)
    assert links["link:0000:03:00"]["cap_GBps"] is None      # 장치 쪽 링크 속성이 없다
    assert by_id(node["devices"])["0000:17:00.1"]["link"] == "link:0000:17:00"


def test_numa_sockets_and_host_bridges(node):
    assert [(n["id"], n["socket"], n["cpus"]) for n in node["numa"]] == [
        ("numa:0", "socket:0", "0-31,64-95"), ("numa:1", "socket:1", "32-63,96-127")]
    assert node["sockets"] == [{"id": "socket:0", "numa": ["numa:0"]}, {"id": "socket:1", "numa": ["numa:1"]}]
    hbs = by_id(node["host_bridges"])
    assert hbs["hb:0000:97"]["numa"] == "numa:1" and hbs["hb:0000:30"]["parent"] is None
    assert node["sources"] == {"sysfs": "ok"} and node["schema"] == tp.SCHEMA


def test_references_resolve(node):
    ids = {x["id"] for k in ("bridges", "devices", "host_bridges", "links", "netdevs", "rdma_ports", "numa")
           for x in node[k]}
    for d in node["devices"]:
        for ref in [d["parent"], d["link"], d["numa"]] + d["netdevs"] + d["rdma_ports"]:
            assert ref is None or ref in ids, ref
    for l in node["links"]:
        assert l["upstream"] in ids and all(f in ids for f in l["functions"])


def test_gpus_and_nvme_get_display_names_and_keys_stay_bdf(node):
    """이름은 표시용이다. GPU 는 BDF 순서(nvidia-smi 가 없을 때), NVMe 는 커널 컨트롤러 이름."""
    devs = by_id(node["devices"])
    assert {k: (v["label"], v["label_source"]) for k, v in devs.items() if v["label"]} == {
        "0000:31:00.0": ("GPU0", "bus_order"), "0000:4b:00.0": ("GPU1", "bus_order"),
        "0000:98:00.0": ("nvme0", "kernel")}
    assert devs["0000:17:00.0"]["label"] is None and devs["0000:17:00.0"]["label_source"] is None
    assert tp.device_names(node) == {"0000:31:00.0": "GPU0", "0000:4b:00.0": "GPU1", "0000:98:00.0": "nvme0"}


def test_display_names_follow_nvidia_smi_numbers_and_old_records():
    gpu = lambda bdf, index=None: {"id": bdf, "kind": "gpu", "gpu": None if index is None else {"index": index}}
    # nvidia-smi 번호가 BDF 순서와 달라도 번호를 따른다
    t = {"devices": [gpu("0000:31:00.0", 1), gpu("0000:ca:00.0", 0)]}
    assert tp.device_labels(t) == {"0000:31:00.0": ("GPU1", "nvidia-smi"), "0000:ca:00.0": ("GPU0", "nvidia-smi")}
    # 한 GPU 라도 번호가 없으면 모두 BDF 순서(섞으면 이름이 겹칠 수 있다)
    t = {"devices": [gpu("0000:ca:00.0", 0), gpu("0000:31:00.0")]}
    assert tp.device_names(t) == {"0000:31:00.0": "GPU0", "0000:ca:00.0": "GPU1"}
    # VF 는 이름이 없다. NVMe 는 sysfs 컨트롤러 이름, 옛 기록은 블록 장치 이름으로(다중 경로 숨은 경로는
    # 컨트롤러 번호 Y: nvme<서브시스템>c<Y>n<ns>), 컨트롤러가 하나가 아니면 모른다
    t = {"devices": [dict(gpu("0000:31:00.0"), physfn=None), dict(gpu("0000:31:00.4"), physfn="0000:31:00.0"),
                     {"id": "0000:97:00.0", "kind": "nvme", "block_devices": ["nvme0n1"], "nvme_controllers": ["nvme1"]},
                     {"id": "0000:98:00.0", "kind": "nvme", "block_devices": ["nvme0c2n1"]},
                     {"id": "0000:99:00.0", "kind": "nvme", "block_devices": ["nvme3n1", "nvme4n1"]},
                     {"id": "0000:9a:00.0", "kind": "nvme", "block_devices": [], "nvme_controllers": []}]}
    assert tp.device_names(t) == {"0000:31:00.0": "GPU0", "0000:97:00.0": "nvme1", "0000:98:00.0": "nvme2"}


# --------------------------------------------------------------------------- 다른 모양의 서버

def test_card_in_a_narrower_slot_uses_the_slot_width(tmp_path):
    h = FakeHost(tmp_path)
    hb = h.host_bridge(0, 0x30)
    h.bridge("0000:30:02.0", hb, width=8)
    h.gpu("0000:31:00.0", "0000:30:02.0", width=16)
    link = build(h)["links"][0]
    assert link["width"] == 8 and link["ends"]["device"]["max_width"] == 16


def test_pcie_switch_roles_and_links(tmp_path):
    h = FakeHost(tmp_path)
    hb = h.host_bridge(0, 0x30)
    h.bridge("0000:30:02.0", hb)                        # 루트 포트
    h.bridge("0000:31:00.0", "0000:30:02.0")            # 스위치 상향 포트
    for dev, bus in ((0x00, 0x33), (0x01, 0x34), (0x02, 0x35)):
        h.bridge(f"0000:32:{dev:02x}.0", "0000:31:00.0")  # 하향 포트
    h.gpu("0000:33:00.0", "0000:32:00.0")
    h.gpu("0000:34:00.0", "0000:32:01.0")
    h.nic("0000:35:00.0", "0000:32:02.0", rdma=("mlx5_0",))
    t = build(h)
    roles = {b["id"]: b["role"] for b in t["bridges"]}
    assert roles == {"0000:30:02.0": "root_port", "0000:31:00.0": "switch_up", "0000:32:00.0": "switch_down",
                     "0000:32:01.0": "switch_down", "0000:32:02.0": "switch_down"}
    links = by_id(t["links"])
    assert links["link:0000:31:00"]["upstream"] == "0000:30:02.0"     # 루트 포트 ↔ 스위치
    assert "link:0000:32:00" not in links                             # 스위치 안쪽은 링크가 아니다
    assert links["link:0000:33:00"]["upstream"] == "0000:32:00.0"


def test_two_level_switch(tmp_path):
    h = FakeHost(tmp_path)
    hb = h.host_bridge(0, 0x10)
    h.bridge("0000:10:01.0", hb)
    h.bridge("0000:11:00.0", "0000:10:01.0")       # 1단 상향
    h.bridge("0000:12:00.0", "0000:11:00.0")       # 1단 하향
    h.bridge("0000:13:00.0", "0000:12:00.0")       # 2단 상향
    h.bridge("0000:14:00.0", "0000:13:00.0")       # 2단 하향
    h.gpu("0000:15:00.0", "0000:14:00.0")
    roles = {b["id"]: b["role"] for b in build(h)["bridges"]}
    assert [roles[b] for b in ("0000:10:01.0", "0000:11:00.0", "0000:12:00.0", "0000:13:00.0", "0000:14:00.0")] == \
        ["root_port", "switch_up", "switch_down", "switch_up", "switch_down"]


def test_vmd_nested_root_bus_keeps_five_digit_domain_and_unknown_numa(tmp_path):
    h = FakeHost(tmp_path)
    hb = h.host_bridge(0, 0x00)
    h.func("0000:00:0e.0", hb, 0x010400, vendor=0x8086, device=0x28C0)       # VMD 컨트롤러
    vmd = h.host_bridge(0x10000, 0x00, under="0000:00:0e.0")
    h.bridge("10000:00:02.0", vmd, gen=4, width=4)
    h.nvme("10000:01:00.0", "10000:00:02.0", numa=-1)
    t = build(h)
    hbs = by_id(t["host_bridges"])
    assert hbs["hb:10000:00"]["parent"] == "0000:00:0e.0"
    nvme = by_id(t["devices"])["10000:01:00.0"]
    assert nvme["numa"] is None and nvme["link"] == "link:10000:01:00"


def test_virtual_function_uses_the_link_of_its_physical_function(tmp_path):
    h = FakeHost(tmp_path)
    hb = h.host_bridge(0, 0x5d)
    h.bridge("0000:5d:02.0", hb)
    h.nic("0000:5e:00.0", "0000:5d:02.0")
    h.nic("0000:5e:00.2", "0000:5d:02.0", physfn="0000:5e:00.0")
    t = build(h)
    vf = by_id(t["devices"])["0000:5e:00.2"]
    assert vf["physfn"] == "0000:5e:00.0" and vf["link"] == "link:0000:5e:00"
    assert by_id(t["links"])["link:0000:5e:00"]["functions"] == ["0000:5e:00.0"]


def test_uninteresting_devices_are_left_out_unless_all(tmp_path):
    h = FakeHost(tmp_path)
    hb = h.host_bridge(0, 0x00)
    h.func("0000:00:1f.3", hb, 0x040300, vendor=0x8086)       # 오디오
    h.bridge("0000:00:01.0", hb)
    h.gpu("0000:01:00.0", "0000:00:01.0")
    assert [d["id"] for d in build(h)["devices"]] == ["0000:01:00.0"]
    assert [d["id"] for d in build(h, include_all=True)["devices"]] == ["0000:00:1f.3", "0000:01:00.0"]


def test_vga_class_gpu_and_display_are_told_apart(tmp_path):
    h = FakeHost(tmp_path)
    hb = h.host_bridge(0, 0x00)
    h.bridge("0000:00:01.0", hb)
    h.func("0000:01:00.0", "0000:00:01.0", 0x030000, vendor=0x10DE)     # VGA 로 보이는 NVIDIA GPU
    h.func("0000:00:02.0", hb, 0x030000, vendor=0x8086)                 # 내장 그래픽
    kinds = {d["id"]: d["kind"] for d in build(h)["devices"]}
    assert kinds == {"0000:00:02.0": "display", "0000:01:00.0": "gpu"}


def test_no_pci_tree_gives_an_empty_topology_with_status(tmp_path):
    t = tp.build(HostEnv(root=tmp_path))
    assert t["sources"] == {"sysfs": "missing"}
    assert t["devices"] == [] and t["links"] == [] and t["numa"] == []


# --------------------------------------------------------------------------- 장치 쌍

def pair(t, a, b):
    return next(p for p in t["pairs"] if {p["a"], p["b"]} == {a, b})


def test_dev_node_pairs(node):
    gg = pair(node, "0000:31:00.0", "0000:4b:00.0")
    assert (gg["pcie"], gg["same_numa"], gg["cross_socket"], gg["shared_links"]) == ("NODE", True, False, [])
    gn = pair(node, "0000:31:00.0", "0000:98:00.0")
    assert (gn["pcie"], gn["cross_socket"]) == ("SYS", True)
    assert pair(node, "0000:17:00.0", "0000:31:00.0")["pcie"] == "NODE"
    ids = {frozenset((p["a"], p["b"])) for p in node["pairs"]}
    assert frozenset(("0000:17:00.0", "0000:17:00.1")) not in ids     # 같은 장치의 기능끼리는 늘 SAME
    assert not any("0000:03:00.0" in (p["a"], p["b"]) for p in node["pairs"])   # 화면 장치는 기본 쌍이 아니다


def test_pairs_all_and_none(tmp_path):
    h = dev_node(tmp_path)
    assert any("0000:03:00.0" in (p["a"], p["b"]) for p in build(h, pairs="all")["pairs"])
    assert build(h, pairs="none")["pairs"] == []


def _switch(tmp_path):
    h = FakeHost(tmp_path)
    hb = h.host_bridge(0, 0x30)
    h.bridge("0000:30:02.0", hb)
    h.bridge("0000:31:00.0", "0000:30:02.0")
    for dev in range(3):
        h.bridge(f"0000:32:{dev:02x}.0", "0000:31:00.0")
    h.gpu("0000:33:00.0", "0000:32:00.0")
    h.gpu("0000:34:00.0", "0000:32:01.0")
    h.bridge("0000:35:00.0", "0000:32:02.0")       # 2단 스위치
    h.bridge("0000:36:00.0", "0000:35:00.0")
    h.nic("0000:37:00.0", "0000:36:00.0", rdma=("mlx5_0",))
    hb2 = h.host_bridge(0, 0x40)
    h.bridge("0000:40:02.0", hb2)
    h.gpu("0000:41:00.0", "0000:40:02.0", numa=-1)
    return build(h)


def test_switch_pairs_count_a_switch_as_one_bridge(tmp_path):
    t = _switch(tmp_path)
    gg = pair(t, "0000:33:00.0", "0000:34:00.0")
    assert gg["pcie"] == "PIX"
    assert gg["shared_links"] == ["link:0000:31:00"]          # 루트 포트 ↔ 스위치 링크를 같이 쓴다
    assert pair(t, "0000:33:00.0", "0000:37:00.0")["pcie"] == "PXB"
    unknown = pair(t, "0000:33:00.0", "0000:41:00.0")
    assert (unknown["pcie"], unknown["same_numa"], unknown["cross_socket"]) == (None, None, None)


def test_devices_on_one_host_bridge_are_phb(tmp_path):
    h = FakeHost(tmp_path)
    hb = h.host_bridge(0, 0x30)
    h.bridge("0000:30:02.0", hb)
    h.bridge("0000:30:03.0", hb)
    h.gpu("0000:31:00.0", "0000:30:02.0")
    h.nic("0000:32:00.0", "0000:30:03.0")
    assert pair(build(h), "0000:31:00.0", "0000:32:00.0")["pcie"] == "PHB"


def test_netdevs_carry_their_negotiated_ethernet_speed(tmp_path):
    from fakehost import dev_node
    from observability.hostenv import HostEnv
    h = dev_node(tmp_path)
    for name, mbps in (("ens9f0np0", "200000"), ("ens9f1np1", "-1")):        # 꺼진 포트는 -1
        d = h.sys / "class" / "net" / name
        d.mkdir(parents=True, exist_ok=True)
        (d / "speed").write_text(mbps + "\n")
    nets = {n["id"]: n for n in tp.build(HostEnv(root=h.root))["netdevs"]}
    assert (nets["netdev:ens9f0np0"]["speed_Mbps"], nets["netdev:ens9f0np0"]["line_GBps"]) == (200000, 25.0)
    assert nets["netdev:ens9f1np1"]["line_GBps"] is None



def test_rdma_port_netdev_comes_from_gid_0_and_is_unknown_when_ambiguous(tmp_path):
    """포트의 netdev: GID 0 의 netdev. 없으면 같은 기능의 netdev 가 하나뿐인 이더넷 포트만, 여럿이면 모름."""
    h = FakeHost(tmp_path)
    hb = h.host_bridge(0, 0x16)
    h.bridge("0000:16:02.0", hb)
    # 기능 하나에 netdev 둘(대표 netdev + 포트 netdev): GID 0 이 가리키는 쪽
    h.nic("0000:17:00.0", "0000:16:02.0", net=("rep0", "ens9f0np0"), rdma=("mlx5_0",), gid_ndev="ens9f0np0")
    # netdev 둘, GID 를 못 읽음 → 모름
    h.nic("0000:17:00.1", "0000:16:02.0", net=("rep1", "ens9f1np1"), rdma=("mlx5_1",), gid_ndev="")
    # netdev 하나, GID 를 못 읽음 → 그 하나
    h.nic("0000:18:00.0", "0000:16:02.0", net=("ens10np0",), rdma=("mlx5_2",), gid_ndev="")
    ports = {p["id"]: (p["netdev"], p["netdev_source"]) for p in build(h)["rdma_ports"]}
    assert ports == {"rdma:mlx5_0/1": ("netdev:ens9f0np0", "gid_attrs"), "rdma:mlx5_1/1": (None, None),
                     "rdma:mlx5_2/1": ("netdev:ens10np0", "only_netdev")}


def test_numa_smt_groups_follow_sysfs_siblings(tmp_path):
    # 짝 번호 규칙은 기계마다 다르다(n 과 n+코어 수, 또는 이웃 번호) → sysfs 를 그대로 옮긴다
    h = FakeHost(tmp_path)
    h.numa(0, "0-1,4-5", 0, smt=["0,4", "1,5"])
    h.numa(1, "2-3,6-7", 1, smt=["2-3", "6-7"])
    numa = tp.read_numa(HostEnv(root=h.root))
    assert [n["smt"] for n in numa] == [["0,4", "1,5"], ["2-3", "6-7"]]


def test_numa_smt_is_none_when_any_sibling_list_is_missing(tmp_path, node):
    h = FakeHost(tmp_path)
    h.numa(0, "0-3", 0, smt=["0,2"])                  # CPU 1·3 의 짝 목록이 없다
    assert tp.read_numa(HostEnv(root=h.root))[0]["smt"] is None
    assert all(n["smt"] is None for n in node["numa"])  # 짝을 안 적은 가짜 호스트
