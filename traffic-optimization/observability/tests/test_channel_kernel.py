# Copyright 2026 ACRYL Inc. and the JONATHAN GPUBASE Fabric contributors
# SPDX-License-Identifier: MPL-2.0
#
# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""kernel 채널: PSI 비율, vmstat·numastat, 소켓별 CPU 시간, IRQ 의 NUMA 별 횟수(공유 IRQ 제외), 링크 상태·AER."""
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
    assert KernelChannel().groups("always") == {"kernel": 10, "cpu": 10, "cpu_each": 10, "cpufreq": 1000, "numamem": 1000,
                                                "irq": 30000, "pcie_health": 30000}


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


def proc_stat(h, busy=None, irq0=3):
    """CPU 마다 user nice system idle iowait irq softirq steal guest guest_nice. busy: {CPU: (user, system, irq, softirq, iowait)}.
    irq0: 부팅 뒤 irq 칸의 기준값(0 이면 irq 를 세지 않는 커널)."""
    lines = ["cpu  0 0 0 0 0 0 0 0 0 0"]
    for c in range(CPUS):
        u, sy, i, si, io = (busy or {}).get(c, (0, 0, 0, 0, 0))
        lines.append(f"cpu{c} {u} 0 {sy} 1000 {io} {irq0 + i} {si} 7 0 0")
    (h.root / "proc").mkdir(exist_ok=True)
    (h.root / "proc" / "stat").write_text("\n".join(lines) + "\nintr 12345 0 0\nctxt 99\n")


