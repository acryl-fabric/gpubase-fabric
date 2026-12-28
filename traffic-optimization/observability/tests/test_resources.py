# Copyright 2026 ACRYL Inc. and the JONATHAN GPUBASE Fabric contributors
# SPDX-License-Identifier: MPL-2.0
#
# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""열 → 물리 자원 행: 위치 묶음, NIC 두 행, 사양 출처, 대신 쓰는 열의 주석, 단위, 신호 계산."""
import json

import pytest

from observability.regrid import Index
from observability.resources import build, load_spec, numerator, signal_values
from observability.runin import RunIn
from runfab import F, T0, const, make_run, topology

GPU, NIC, NVME, ND = "0000:31:00.0", "0000:17:00.0", "0000:98:00.0", "netdev:ens9f0np0"
TOPO = topology(gpus=[(GPU, 31.5)], nics=[(NIC, ND, 25.0, "rdma:mlx5_0/1")], nvmes=[(NVME, 3.94)])


def fields(phy=True, psi_unit="pct"):
    fs = [F("gpu", "gpu", GPU, "pcie_to_host", "GBps", "rate", const(10.0), scope="pcie_tlp_with_headers"),
          F("gpu", "gpu", GPU, "pcie_from_host", "GBps", "rate", const(1.0), scope="pcie_tlp_with_headers"),
          F("gpu", "gpu_procs", GPU, "processes", "count", "gauge", const(1.0)),
          F("pause", "ethtool", ND, "rx_global_pause_time", "pct", "rate", const(0.0)),
          F("pause", "ethtool", ND, "tx_global_pause_time", "pct", "rate", const(0.0)),
          F("pause", "ethtool", ND, "pcie_stalled_rd", "pct", "gauge", lambda i, t: 5.0),
          F("pause", "ethtool", ND, "pcie_stalled_wr", "pct", "gauge", lambda i, t: 20.0 if i == 2 else 1.0),
          F("memory", "imc", "socket:0", "dram_read", "GBps", "rate", const(5.0)),
          F("memory", "imc", "socket:0", "dram_write", "GBps", "rate", const(2.0)),
          F("link", "link", NVME, "read", "GBps", "rate", const(1.0), scope="block_payload"),
          F("link", "link", NVME, "read_qdepth", "reqs", "rate", const(2.0)),
          F("link", "link", NVME, "read_iops", "per_s", "rate", lambda i, t: 0.0 if i == 1 else 4000.0),
          F("link", "nvme_temp", NVME, "temperature", "degC", "gauge", const(40.0)),
          F("kernel", "kernel", "node", "psi_cpu_some", psi_unit, "ratio", const(1.0)),
          F("link", "link", ND, "tx", "GBps", "rate", const(0.1), scope="netdev_frames"),
          F("link", "link", ND, "rx", "GBps", "rate", const(0.1), scope="netdev_frames")]
    if phy:
        fs += [F("link", "ethtool", ND, "tx_phy", "GBps", "rate", const(12.0), scope="phy_port_frames"),
               F("link", "ethtool", ND, "rx_phy", "GBps", "rate", const(0.5), scope="phy_port_frames")]
    return fs


def _build(tmp_path, spec=None, **kw):
    r = RunIn(make_run(str(tmp_path / "r"), fields(**kw), n=10, topo=TOPO))
    return r, build(r, spec)


