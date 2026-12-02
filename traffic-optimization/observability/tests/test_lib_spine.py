# Copyright 2026 ACRYL Inc. and the JONATHAN GPUBASE Fabric contributors
# SPDX-License-Identifier: MPL-2.0
#
# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""lib_spine: 노드 내부(IIO·IMC·UPI)와 경계(RNIC)·패브릭(PFC)을 한 시간 창으로 묶는 수집기."""
import csv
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


def test_counter_columns_keep_a_fixed_order(node, monkeypatch):
    """mlx.* 는 MLX5_COUNTERS 순서, pfc.* 는 ethtool 출력 순서로 나온다. 실행마다 순서가 바뀌면
    이미 있는 CSV 에 덧붙일 때 헤더와 값이 어긋난다."""
    paths, hw = node
    for c in ls.MLX5_COUNTERS:
        (hw / c).write_text("1\n")
    pause = [f"rx_prio{i}_pause" for i in range(8)] + ["rx_pause_ctrl_phy", "tx_pause_ctrl_phy"]
    monkeypatch.setattr(ls, "ethtool_pause", lambda netdev: {n: 0 for n in pause})
    monkeypatch.setattr(ls, "_run_perf", lambda events, interval: ([], False))
    row = ls.collect_row(paths, "mlx5_0", "eth0", 0.2)
    assert [k for k in row if k.startswith("mlx.")] == [f"mlx.{c}" for c in ls.MLX5_COUNTERS]
    assert [k for k in row if k.startswith("pfc.")] == [f"pfc.{n}" for n in pause]


def test_counter_seen_only_after_the_window_is_appended_last():
    assert ls._ordered_union({"b": 1, "a": 2}, {"c": 3, "a": 4}) == ["b", "a", "c"]


def test_append_follows_the_header_of_an_existing_csv(node, monkeypatch, tmp_path, capsys):
    """이미 있는 CSV 에 덧붙일 때는 그 파일의 헤더 순서로 쓰고, 헤더에 없는 열은 알리고 버린다."""
    paths, hw = node
    out = tmp_path / "spine.csv"
    out.write_text("ts,tag,pfc.b,mlx.np_cnp_sent,pfc.a,mlx.out_of_buffer,mem.read\n"
                   "2026-08-05T12:00:00.000,old,0,0,0,0,0.0\n")
    pause = iter([{"a": 1, "b": 10, "c": 0}, {"a": 2, "b": 30, "c": 0}])
    monkeypatch.setattr(ls, "ethtool_pause", lambda netdev: next(pause))

    def fake_run_perf(events, interval):
        (hw / "out_of_buffer").write_text("15\n")
        return [], False

    monkeypatch.setattr(ls, "_run_perf", fake_run_perf)
    monkeypatch.setattr("sys.argv", ["lib_spine", "--once", "--csv", str(out), "--dev", "mlx5_0",
                                     "--netdev", "eth0", "--tag", "new"])
    ls.main()

    assert out.read_text().count("ts,tag") == 1          # 헤더를 다시 쓰지 않는다
    old, new = list(csv.DictReader(out.open()))
    assert old["tag"] == "old" and new["tag"] == "new"
    assert (new["mlx.out_of_buffer"], new["mlx.np_cnp_sent"]) == ("5", "0")
    assert (new["pfc.a"], new["pfc.b"]) == ("1", "20")
    assert new["mem.read"] == "0.0"
    err = capsys.readouterr().err
    assert "pfc.c" in err and "mlx.rx_write_requests" in err


def test_collect_row_applies_the_iio_scale_correction(node, sysfs, monkeypatch, perf_out):
    """lib_spine 과 pcie_pathmon 은 같은 환산을 쓴다. 보정이 없으면 수신 경로 사용률이 1/8 로 보인다."""
    paths, _ = node
    sysfs.cpu(0x6A)                                           # Ice Lake-SP, fixture 의 scale 은 4바이트
    out = perf_out((0, 2699, "MiB", "uncore_iio_free_running_2/bw_in_port0/"))
    monkeypatch.setattr(ls, "_run_perf", lambda events, interval: (list(pm._parse_perf_csv(out)), False))
    row = ls.collect_row(paths, "", "", 1.0)
    assert row["pcie.NIC-IB.0000:17:00.0.in"] == round(8 * 2699 * MIB / 1e9, 3)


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


def test_default_rdma_device_is_the_one_with_an_active_port(sysfs):
    """장치 이름을 가정하지 않는다. 포트가 ACTIVE 인 장치와 그 장치의 인터페이스를 고른다."""
    sysfs.rdma("mlx5_0", {}, state="1: DOWN", netdev="ens1f0np0")
    sysfs.rdma("mlx5_1", {}, state="4: ACTIVE", netdev="ens1f1np1")
    assert ls.default_rdma_dev() == "mlx5_1"
    assert ls.default_netdev("mlx5_1") == "ens1f1np1"
    assert ls.resolve_rdma() == ("mlx5_1", "ens1f1np1")


