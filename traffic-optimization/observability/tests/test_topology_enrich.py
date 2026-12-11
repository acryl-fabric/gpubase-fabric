# Copyright 2026 ACRYL Inc. and the JONATHAN GPUBASE Fabric contributors
# SPDX-License-Identifier: MPL-2.0
#
# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""topology_enrich: lspci 이름, nvidia-smi 번호·NVLink·topo -m, 인터럽트 처리 CPU. 녹화한 출력만 쓴다."""
import pytest

from observability import topology as tp
from observability import topology_enrich as te
from observability.hostenv import HostEnv, Result

from fakehost import dev_node

# 개발 노드의 실제 `lspci -D -mm` 출력 일부(보드 제조사 칸은 지웠다)
LSPCI = """\
0000:00:1c.3 "PCI bridge" "Intel Corporation" "C620 Series Chipset Family PCI Express Root Port #4" -rfa "" ""
0000:02:00.0 "PCI bridge" "ASPEED Technology, Inc." "AST1150 PCI-to-PCI Bridge" -r06 "" ""
0000:03:00.0 "VGA compatible controller" "ASPEED Technology, Inc." "ASPEED Graphics Family" -r52 "" ""
0000:16:02.0 "PCI bridge" "Intel Corporation" "Device 347a" -r04 "" ""
0000:17:00.0 "Ethernet controller" "Mellanox Technologies" "MT28908 Family [ConnectX-6]" "Mellanox Technologies" "MT28908 Family [ConnectX-6]"
0000:17:00.1 "Ethernet controller" "Mellanox Technologies" "MT28908 Family [ConnectX-6]" "Mellanox Technologies" "MT28908 Family [ConnectX-6]"
0000:31:00.0 "3D controller" "NVIDIA Corporation" "Device 20f1" -ra1 "NVIDIA Corporation" "Device 145f"
0000:4b:00.0 "3D controller" "NVIDIA Corporation" "Device 20f1" -ra1 "NVIDIA Corporation" "Device 145f"
0000:98:00.0 "Non-Volatile memory controller" "Samsung Electronics Co Ltd" "NVMe SSD Controller SM981/PM981/PM983" -p02 "Samsung Electronics Co Ltd" "NVMe SSD Controller SM981/PM981/PM983"
"""

# 같은 장비의 실제 출력(`--query-gpu=index,pci.bus_id,name`, `nvlink -s` 는 UUID 를 가렸다, `topo -m`)
QUERY = "0, 00000000:31:00.0, NVIDIA A100-PCIE-40GB\n1, 00000000:4B:00.0, NVIDIA A100-PCIE-40GB\n"
NVLINK = """\
GPU 0: NVIDIA A100-PCIE-40GB (UUID: GPU-00000000-0000-0000-0000-000000000000)
NVML: Unable to retrieve NVLink information as all links are inActive
GPU 1: NVIDIA A100-PCIE-40GB (UUID: GPU-00000000-0000-0000-0000-000000000001)
NVML: Unable to retrieve NVLink information as all links are inActive
"""
TOPO_M = ("\t\x1b[4mGPU0\tGPU1\tNIC0\tNIC1\tCPU Affinity\tNUMA Affinity\tGPU NUMA ID\x1b[0m\n"
          "GPU0\t X \tNODE\tNODE\tNODE\t0-31,64-95\t0\t\tN/A\n"
          "GPU1\tNODE\t X \tNODE\tNODE\t0-31,64-95\t0\t\tN/A\n"
          "NIC0\tNODE\tNODE\t X \tPIX\t\t\t\t\n"
          "NIC1\tNODE\tNODE\tPIX\t X \t\t\t\t\n"
          "\nLegend:\n\n  X    = Self\n  SYS  = Connection traversing PCIe as well as the SMP interconnect\n"
          "  PIX  = Connection traversing at most a single PCIe bridge\n  NV#  = Connection traversing a bonded set of # NVLinks\n"
          "\nNIC Legend:\n\n  NIC0: mlx5_0\n  NIC1: mlx5_1\n\n")

OUTPUTS = {("lspci", "-D", "-mm"): LSPCI,
           ("nvidia-smi", "--query-gpu=index,pci.bus_id,name", "--format=csv,noheader"): QUERY,
           ("nvidia-smi", "nvlink", "-s"): NVLINK,
           ("nvidia-smi", "topo", "-m"): TOPO_M}


def recorded(overrides=None):
    calls = []

    def run(cmd, timeout):
        calls.append(tuple(cmd))
        o = (overrides or {}).get(tuple(cmd))
        if isinstance(o, Result):
            return o
        return Result("ok", 0, OUTPUTS[tuple(cmd)], "")
    run.calls = calls
    return run


def build(tmp_path, runner, tools=True, h=None):
    h = h or dev_node(tmp_path)
    env = HostEnv(root=h.root, runner=runner)
    return te.enrich(tp.build(env), env, tools=tools)


def by_id(items):
    return {x["id"]: x for x in items}