def test_rows_locations_and_nic_split(tmp_path):
    r, (rows, unobs) = _build(tmp_path)
    by = {x.id: x for x in rows}
    assert set(by) == {f"n1/gpu_link:{GPU}/out", f"n1/gpu_link:{GPU}/in", f"n1/gpu_compute:{GPU}",
                       f"n1/nic_line:{ND}/tx", f"n1/nic_line:{ND}/rx", f"n1/nic_pcie:{ND}",
                       "n1/dram:socket:0", f"n1/nvme:{NVME}/read", "n1/cpu:task_set"}
    line, pcie = by[f"n1/nic_line:{ND}/tx"], by[f"n1/nic_pcie:{ND}"]
    assert line.location == "net" and pcie.location == "pcie"
    assert line.spec_GBps == 25.0 and line.scope == "phy_port_frames" and line.neighbors == (pcie.id,)
    assert pcie.cols == () and set(pcie.borrow) == {line.id, f"n1/nic_line:{ND}/rx"}
    assert [c["metric"] for c in line.signals[0].cols] == ["rx_global_pause_time"]   # TX 행 = 상대가 우리를 멈춤
    assert by[f"n1/gpu_compute:{GPU}"].pressure and not by[f"n1/gpu_compute:{GPU}"].additive
    assert by["n1/cpu:task_set"].pressure
    assert by[f"n1/gpu_link:{GPU}/out"].spec_GBps == 31.5
    assert by["n1/dram:socket:0"].spec_GBps is None and by["n1/dram:socket:0"].background
    assert ("소켓1 메모리", "IMC 열 없음(지원 안 되는 CPU 이거나 권한)") in unobs
    assert by[f"n1/nvme:{NVME}/read"].context and by[f"n1/nvme:{NVME}/read"].neighbors == (f"n1/nvme:{NVME}/write",)
    # 행 이름은 장치 이름(표시용), id 는 BDF 그대로
    assert (by[f"n1/gpu_link:{GPU}/out"].name, by[f"n1/gpu_compute:{GPU}"].name, by["n1/dram:socket:0"].name) == \
        ("GPU0 PCIe 링크 TX", "GPU0 연산 나눔", "소켓0 메모리")


def test_spec_file_and_node_check(tmp_path):
    p = tmp_path / "spec.json"
    p.write_text(json.dumps({"node": "n1", "resources": {"socket:0/dram": {"GBps": 42.7, "kind": "physical_upper_bound"},
                                                         f"nvme:{NVME}/read": {"GBps": 3.0, "kind": "rated"}}}))
    spec, note = load_spec(str(p), "n1")
    _, (rows, _) = _build(tmp_path, spec)
    by = {x.id: x for x in rows}
    assert by["n1/dram:socket:0"].spec_GBps == 42.7 and by["n1/dram:socket:0"].spec_source == "spec.json"
    assert by[f"n1/nvme:{NVME}/read"].rated_GBps == 3.0 and by[f"n1/nvme:{NVME}/read"].spec_GBps == 3.94
    assert note is None
    spec2, note2 = load_spec(str(p), "other")
    assert spec2 == {} and "달라" in note2
    assert load_spec(None, "n1") == ({}, None)


def test_netdev_bytes_stand_in_with_a_note(tmp_path):
    _, (rows, _) = _build(tmp_path, phy=False)
    line = next(x for x in rows if x.id == f"n1/nic_line:{ND}/tx")
    assert line.scope == "netdev_frames" and "RDMA" in line.notes[0]


def test_ratio_unit_threshold_is_scaled(tmp_path):
    _, (rows, _) = _build(tmp_path, psi_unit="ratio")
    cpu = next(x for x in rows if x.kind == "cpu")
    assert cpu.signals[0].minimum == pytest.approx(0.05)


def test_signal_values_latency_and_max(tmp_path):
    r, (rows, _) = _build(tmp_path)
    idx = Index(r)
    by = {x.id: x for x in rows}
    lat = signal_values(idx, by[f"n1/nvme:{NVME}/read"].signals[0], T0, T0 + 4000)
    assert lat[0] == pytest.approx(0.5) and lat[1] is None             # IOPS 0 → 정의 안 됨
    st = signal_values(idx, by[f"n1/nic_pcie:{ND}"].signals[0], T0, T0 + 4000)
    assert st == [5.0, 5.0, 20.0, 5.0]                                  # 읽기·쓰기 중 큰 쪽
    num = numerator(idx, by["n1/dram:socket:0"], T0, T0 + 2000)
    assert [c.value for c in num] == [7.0, 7.0]
    assert numerator(idx, by[f"n1/nic_pcie:{ND}"], T0, T0 + 2000) is None
