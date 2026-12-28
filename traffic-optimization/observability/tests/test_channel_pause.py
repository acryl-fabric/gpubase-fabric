# Copyright 2026 ACRYL Inc. and the JONATHAN GPUBASE Fabric contributors
# SPDX-License-Identifier: MPL-2.0
#
# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""pause 채널: 드라이버별 이름표, 두 모드의 물리 포트 바이트, 틱 공통 마감."""
import threading

import pytest

from observability import topology as tp
from observability.channels.pause import PauseChannel, classify
from observability.hostenv import HostEnv

from channel_util import StepClock, two_reads
from fakehost import dev_node

# 개발 노드 ConnectX-6 의 실제 `ethtool -S` 이름 일부(전역 pause 를 쓰는 포트)
MLX5 = {"rx_bytes": 0, "rx_bytes_phy": 0, "tx_bytes_phy": 0, "rx_pause_ctrl_phy": 0, "tx_pause_ctrl_phy": 0,
        "rx_global_pause": 0, "rx_global_pause_duration": 0, "tx_global_pause": 0, "tx_global_pause_duration": 0,
        "rx_global_pause_transition": 0, "tx_pause_storm_warning_events": 0, "tx_pause_storm_error_events": 0,
        "rx_64_bytes_phy": 0,
        # PCIe·수신 버퍼 정체(두 시험 노드에서 이름 확인, 12/3)
        "outbound_pci_stalled_rd": 0, "outbound_pci_stalled_wr": 0, "outbound_pci_stalled_rd_events": 0,
        "outbound_pci_stalled_wr_events": 0, "rx_buffer_passed_thres_phy": 0, "rx_discards_phy": 0, "tx_discards_phy": 0,
        "rx_out_of_buffer": 0, "rx_pci_signal_integrity": 0}


@pytest.mark.parametrize("driver,name,expected", [
    ("mlx5_core", "rx_pause_ctrl_phy", ("rx_pause_frames_all", {"direction": "rx", "priority": "all", "measure": "frames"})),
    ("mlx5_core", "tx_global_pause", ("tx_global_pause_frames", {"direction": "tx", "priority": "global", "measure": "frames"})),
    ("mlx5_core", "rx_prio3_pause", ("rx_prio3_pause_frames", {"direction": "rx", "priority": "3", "measure": "frames"})),
    ("mlx5_core", "rx_prio3_pause_transition",
     ("rx_prio3_pause_transitions", {"direction": "rx", "priority": "3", "measure": "transitions"})),
    ("mlx5_core", "tx_pause_storm_error_events",
     ("tx_pause_storm_error_events", {"direction": "tx", "priority": "all", "measure": "events"})),
    ("ixgbe", "tx_pb_3_pxoff",
     ("tx_prio3_pxoff_frames", {"direction": "tx", "priority": "3", "measure": "frames", "xon_xoff": "xoff"})),
    ("igc", "rx_flow_control_xon",
     ("rx_global_xon_frames", {"direction": "rx", "priority": "global", "measure": "frames", "xon_xoff": "xon"})),
])
def test_classify_normalizes_driver_names(driver, name, expected):
    metric, dims, _ = classify(driver, name)
    assert (metric, dims) == expected


@pytest.mark.parametrize("driver,name", [("mlx5_core", "rx_global_pause_duration"), ("mlx5_core", "rx_prio3_pause_duration"),
                                         ("mlx5_core", "rx_64_bytes_phy"), ("ixgbe", "rx_global_pause"), ("bnxt_en", "rx_pause_frames")])
def test_durations_other_counters_and_unknown_drivers_are_left_out(driver, name):
    assert classify(driver, name) is None          # 지속시간은 프레임 수 표가 아니라 멈춘 시간 표가 맡는다


def test_pause_durations_become_the_share_of_time_paused():
    from observability.channels.pause import classify_pause_time
    assert classify_pause_time("mlx5_core", "rx_global_pause_duration") == \
        ("rx_global_pause_time", {"direction": "rx", "priority": "global", "measure": "time"})
    assert classify_pause_time("mlx5_core", "tx_prio3_pause_duration")[0] == "tx_prio3_pause_time"
    assert classify_pause_time("ixgbe", "rx_global_pause_duration") is None
    assert classify_pause_time("mlx5_core", "rx_global_pause") is None