def test_cpu_time_is_summed_per_socket_in_cores(node):
    h, env, topo = node
    proc_stat(h)
    ch = KernelChannel()
    fields, avail = ch.probe(env, tp.build(env), "always")
    cpu = [f for f in fields if f.group == "cpu"]
    assert {f.target for f in cpu} == {"socket:0", "socket:1"} and cpu[0].dims["limit"] == 64
    assert [f.metric for f in cpu if f.target == "socket:0"] == ["cpu_busy", "cpu_user", "cpu_system", "cpu_irq",
                                                                 "cpu_softirq", "cpu_iowait"]
    hz = cpu[0].dims["user_hz"]

    def work():          # 2초 동안 소켓 0 의 CPU 3 과 64 가 꽉 참(user 1.5 + system 0.5 코어씩), 소켓 1 의 CPU 40 은 I/O 대기
        proc_stat(h, {3: (3 * hz, hz, 0, 0, 0), 64: (3 * hz, hz, 0, 0, 0), 40: (0, 0, hz // 2, hz // 2, 2 * hz)})
    v, fail = two_reads(ch, fields, env, "cpu", StepClock(), work, seconds=2.0)
    assert v["socket:0|cpu_busy"] == pytest.approx(4.0) and v["socket:0|cpu_user"] == pytest.approx(3.0)
    assert v["socket:0|cpu_system"] == pytest.approx(1.0) and v["socket:0|cpu_iowait"] == 0
    assert v["socket:1|cpu_busy"] == pytest.approx(0.5) and v["socket:1|cpu_softirq"] == pytest.approx(0.25)
    assert v["socket:1|cpu_iowait"] == pytest.approx(1.0) and not fail


def test_iowait_that_goes_back_is_held_and_an_offline_cpu_empties_its_socket(node):
    h, env, topo = node
    proc_stat(h, {40: (0, 0, 0, 0, 500)})
    ch = KernelChannel()
    fields, _ = ch.probe(env, tp.build(env), "always")

    def back():          # 커널이 iowait 를 되돌림(proc(5)), CPU 5 는 오프라인
        proc_stat(h, {40: (0, 0, 0, 0, 480)})
        text = (h.root / "proc" / "stat").read_text()
        (h.root / "proc" / "stat").write_text("\n".join(l for l in text.splitlines() if not l.startswith("cpu5 ")))
    v, fail = two_reads(ch, fields, env, "cpu", StepClock(), back)
    assert v["socket:1|cpu_iowait"] == 0 and v["socket:0|cpu_busy"] is None and fail == {"socket:0": "error"}


def test_a_kernel_that_does_not_count_irq_time_gets_no_irq_column(node):
    h, env, topo = node
    proc_stat(h, irq0=0)                 # 시험 노드 둘 다 부팅 뒤 irq 가 0 이었다(12/3)
    fields, avail = KernelChannel().probe(env, tp.build(env), "always")
    assert "cpu_irq" not in {f.metric for f in fields} and "cpu_busy" in {f.metric for f in fields}
    assert next(a for a in avail if a.metric == "cpu_irq").status == "unsupported"



def test_busy_of_each_cpu_in_cores(node):
    h, env, topo = node
    proc_stat(h)
    ch = KernelChannel()
    fields, _ = ch.probe(env, tp.build(env), "always")
    each = {f.target: f for f in fields if f.group == "cpu_each"}
    assert len(each) == CPUS and each["cpu:64"].dims == {"socket": "socket:0", "limit": 1}
    from observability.channels.kernel import user_hz
    hz = user_hz()

    def work():          # 2초 동안 CPU 3 은 user 1.5 + system 0.5 코어(꽉 참), CPU 40 은 softirq 만 0.25 코어
        proc_stat(h, {3: (3 * hz, hz, 0, 0, 0), 40: (0, 0, 0, hz // 2, 2 * hz)})
    v, fail = two_reads(ch, fields, env, "cpu_each", StepClock(), work, seconds=2.0)
    assert v["cpu:3|cpu_busy_each"] == pytest.approx(2.0) and v["cpu:40|cpu_busy_each"] == pytest.approx(0.25)
    assert v["cpu:0|cpu_busy_each"] == 0 and not fail


def test_socket_clock_is_the_mean_of_its_cpus(node):
    h, env, topo = node
    proc_stat(h)
    for c in range(CPUS):
        h.cpufreq(c, 2_000_000 if c not in (3, 64) else 3_500_000, 3_500_000)
    ch = KernelChannel()
    fields, avail = ch.probe(env, tp.build(env), "always")
    freq = {f.target: f for f in fields if f.group == "cpufreq"}
    assert set(freq) == {"socket:0", "socket:1"} and freq["socket:0"].dims == {"cpus": 64, "limit": 3500}
    v, fail = two_reads(ch, fields, env, "cpufreq", StepClock(), lambda: None)
    assert v["socket:0|cpu_freq"] == pytest.approx((62 * 2000 + 2 * 3500) / 64)
    assert v["socket:1|cpu_freq"] == pytest.approx(2000) and not fail


def test_socket_clock_reads_proc_cpuinfo_once_per_tick(node):
    """x86 의 scaling_cur_freq 는 CPU 하나에 약 20 ms 걸린다(CPU 128 개면 2.6 s, 1 s 주기가 3 s 로 늘어남)."""
    h, env, topo = node
    proc_stat(h)
    for c in range(CPUS):
        h.cpufreq(c, 2_000_000, 3_500_000)
    h.cpuinfo({c: 3000.0 if c in (3, 64) else 1500.0 for c in range(CPUS)})
    ch = KernelChannel()
    fields, _ = ch.probe(env, tp.build(env), "always")
    assert {f.target: f.dims for f in fields if f.group == "cpufreq"}["socket:0"] == {"cpus": 64, "limit": 3500}
    seen = []
    real = env.read_status
    env.read_status = lambda path: (seen.append(path), real(path))[1]
    v, fail = two_reads(ch, fields, env, "cpufreq", StepClock(), lambda: None)
    assert seen == ["/proc/cpuinfo", "/proc/cpuinfo"]
    assert v["socket:0|cpu_freq"] == pytest.approx((62 * 1500 + 2 * 3000) / 64)
    assert v["socket:1|cpu_freq"] == pytest.approx(1500) and not fail


def test_no_cpufreq_is_unsupported(node):
    h, env, topo = node
    proc_stat(h)
    fields, avail = KernelChannel().probe(env, tp.build(env), "always")
    assert not [f for f in fields if f.group == "cpufreq"]
    assert ("cpu_freq", "unsupported") in {(a.metric, a.status) for a in avail}


def test_free_and_used_memory_per_numa_node(node):
    h, env, topo = node
    proc_stat(h)
    h.node_meminfo(0, total_kb=128 * 2 ** 20, free_kb=100 * 2 ** 20, used_kb=28 * 2 ** 20, file_kb=10 * 2 ** 20)
    h.node_meminfo(1, total_kb=128 * 2 ** 20, free_kb=60 * 2 ** 20, used_kb=68 * 2 ** 20, file_kb=2 * 2 ** 20)
    ch = KernelChannel()
    fields, _ = ch.probe(env, tp.build(env), "always")
    mem = {(f.target, f.metric): f for f in fields if f.group == "numamem"}
    assert mem[("numa:0", "mem_free")].dims == {"limit": 128.0} and mem[("numa:1", "mem_file")].unit == "GiB"

    def fill():
        h.node_meminfo(0, total_kb=128 * 2 ** 20, free_kb=20 * 2 ** 20, used_kb=108 * 2 ** 20, file_kb=10 * 2 ** 20)
    v, fail = two_reads(ch, fields, env, "numamem", StepClock(), fill)
    assert v["numa:0|mem_free"] == pytest.approx(20) and v["numa:0|mem_used"] == pytest.approx(108)
    assert v["numa:1|mem_free"] == pytest.approx(60) and not fail
