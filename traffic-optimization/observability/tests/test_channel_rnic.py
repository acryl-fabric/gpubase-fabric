# Copyright 2026 ACRYL Inc. and the JONATHAN GPUBASE Fabric contributors
# SPDX-License-Identifier: MPL-2.0
#
# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""rnic 채널: IB 표준 카운터(×4 바이트), mlx5 hw_counters 대응표, 프로파일의 원본 항목, 포화."""
import pytest

from observability import topology as tp
from observability.channels.rnic import SATURATED, RnicChannel
from observability.hostenv import HostEnv

from channel_util import StepClock, two_reads
from fakehost import dev_node

STD = {"port_rcv_data": 0, "port_xmit_data": 0, "port_rcv_packets": 0, "port_xmit_packets": 0}
# 개발 노드 mlx5_0 의 hw_counters 이름 일부
HW = {"np_cnp_sent": 0, "rp_cnp_handled": 0, "np_ecn_marked_roce_packets": 0, "out_of_buffer": 0,
      "local_ack_timeout_err": 0, "rx_write_requests": 0, "roce_adp_retrans": 0, "lifespan": 10}


@pytest.fixture
def node(tmp_path):
    h = dev_node(tmp_path)
    h.ib_counters("mlx5_0", counters=STD, hw=HW)
    h.ib_counters("mlx5_1", counters=STD)
    env = HostEnv(root=h.root)
    return h, env, tp.build(env)


def test_always_mode_reads_standard_and_mapped_counters_only(node):
    h, env, topo = node
    fields, avail = RnicChannel().probe(env, topo, "always")
    m = {(f.target, f.metric): f for f in fields}
    assert ("rdma:mlx5_0/1", "cnp_sent") in m and ("rdma:mlx5_0/1", "rx_no_buffer") in m
    assert not any(k[1].startswith("hw.") for k in m)
    rx = m[("rdma:mlx5_0/1", "rx")]
    assert (rx.scale, rx.scope, rx.direction, rx.verified, rx.topo_ref) == \
        (4 / 1e9, "rdma_port_data", "to_host", "unverified", "link:0000:17:00")
    assert m[("rdma:mlx5_0/1", "cnp_sent")].dims["meaning"].startswith("수신 측")
    assert {(a.target, a.status) for a in avail} == {("rdma:mlx5_0/1", "ok"), ("rdma:mlx5_1/1", "ok")}


def test_profile_mode_adds_unmapped_hw_counters_as_unverified(node):
    h, env, topo = node
    fields, _ = RnicChannel().probe(env, topo, "profile")
    raw = {f.metric: f for f in fields if f.metric.startswith("hw.")}
    assert set(raw) == {"hw.roce_adp_retrans"}          # lifespan 은 카운터가 아니다(캐시 시간)
    assert {f.group for f in raw.values()} == {"rnic_raw"}              # 1초 묶음으로 따로 읽는다
    assert {f.verified for f in raw.values()} == {"unverified"}
    assert raw["hw.roce_adp_retrans"].dims == {"cache_ms": 10}
    assert next(f for f in fields if f.metric == "cnp_sent").dims["cache_ms"] == 10


def test_data_counter_is_four_byte_words(node):
    h, env, topo = node
    ch = RnicChannel()
    fields, _ = ch.probe(env, topo, "always")

    def traffic():
        h.ib_counters("mlx5_0", counters=dict(STD, port_rcv_data=250_000_000, port_rcv_packets=1000),
                      hw=dict(HW, np_cnp_sent=7))
    v, fail = two_reads(ch, fields, env, "rnic", StepClock(), traffic)
    assert v["rdma:mlx5_0/1|rx"] == pytest.approx(1.0)         # 250M × 4 B = 1 GB / 1 s
    assert v["rdma:mlx5_0/1|rx_packets"] == 1000 and v["rdma:mlx5_0/1|cnp_sent"] == 7
    assert not fail


def test_saturated_standard_counter_is_empty(node):
    h, env, topo = node
    ch = RnicChannel()
    fields, _ = ch.probe(env, topo, "always")
    v, fail = two_reads(ch, fields, env, "rnic", StepClock(),
                        lambda: h.ib_counters("mlx5_1", counters=dict(STD, port_xmit_data=SATURATED)))
    assert v["rdma:mlx5_1/1|tx"] is None and fail == {"rdma:mlx5_1/1": "error"}


def test_other_drivers_get_no_mapped_names(tmp_path):
    h = dev_node(tmp_path)
    h.ib_counters("mlx5_0", counters=STD, hw=HW)
    env = HostEnv(root=h.root)
    topo = tp.build(env)
    for d in topo["devices"]:
        d["driver"] = "irdma"
    fields, _ = RnicChannel().probe(env, topo, "always")
    assert {f.metric for f in fields if f.target == "rdma:mlx5_0/1"} == {"rx", "tx", "rx_packets", "tx_packets"}


def test_inactive_port_is_disabled_not_read(tmp_path):
    h = dev_node(tmp_path)
    h.ib_counters("mlx5_0", counters=STD)
    h.ib_counters("mlx5_1", counters=STD)
    (h.sys / "class" / "infiniband" / "mlx5_1" / "ports" / "1" / "state").write_text("1: DOWN\n")
    env = HostEnv(root=h.root)
    fields, avail = RnicChannel().probe(env, tp.build(env), "always")
    assert {f.target for f in fields} == {"rdma:mlx5_0/1"}
    assert ("rdma:mlx5_1/1", "disabled") in {(a.target, a.status) for a in avail}