def fake_ethtool(stats_by_if, block=None):
    def read(ifname):
        if block and ifname in block:
            block[ifname].wait(5)
        if ifname not in stats_by_if:
            return "missing", {}
        return "ok", dict(stats_by_if[ifname])
    return read


@pytest.fixture
def node(tmp_path):
    h = dev_node(tmp_path)
    stats = {"ens9f0np0": dict(MLX5), "ens9f1np1": dict(MLX5)}
    return h, stats


def env_of(h, stats, block=None):
    return HostEnv(root=h.root, ethtool=fake_ethtool(stats, block))


def test_both_modes_have_pause_counters_and_phy_bytes(node):
    h, stats = node
    env = env_of(h, stats)
    topo = tp.build(env)
    always, avail = PauseChannel().probe(env, topo, "always")
    metrics = {f.metric for f in always if f.target == "netdev:ens9f0np0" and f.channel == "pause"
               and f.scope != "nic_pcie_rx_buffer"}
    assert metrics == {"rx_pause_frames_all", "tx_pause_frames_all", "rx_global_pause_frames", "tx_global_pause_frames",
                       "rx_global_pause_transitions", "tx_pause_storm_warning_events", "tx_pause_storm_error_events",
                       "rx_global_pause_time", "tx_global_pause_time"}
    assert {a.status for a in avail} == {"ok"}
    for mode in ("always", "profile"):
        fields, _ = PauseChannel().probe(env, topo, mode)
        phy = [f for f in fields if f.channel == "link"]
        assert {(f.metric, f.scope, f.direction) for f in phy if f.target == "netdev:ens9f0np0"} == \
            {("rx_phy", "phy_port_frames", "to_host"), ("tx_phy", "phy_port_frames", "from_host")}
    assert PauseChannel().groups("always") == {"ethtool": 1000}       # 정체 게이지가 최근 1초 값


def test_increments_between_reads(node):
    h, stats = node
    env = env_of(h, stats)
    ch = PauseChannel()
    fields, _ = ch.probe(env, tp.build(env), "profile")

    def traffic():                                    # 2초 동안 pause 12개, 멈춘 시간 합 200 µs(= 0.01%)
        stats["ens9f0np0"].update(rx_global_pause=12, rx_bytes_phy=2_000_000_000, rx_global_pause_duration=200)
    v, fail = two_reads(ch, fields, env, "ethtool", StepClock(), traffic, seconds=2.0)
    assert v["netdev:ens9f0np0|rx_global_pause_frames"] == 12
    assert v["netdev:ens9f0np0|rx_phy"] == pytest.approx(1.0)
    assert v["netdev:ens9f0np0|rx_global_pause_time"] == pytest.approx(0.01)
    assert v["netdev:ens9f0np0|tx_global_pause_time"] == 0
    assert v["netdev:ens9f1np1|rx_global_pause_frames"] == 0 and not fail


def test_bytes_per_priority_are_port_rates_by_direction(node):
    # 응용마다 트래픽 클래스(DSCP → 우선순위)를 달면 NIC 가 우선순위별로 센다(응용별 대역)
    h, stats = node
    for p in range(8):
        stats["ens9f0np0"].update({f"rx_prio{p}_bytes": 0, f"tx_prio{p}_bytes": 0, f"tx_prio{p}_packets": 0})
    env = env_of(h, stats)
    ch = PauseChannel()
    fields, _ = ch.probe(env, tp.build(env), "always")
    prio = [f for f in fields if f.target == "netdev:ens9f0np0" and f.scope == "phy_port_priority"]
    assert len(prio) == 16 and {f.channel for f in prio} == {"link"} and {f.unit for f in prio} == {"GBps"}
    t1 = next(f for f in prio if f.metric == "tx_prio1")
    assert (t1.direction, t1.dims) == ("from_host", {"priority": "1"})
    assert next(f for f in prio if f.metric == "rx_prio0").direction == "to_host"
    assert not any("packets" in f.metric for f in fields)

    def traffic():                                    # 2초 동안 우선순위 1 에 4 GB, 2 에 1 GB 송신
        stats["ens9f0np0"].update(tx_prio1_bytes=4_000_000_000, tx_prio2_bytes=1_000_000_000)
    v, fail = two_reads(ch, fields, env, "ethtool", StepClock(), traffic, seconds=2.0)
    assert v["netdev:ens9f0np0|tx_prio1"] == pytest.approx(2.0)
    assert v["netdev:ens9f0np0|tx_prio2"] == pytest.approx(0.5)
    assert v["netdev:ens9f0np0|tx_prio0"] == 0 and not fail


