# Copyright 2026 ACRYL Inc. and the JONATHAN GPUBASE Fabric contributors
# SPDX-License-Identifier: MPL-2.0
#
# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""lib_spine: 노드 내부(IIO·IMC·UPI)와 경계(RNIC)·패브릭(PFC)을 한 시간 창으로 묶는 수집기."""
import re

import pytest

from observability import lib_spine as ls
from observability import pcie_pathmon as pm

MIB = 1024 * 1024


@pytest.fixture
def node(sysfs):
    """GPU(stack 3) + RDMA NIC(stack 2), IMC 2개, UPI 1개, mlx5 카운터가 있는 소켓."""
    sysfs.iio_stack(3, die=0, root_bus="30")
    sysfs.endpoint("0000:31:00.0", "0000:30:02.0", cls="0x030200")
    sysfs.iio_stack(2, die=0, root_bus="16")
    sysfs.endpoint("0000:17:00.0", "0000:16:02.0", cls="0x020700")
    for u in ("uncore_imc_0", "uncore_imc_1", "uncore_upi_0"):
        sysfs.uncore(u)
    hw = sysfs.rdma("mlx5_0", {"out_of_buffer": 10, "np_cnp_sent": 2, "rx_write_requests": 100})
    return pm.discover_paths(), hw


def test_collect_row_puts_node_boundary_and_fabric_in_one_window(node, monkeypatch, perf_out):
    paths, hw = node
    monkeypatch.setattr(ls, "UPI_BYTES_PER_FLIT", 8.0)
    pause = iter([{"rx_prio3_pause": 1}, {"rx_prio3_pause": 4}])
    monkeypatch.setattr(ls, "ethtool_pause", lambda netdev: next(pause))
    seen = {}

    def fake_run_perf(events, interval):
        seen["events"] = events
        # perf 창 동안 RNIC 카운터가 늘어난다 → 전/후 스냅샷 차분이 이 창의 값이다
        (hw / "out_of_buffer").write_text("15\n")
        (hw / "rx_write_requests").write_text("1100\n")
        iio = "uncore_iio_free_running_2/bw_in_port{}/"
        out = perf_out((0, 2000, "MiB", iio.format(0)), (0, 1000, "MiB", iio.format(1)),
                       (0, 1e7, "", "uncore_imc_0/cas_count_read/"),
                       (0, 2.5, "MiB", "uncore_imc_1/cas_count_write/"),
                       (0, 1e8, "", "uncore_upi_0/event=0x02,umask=0x0f/"))
        return list(pm._parse_perf_csv(out)), False

    monkeypatch.setattr(ls, "_run_perf", fake_run_perf)
    row = ls.collect_row(paths, "mlx5_0", "eth0", 0.5, tag="victim")

    assert "uncore_imc_0/cas_count_read/" in seen["events"]
    assert "uncore_imc_1/cas_count_write/" in seen["events"]
    assert "uncore_upi_0/event=0x02,umask=0x0f/" in seen["events"]
    assert re.fullmatch(r"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d\.\d{3}", row["ts"])
    assert row["tag"] == "victim" and row["_perf_denied"] == 0
    # NIC 수신: IIO bw_in, 스택의 포트 합
    assert row["pcie.NIC-IB.0000:17:00.0.in"] == round(3000 * MIB / 1e9 / 0.5, 3)
    assert row["pcie.GPU/VGA.0000:31:00.0.in"] == 0.0
    # 메모리: CAS 횟수 × 64B, 또는 perf 가 MiB 로 준 값
    assert row["mem.read"] == round(1e7 * 64 / 1e9 / 0.5, 3)
    assert row["mem.write"] == round(2.5 * MIB / 1e9 / 0.5, 3)
    assert row["upi.tx"] == round(1e8 * 8.0 / 1e9 / 0.5, 3)
    # 경계·패브릭: perf 창 전후 차분
    assert row["mlx.out_of_buffer"] == 5
    assert row["mlx.rx_write_requests"] == 1000
    assert row["mlx.np_cnp_sent"] == 0
    assert row["pfc.rx_prio3_pause"] == 3


