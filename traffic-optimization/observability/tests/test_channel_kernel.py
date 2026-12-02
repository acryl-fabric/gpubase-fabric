# Copyright 2026 ACRYL Inc. and the JONATHAN GPUBASE Fabric contributors
# SPDX-License-Identifier: MPL-2.0
#
# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""kernel 채널: PSI 비율, vmstat·numastat, IRQ 의 NUMA 별 횟수(공유 IRQ 제외), 링크 상태·AER."""
import pytest

from observability import topology as tp
from observability.channels.kernel import KernelChannel, parse_psi
from observability.hostenv import HostEnv

from channel_util import StepClock, two_reads
from fakehost import dev_node

CPUS = 128     # dev_node: NUMA 0 = 0-31,64-95, NUMA 1 = 32-63,96-127


def counts(**at):
    c = [0] * CPUS
    for cpu, v in at.items():
        c[int(cpu[1:])] = v
    return c


@pytest.fixture
def node(tmp_path):
    h = dev_node(tmp_path)
    for res in ("cpu", "memory", "io"):
        h.psi(res, 0, None if res == "cpu" else 0)
    h.vmstat(numa_hit=0, numa_miss=0, numa_foreign=0, numa_local=0, numa_other=0, pgmigrate_success=0, nr_free_pages=5)
    for n in (0, 1):
        h.numastat(n, numa_hit=0, numa_miss=0, numa_foreign=0, interleave_hit=0, local_node=0, other_node=0)
    h.irqs("0000:17:00.0", {200: "3", 201: "40"})
    h.irqs("0000:98:00.0", {300: "33", 301: "1"})
    h.irqs("0000:4b:00.0", {300: "33"})                     # IRQ 300 을 두 장치가 같이 쓴다
    for irq in (200, 201, 300, 301):
        h.irq_counts(irq, counts())
    h.aer("0000:31:00.0")
    env = HostEnv(root=h.root)
    return h, env, tp.build(env)


def test_parse_psi():
    assert parse_psi("some avg10=1.00 avg60=0 avg300=0 total=1234\nfull avg10=0 avg60=0 avg300=0 total=56\n") == \
        {"some": 1234, "full": 56}


def test_psi_is_the_share_of_the_window_spent_stalled(node):
    h, env, topo = node
    ch = KernelChannel()
    fields, _ = ch.probe(env, topo, "always")
    v, _ = two_reads(ch, fields, env, "kernel", StepClock(),
                     lambda: (h.psi("io", 250_000, 100_000), h.numastat(1, numa_hit=0, numa_miss=40, numa_foreign=0,
                                                                         interleave_hit=0, local_node=0, other_node=40),
                              h.vmstat(numa_hit=10, numa_miss=40, numa_foreign=0, numa_local=0, numa_other=40,
                                       pgmigrate_success=4, nr_free_pages=5)),
                     seconds=0.5)
    assert v["node|psi_io_some"] == pytest.approx(50.0) and v["node|psi_io_full"] == pytest.approx(20.0)
    assert "node|psi_cpu_full" not in v                    # 없는 줄은 열이 없다
    assert v["numa:1|numa_miss"] == pytest.approx(80) and v["numa:0|numa_miss"] == 0
    assert v["node|pgmigrate_success"] == pytest.approx(8)
    assert "node|nr_free_pages" not in v


def test_irq_rates_by_numa_and_shared_irqs_are_left_out(node):
    h, env, topo = node
    ch = KernelChannel()
    fields, avail = ch.probe(env, topo, "profile")
    irq = {(f.target, f.metric): f for f in fields if f.group == "irq"}
    assert irq[("0000:98:00.0", "irq_numa1")].dims == {"numa": "numa:1", "irqs": 1, "shared_skipped": 1}
    assert ("0000:4b:00.0", "irq_numa0") not in irq
    assert ("0000:4b:00.0", "unsupported") in {(a.target, a.status) for a in avail}

    def interrupts():
        h.irq_counts(200, counts(c3=500))
        h.irq_counts(201, counts(c40=100, c64=20))      # CPU 64 는 NUMA 0
    v, _ = two_reads(ch, fields, env, "irq", StepClock(), interrupts)
    assert v["0000:17:00.0|irq_numa0"] == 520 and v["0000:17:00.0|irq_numa1"] == 100
    assert v["0000:98:00.0|irq_numa1"] == 0
    assert KernelChannel().groups("always") == {"kernel": 10, "irq": 30000, "pcie_health": 30000}


def test_link_state_degraded_width_and_aer(node):
    h, env, topo = node
    ch = KernelChannel()
    fields, _ = ch.probe(env, topo, "always")

    def degrade():
        h.set_current_link("0000:31:00.0", 1, 8)       # x16 링크가 x8 로 줄고 Gen1 로 내려갔다
        h.aer("0000:31:00.0", cor=3)
    v, fail = two_reads(ch, fields, env, "pcie_health", StepClock(), degrade)
    assert v["link:0000:31:00|link_width"] == 8 and v["link:0000:31:00|width_degraded"] == 1
    assert v["link:0000:31:00|link_speed"] == 2.5
    assert v["link:0000:4b:00|width_degraded"] == 0
    assert v["0000:31:00.0|aer_correctable"] == 3 and v["0000:31:00.0|aer_fatal"] == 0
    assert "link:0000:03:00|link_width" not in v            # 현재 링크 속성이 없는 장치


def test_no_psi_is_unsupported_not_zero(tmp_path):
    h = dev_node(tmp_path)
    env = HostEnv(root=h.root)
    fields, avail = KernelChannel().probe(env, tp.build(env), "always")
    assert not any(f.metric.startswith("psi_") for f in fields)
    assert {a.status for a in avail if (a.metric or "").startswith("psi")} == {"unsupported"}