def test_names_gpus_and_nvidia_smi_relations(tmp_path):
    t = build(tmp_path, recorded())
    devs = by_id(t["devices"])
    assert devs["0000:17:00.0"]["name"] == "Mellanox Technologies MT28908 Family [ConnectX-6]"
    assert by_id(t["bridges"])["0000:02:00.0"]["name"] == "ASPEED Technology, Inc. AST1150 PCI-to-PCI Bridge"
    assert devs["0000:4b:00.0"]["gpu"] == {"index": 1, "name": "NVIDIA A100-PCIE-40GB", "nvlink_active": 0}
    assert (devs["0000:4b:00.0"]["label"], devs["0000:4b:00.0"]["label_source"]) == ("GPU1", "nvidia-smi")
    pairs = {frozenset((p["a"], p["b"])): p for p in t["pairs"]}
    gg = pairs[frozenset(("0000:31:00.0", "0000:4b:00.0"))]
    assert gg["pcie"] == gg["nvidia_smi"] == "NODE"
    assert pairs[frozenset(("0000:17:00.1", "0000:31:00.0"))]["nvidia_smi"] == "NODE"   # NIC1 = mlx5_1
    assert pairs[frozenset(("0000:31:00.0", "0000:98:00.0"))]["nvidia_smi"] is None     # NVMe 는 표에 없다
    assert {k: t["sources"][k] for k in ("lspci", "nvidia_smi", "nvlink", "nvidia_smi_topo")} == \
        dict.fromkeys(("lspci", "nvidia_smi", "nvlink", "nvidia_smi_topo"), "ok")


def test_no_tools_calls_nothing_and_keeps_sysfs_references(tmp_path):
    runner = recorded()
    t = build(tmp_path, runner, tools=False)
    assert runner.calls == []
    assert t["sources"]["lspci"] == "disabled" and t["sources"]["nvidia_smi"] == "disabled"
    assert by_id(t["devices"])["0000:17:00.0"]["rdma_ports"] == ["rdma:mlx5_0/1"]


def test_missing_nvidia_smi_is_a_status_not_a_failure(tmp_path):
    missing = Result("missing", None, "", "nvidia-smi: 명령을 찾을 수 없다")
    t = build(tmp_path, recorded({("nvidia-smi", "--query-gpu=index,pci.bus_id,name", "--format=csv,noheader"): missing}))
    assert t["sources"]["nvidia_smi"] == "missing" and t["sources"]["nvidia_smi_topo"] == "disabled"
    assert by_id(t["devices"])["0000:31:00.0"]["gpu"] is None
    assert by_id(t["devices"])["0000:31:00.0"]["label_source"] == "bus_order"     # 이름은 BDF 순서로 남는다
    assert t["sources"]["lspci"] == "ok"


def test_timed_out_topo_leaves_the_cross_check_empty(tmp_path):
    t = build(tmp_path, recorded({("nvidia-smi", "topo", "-m"): Result("timeout", None, "", "")}))
    assert t["sources"]["nvidia_smi_topo"] == "timeout"
    assert "nvidia_smi" not in t["pairs"][0]


def test_parse_topo_m_old_format_uses_device_names():
    old = "\tGPU0\tGPU1\tmlx5_0\tCPU Affinity\nGPU0\t X \tNV2\tPHB\t0-15\nGPU1\tNV2\t X \tPHB\t0-15\nmlx5_0\tPHB\tPHB\t X \t\n"
    rel, nic = te.parse_topo_m(old)
    assert rel[("GPU0", "GPU1")] == "NV2" and rel[("GPU1", "mlx5_0")] == "PHB"
    assert nic == {"mlx5_0": "mlx5_0"}


def test_parse_nvlink_counts_active_links():
    active = ("GPU 0: Tesla V100-SXM2-16GB (UUID: GPU-x)\n\t Link 0: 25.781 GB/s\n\t Link 1: 25.781 GB/s\n"
              "\t Link 2: <inactive>\nGPU 1: Tesla V100-SXM2-16GB (UUID: GPU-y)\n\t Link 0: <inactive>\n")
    assert te.parse_nvlink_status(active) == {0: 2, 1: 0}
    assert te.parse_nvlink_status(NVLINK) == {0: 0, 1: 0}


def test_irq_affinity_counts_irqs_set_to_a_remote_numa_node(tmp_path):
    h = dev_node(tmp_path)
    h.irqs("0000:17:00.0", {200: "3", 201: "40", 202: "70"})      # CPU 40 은 NUMA 1
    h.irqs("0000:98:00.0", {300: "33"})
    t = build(tmp_path, recorded(), h=h)
    nic = by_id(t["devices"])["0000:17:00.0"]["irq"]
    assert nic == {"count": 3, "by_numa": {"numa:0": 2, "numa:1": 1}, "unknown": 0, "remote": 1}
    assert by_id(t["devices"])["0000:98:00.0"]["irq"]["remote"] == 0
    assert by_id(t["devices"])["0000:31:00.0"]["irq"] is None        # MSI 가 없는 장치
    assert t["sources"]["irq_affinity"] == "ok"


@pytest.mark.parametrize("text,expected", [("0-3,8", {0, 1, 2, 3, 8}), ("", set()), ("x", set())])
def test_parse_cpulist(text, expected):
    assert te.parse_cpulist(text) == expected


# 두 번째 시험 노드의 실제 `nvidia-smi topo -m`(GPU 가 RNIC 과 다른 소켓에 있다)
TOPO_M_RECORDED = ("\t\x1b[4mGPU0\tNIC0\tNIC1\tCPU Affinity\tNUMA Affinity\tGPU NUMA ID\x1b[0m\n"
                   "GPU0\t X \tSYS\tSYS\t32-63,96-127\t1\t\tN/A\n"
                   "NIC0\tSYS\t X \tPIX\t\t\t\t\nNIC1\tSYS\tPIX\t X \t\t\t\t\n\nLegend:\n\n  X    = Self\n"
                   "\nNIC Legend:\n\n  NIC0: mlx5_0\n  NIC1: mlx5_1\n\n")


def test_recorded_topo_m_with_gpu_and_nic_on_different_sockets():
    rel, nic = te.parse_topo_m(TOPO_M_RECORDED)
    assert rel[("GPU0", "NIC0")] == "SYS" and rel[("NIC0", "NIC1")] == "PIX"
    assert nic == {"NIC0": "mlx5_0", "NIC1": "mlx5_1"}