def test_collect_row_keeps_sockets_apart_per_direction(sysfs, monkeypatch, perf_out):
    """같은 stack 번호(3)가 두 소켓에 있다. 소켓0 에는 bw_in 행만, 소켓1 에는 bw_out 행만 있을 때
    소켓0 장치의 out 에 소켓1 값이 들어가면 안 된다(pcie_pathmon.sample_get 과 같은 결과)."""
    sysfs.iio_stack(3, die=0, root_bus="30")
    sysfs.iio_stack(3, die=1, root_bus="c9")
    sysfs.endpoint("0000:31:00.0", "0000:30:02.0", cls="0x030200", numa=0)
    sysfs.endpoint("0000:ca:00.0", "0000:c9:02.0", cls="0x030200", numa=1)
    paths = pm.discover_paths()
    out = perf_out((0, 100, "MiB", "uncore_iio_free_running_3/bw_in_port2/"),
                   (1, 7, "MiB", "uncore_iio_free_running_3/bw_out_port2/"))
    monkeypatch.setattr(ls, "_run_perf", lambda events, interval: (list(pm._parse_perf_csv(out)), False))
    row = ls.collect_row(paths, "", "", 0.5)

    assert row["pcie.GPU/VGA.0000:31:00.0.in"] == round(100 * MIB / 1e9 / 0.5, 3)
    assert row["pcie.GPU/VGA.0000:31:00.0.out"] == 0.0
    assert row["pcie.GPU/VGA.0000:ca:00.0.in"] == 0.0
    assert row["pcie.GPU/VGA.0000:ca:00.0.out"] == round(7 * MIB / 1e9 / 0.5, 3)
    sample = pm.parse_iio_sample(out, 0.5)
    for p in paths:
        s = pm.sample_get(sample, p)
        assert row[f"pcie.{p['label']}.{p['bdf']}.in"] == round(s["in"], 3)
        assert row[f"pcie.{p['label']}.{p['bdf']}.out"] == round(s["out"], 3)


def test_collect_row_flags_denied_perf(node, monkeypatch):
    paths, _ = node
    monkeypatch.setattr(ls, "_run_perf", lambda events, interval: ([], True))
    row = ls.collect_row(paths, "", "", 0.2)
    assert row["_perf_denied"] == 1
    assert not any(k.startswith(("mlx.", "pfc.")) for k in row)


def test_mlx5_snapshot_reads_known_numeric_counters(sysfs):
    sysfs.rdma("mlx5_1", {"out_of_buffer": 7, "rx_discards": "n/a", "vendor_only": 3})
    assert ls.mlx5_snapshot("mlx5_1") == {"out_of_buffer": 7}
    assert ls.mlx5_snapshot("") == {}


def test_parse_pause_keeps_pause_counters_only():
    text = ("NIC statistics:\n"
            "     rx_packets: 100\n"
            "     rx_pause_ctrl_phy: 12\n"
            "     tx_pause_ctrl_phy: 3\n"
            "     rx_prio3_pause: 7\n"
            "     rx_prio3_pause_duration: 1500\n")
    assert ls.parse_pause(text) == {"rx_pause_ctrl_phy": 12, "tx_pause_ctrl_phy": 3,
                                    "rx_prio3_pause": 7, "rx_prio3_pause_duration": 1500}


def test_uncore_instances_are_read_from_sysfs(sysfs):
    for u in ("uncore_imc_0", "uncore_imc_3", "uncore_imc_free_running_0", "uncore_upi_1"):
        sysfs.uncore(u)
    assert ls._uncore_ns("uncore_imc") == [0, 3]
    assert ls._uncore_ns("uncore_upi") == [1]