def test_a_stuck_interface_times_out_and_is_skipped_until_it_returns(node):
    h, stats = node
    gate = threading.Event()
    gate.set()
    block = {"ens9f1np1": gate}
    env = env_of(h, stats, block)
    ch = PauseChannel(deadline_s=0.05)
    ch.probe(env, tp.build(env), "always")
    gate.clear()                                      # 이제부터 ens9f1np1 읽기가 멈춘다
    first = ch.read(env, "ethtool", StepClock())
    assert first.fail == {"netdev:ens9f1np1": "timeout"}
    assert "eth:ens9f0np0:rx_global_pause" in first.values
    second = ch.read(env, "ethtool", StepClock())
    assert second.fail == {"netdev:ens9f1np1": "timeout"} and ch.busy == {"ens9f1np1"}
    gate.set()                                        # 멈춘 읽기가 돌아온다
    for _ in range(100):
        if not ch.busy:
            break
        threading.Event().wait(0.01)
    third = ch.read(env, "ethtool", StepClock())
    assert third.fail == {} and "eth:ens9f1np1:rx_global_pause" in third.values


def test_unknown_driver_is_unsupported(node):
    h, stats = node
    env = env_of(h, stats)
    topo = tp.build(env)
    for d in topo["devices"]:
        d["driver"] = "bnxt_en"
    fields, avail = PauseChannel().probe(env, topo, "always")
    assert fields == [] and {a.status for a in avail} == {"unsupported"}


def test_ioctl_reader_reports_status_without_a_nic():
    """실제 NIC 이 없는 러너에서도 도는 부분만: 통계가 없는 루프백과 없는 인터페이스."""
    from observability.ethtool import read_stats
    assert read_stats("lo")[0] in ("unsupported", "ok")
    assert read_stats("nonexistent0") == ("missing", {})


def test_profile_reads_every_second_and_down_links_are_skipped(node):
    h, stats = node
    (h.sys / "class" / "net" / "ens9f1np1").mkdir(parents=True, exist_ok=True)
    (h.sys / "class" / "net" / "ens9f1np1" / "operstate").write_text("down\n")
    env = env_of(h, stats)
    ch = PauseChannel()
    fields, avail = ch.probe(env, tp.build(env), "profile")
    assert ch.groups("profile") == {"ethtool": 1000}
    assert {f.target for f in fields} == {"netdev:ens9f0np0"} and [n for n, _, _ in ch.nets] == ["ens9f0np0"]
    assert ("netdev:ens9f1np1", "disabled") in {(a.target, a.status) for a in avail}


def test_nic_pcie_stalls_are_levels_and_buffer_events_are_increments(node):
    h, stats = node
    env = env_of(h, stats)
    ch = PauseChannel()
    fields, _ = ch.probe(env, tp.build(env), "always")
    f = {x.metric: x for x in fields if x.target == "netdev:ens9f0np0"}
    assert (f["pcie_stalled_wr"].unit, f["pcie_stalled_wr"].kind, f["pcie_stalled_wr"].calc) == ("pct", "gauge", "state")
    assert (f["rx_buffer_over_85pct"].kind, f["rx_discards"].calc) == ("increment", "increment")
    assert "rx_out_of_buffer" not in {x.metric for x in fields}          # RDMA 수신 WQE 부족은 rnic 채널

    def stall():         # NIC 가 최근 1초의 37% 동안 PCIe 쓰기에서 막혔고, 버퍼 85% 를 3번 넘고 5개를 버렸다
        stats["ens9f0np0"].update(outbound_pci_stalled_wr=37, outbound_pci_stalled_wr_events=1,
                                  rx_buffer_passed_thres_phy=3, rx_discards_phy=5)
    v, fail = two_reads(ch, fields, env, "ethtool", StepClock(), stall, seconds=5.0)
    assert v["netdev:ens9f0np0|pcie_stalled_wr"] == 37 and v["netdev:ens9f0np0|pcie_stalled_rd"] == 0
    assert v["netdev:ens9f0np0|pcie_stalled_wr_events"] == 1 and v["netdev:ens9f0np0|rx_buffer_over_85pct"] == 3
    assert v["netdev:ens9f0np0|rx_discards"] == 5 and not fail