def test_default_rdma_device_falls_back_to_the_first_name(sysfs):
    sysfs.rdma("rocep23s0f1", {}, state="1: DOWN")
    sysfs.rdma("rocep23s0f0", {}, state="1: DOWN")
    assert ls.resolve_rdma() == ("rocep23s0f0", "")     # 인터페이스가 없으면 pause 는 읽지 않는다


def test_rdma_device_can_be_given_or_turned_off(sysfs, monkeypatch):
    assert ls.resolve_rdma() == ("", "")                # RDMA 장치가 없는 노드
    sysfs.rdma("mlx5_0", {}, netdev="ens1f0np0")
    assert ls.resolve_rdma("", None) == ("", "")        # 빈 문자열 = 읽지 않는다
    assert ls.resolve_rdma("mlx5_3", "eth7") == ("mlx5_3", "eth7")
    assert ls.resolve_rdma(None, "bond0") == ("mlx5_0", "bond0")
    monkeypatch.setattr(ls, "SYS_IB", str(sysfs.root / "no-such-dir"))
    assert ls.resolve_rdma() == ("", "")                # /sys/class/infiniband 자체가 없는 노드


def test_main_reads_the_detected_rdma_device_by_default(node, sysfs, monkeypatch, capsys):
    paths, hw = node
    sysfs.rdma("mlx5_0", {}, netdev="ens1f0np0")
    seen = {}
    monkeypatch.setattr(ls, "ethtool_pause", lambda netdev: seen.setdefault("netdev", netdev) and {})
    monkeypatch.setattr(ls, "_run_perf", lambda events, interval: ([], False))
    monkeypatch.delenv("GPUBASE_FABRIC_IB_DEV", raising=False)
    monkeypatch.delenv("GPUBASE_FABRIC_NETDEV", raising=False)
    monkeypatch.setattr("sys.argv", ["lib_spine", "--once"])
    ls.main()
    out, err = capsys.readouterr()
    assert "mlx.out_of_buffer=0" in out
    assert seen["netdev"] == "ens1f0np0"
    assert "mlx5_0 / ens1f0np0" in err


def test_defaults_come_from_gpubase_fabric_environment_variables(node, sysfs, monkeypatch, capsys):
    paths, hw = node
    sysfs.rdma("mlx5_7", {"out_of_buffer": 3}, port=2)
    seen = {}
    monkeypatch.setattr(ls, "ethtool_pause", lambda netdev: seen.setdefault("netdev", netdev) and {})

    def fake_run_perf(events, interval):
        seen["interval"] = interval
        return [], False

    monkeypatch.setattr(ls, "_run_perf", fake_run_perf)
    monkeypatch.setenv("GPUBASE_FABRIC_IB_DEV", "mlx5_7")
    monkeypatch.setenv("GPUBASE_FABRIC_IB_PORT", "2")
    monkeypatch.setenv("GPUBASE_FABRIC_NETDEV", "bond0")
    monkeypatch.setenv("GPUBASE_FABRIC_INTERVAL", "0.05")
    monkeypatch.setattr("sys.argv", ["lib_spine", "--once"])
    ls.main()
    out = capsys.readouterr().out
    # mlx5_7 의 2번 포트에는 out_of_buffer 만 있다(node 의 mlx5_0 1번 포트와 다르다)
    assert "mlx.out_of_buffer=0" in out and "mlx.np_cnp_sent" not in out
    assert seen == {"netdev": "bond0", "interval": 0.05}


def test_main_stops_instead_of_recording_zeros_when_perf_fails(node, monkeypatch, tmp_path, capsys):
    """perf 가 멈추거나 실패하면 0 으로 채운 행을 쓰며 계속하지 않는다."""
    def stuck(events, interval, per_socket=True):
        raise RuntimeError("perf stat 이 10.2초 안에 끝나지 않아 중단한다")

    monkeypatch.setattr(ls, "_perf_stat", stuck)
    monkeypatch.setattr(ls, "ethtool_pause", lambda netdev: {})
    out = tmp_path / "spine.csv"
    monkeypatch.setattr("sys.argv", ["lib_spine", "--once", "--dev", "", "--csv", str(out)])
    with pytest.raises(SystemExit) as e:
        ls.main()
    assert e.value.code == 2
    assert "끝나지 않아" in capsys.readouterr().err
    assert out.read_text() == ""


def test_ethtool_pause_gives_up_instead_of_blocking(monkeypatch):
    def stuck(cmd, **kw):
        raise ls.subprocess.TimeoutExpired(cmd, kw["timeout"])

    monkeypatch.setattr(ls.subprocess, "run", stuck)
    with pytest.raises(RuntimeError, match="ethtool -S ens1f0np0"):
        ls.ethtool_pause("ens1f0np0")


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
