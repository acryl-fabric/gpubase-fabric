# Copyright 2026 ACRYL Inc. and the JONATHAN GPUBASE Fabric contributors
# SPDX-License-Identifier: MPL-2.0
#
# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""link 채널: NVMe 블록 통계(바이트·요청·큐 깊이)와 netdev 바이트. 가짜 sysfs 로만."""
import pytest

from observability import topology as tp
from observability.channels.link import LinkChannel
from observability.hostenv import HostEnv

from channel_util import StepClock, two_reads
from fakehost import dev_node


@pytest.fixture
def node(tmp_path):
    h = dev_node(tmp_path)
    h.block_stat("nvme0n1", read_sectors=1000, write_sectors=0)
    h.netdev_stats("ens9f0np0", rx=0, tx=0)
    h.netdev_stats("ens9f1np1", rx=0, tx=0)
    env = HostEnv(root=h.root)
    return h, env, tp.build(env)


def test_probe_makes_fields_with_scope_direction_and_topology_reference(node):
    h, env, topo = node
    ch = LinkChannel()
    fields, avail = ch.probe(env, topo, "always")
    f = {(x.target, x.metric): x for x in fields}
    nv = f[("0000:98:00.0", "read")]
    assert (nv.scope, nv.direction, nv.topo_ref, nv.unit, nv.verified) == \
        ("block_payload", "to_host", "link:0000:98:00", "GBps", "measured")
    rx = f[("netdev:ens9f0np0", "rx")]
    assert (rx.scope, rx.direction, rx.topo_ref) == ("netdev_frames", "to_host", "link:0000:17:00")
    assert {a.status for a in avail if not a.target.endswith("/temperature")} == {"ok"}


def test_rates_from_two_reads(node):
    h, env, topo = node
    ch = LinkChannel()
    fields, _ = ch.probe(env, topo, "always")

    def traffic():
        h.block_stat("nvme0n1", read_sectors=1000 + 2_000_000, write_sectors=10)      # 1.024 GB 읽기
        h.netdev_stats("ens9f0np0", rx=3_000_000_000, tx=1_000_000_000)
    v, fail = two_reads(ch, fields, env, "link", StepClock(), traffic, seconds=2.0)
    assert v["0000:98:00.0|read"] == pytest.approx(2_000_000 * 512 / 1e9 / 2)
    assert v["0000:98:00.0|write"] == pytest.approx(10 * 512 / 1e9 / 2)
    assert v["netdev:ens9f0np0|rx"] == pytest.approx(1.5) and v["netdev:ens9f0np0|tx"] == pytest.approx(0.5)
    assert v["netdev:ens9f1np1|rx"] == 0 and not fail


def test_missing_statistics_are_unsupported_at_start(tmp_path):
    h = dev_node(tmp_path)          # 블록·netdev 통계 파일이 없다
    env = HostEnv(root=h.root)
    fields, avail = LinkChannel().probe(env, tp.build(env), "always")
    assert fields == []
    assert {(a.target, a.status) for a in avail} == {("0000:98:00.0", "unsupported"),
                                                     ("0000:98:00.0/temperature", "unsupported"),
                                                     ("netdev:ens9f0np0", "unsupported"),
                                                     ("netdev:ens9f1np1", "unsupported")}


def test_a_device_that_disappears_is_empty_with_a_reason(node):
    h, env, topo = node
    ch = LinkChannel()
    fields, _ = ch.probe(env, topo, "always")

    def gone():
        (h.sys / "class" / "net" / "ens9f1np1" / "statistics" / "rx_bytes").unlink()
    v, fail = two_reads(ch, fields, env, "link", StepClock(), gone)
    assert v["netdev:ens9f1np1|rx"] is None and v["netdev:ens9f1np1|tx"] == 0
    assert fail == {"netdev:ens9f1np1": "error"}


def test_multipath_hidden_paths_are_not_counted_twice():
    from observability.channels.link import _namespaces
    assert _namespaces(["nvme0c0n1", "nvme0n1"]) == ["nvme0n1"]
    assert _namespaces(["nvme0c0n1"]) == ["nvme0c0n1"]


def test_down_interfaces_get_no_columns(node):
    h, env, topo = node
    (h.sys / "class" / "net" / "ens9f1np1" / "operstate").write_text("down\n")
    fields, avail = LinkChannel().probe(env, topo, "always")
    assert not any(f.target == "netdev:ens9f1np1" for f in fields)
    assert ("netdev:ens9f1np1", "disabled") in {(a.target, a.status) for a in avail}


def test_nvme_requests_and_queue_depth_give_latency_by_littles_law(node):
    h, env, topo = node
    ch = LinkChannel()
    fields, _ = ch.probe(env, topo, "always")
    f = {x.metric: x for x in fields if x.target == "0000:98:00.0"}
    assert (f["read_qdepth"].unit, f["read_qdepth"].scope, f["read_iops"].unit) == ("reqs", "block_requests", "per_s")

    def io():            # 2초 동안 읽기 20000개(각 0.8 ms → 처리 시간 합 16000 ms), 쓰기 없음
        h.block_stat("nvme0n1", read_sectors=1000, reads=10 + 20000, read_ms=5 + 16000)
    v, fail = two_reads(ch, fields, env, "link", StepClock(), io, seconds=2.0)
    assert v["0000:98:00.0|read_iops"] == pytest.approx(10000) and v["0000:98:00.0|read_qdepth"] == pytest.approx(8.0)
    assert v["0000:98:00.0|read_qdepth"] / v["0000:98:00.0|read_iops"] * 1000 == pytest.approx(0.8)
    assert v["0000:98:00.0|write_iops"] == 0 and v["0000:98:00.0|write_qdepth"] == 0 and not fail


def test_processing_time_that_wraps_at_32_bits_is_unwrapped(node):
    h, env, topo = node
    h.block_stat("nvme0n1", reads=100, read_ms=2**32 - 1000)
    ch = LinkChannel()
    fields, _ = ch.probe(env, topo, "always")

    def wrap():          # 1초 동안 요청 1000개, 처리 시간 3000 ms → 커널 값은 2^32 을 넘어 2000 으로 감긴다
        h.block_stat("nvme0n1", reads=1100, read_ms=2000)
    v, fail = two_reads(ch, fields, env, "link", StepClock(), wrap)
    assert v["0000:98:00.0|read_qdepth"] == pytest.approx(3.0) and not fail



def test_nvme_temperature_is_read_every_5_seconds_with_its_warning_limit(node):
    """NVMe 온도: 컨트롤러 hwmon temp1(밀리 °C → °C), 경고 온도는 dims.limit, 두 모드 모두 5초 묶음."""
    h, env, topo = node
    h.nvme_hwmon("0000:98:00.0", milli_c=41850)
    ch = LinkChannel()
    fields, avail = ch.probe(env, topo, "profile")
    t = next(f for f in fields if f.metric == "temperature")
    assert (t.group, t.target, t.unit, t.kind, t.calc, t.dims) == \
        ("nvme_temp", "0000:98:00.0", "degC", "gauge", "state", {"limit": 85.85})
    assert ch.groups("always")["nvme_temp"] == ch.groups("profile")["nvme_temp"] == 5000
    assert not any(a.target.endswith("/temperature") for a in avail)

    def hotter():
        h.nvme_hwmon("0000:98:00.0", milli_c=72850)
    v, fail = two_reads(ch, fields, env, "nvme_temp", StepClock(), hotter)
    assert v["0000:98:00.0|temperature"] == pytest.approx(72.85) and not fail
