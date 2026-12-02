# Copyright 2026 ACRYL Inc. and the JONATHAN GPUBASE Fabric contributors
# SPDX-License-Identifier: MPL-2.0
#
# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""memory 채널: 메모리 컨트롤러(uncore IMC) 카운터 → 소켓별 DRAM 읽기·쓰기 GB/s. 가짜 sysfs 와 가짜 perf."""
import errno
import re

import pytest

from observability import topology as tp
from observability.channels.memory import MemoryChannel
from observability.hostenv import HostEnv

from channel_util import StepClock, two_reads
from fakehost import dev_node
from test_collect import host        # noqa: F401  (fixture)

PER_COUNT = 6.103515625e-5 * (1 << 20)          # = 64 바이트


class FakePerf:
    """(type, config, cpu) 마다 카운터 하나. deny 에 넣은 (type, cpu) 는 EACCES, mux 는 다중화된 것처럼."""

    def __init__(self):
        self.counts, self.opened, self.closed = {}, {}, []
        self.deny, self.mux = set(), set()
        self.next = 100

    def open(self, ptype, config, cpu):
        if (ptype, cpu) in self.deny:
            raise OSError(errno.EACCES, "denied")
        h, self.next = self.next, self.next + 1
        self.opened[h] = (ptype, config, cpu)
        self.counts.setdefault((ptype, config, cpu), 0)
        return h

    def read(self, h):
        k = self.opened[h]
        return self.counts[k], 1000, 400 if k in self.mux else 1000

    def close(self, h):
        self.closed.append(h)

    def add(self, config, cpu, n):
        """그 config·CPU 의 모든 PMU 인스턴스에 n 씩."""
        for k in self.counts:
            if k[1] == config and k[2] == cpu:
                self.counts[k] += n


READ, WRITE, CAS_READ = 0x20FF, 0x21FF, 0x0F04


def setup(tmp_path, imc=True, **kw):
    h = dev_node(tmp_path)
    if imc:
        h.imc_icelake(**kw)
    perf = FakePerf()
    env = HostEnv(root=h.root, perf=perf)
    ch = MemoryChannel()
    fields, avail = ch.probe(env, tp.build(env), "always")
    return h, env, perf, ch, fields, avail


def test_free_running_counters_give_dram_bytes_per_socket(tmp_path):
    h, env, perf, ch, fields, avail = setup(tmp_path)
    assert {(f.target, f.metric) for f in fields} == {(s, m) for s in ("socket:0", "socket:1")
                                                      for m in ("dram_read", "dram_write")}
    f = next(f for f in fields if f.target == "socket:1" and f.metric == "dram_read")
    assert len(f.keys) == 2 and f.verified == "measured" and f.topo_ref == "socket:1" and f.scope == "dram"
    assert f.scale == pytest.approx(64 / 1e9)
    assert not [k for k in perf.counts if k[1] == CAS_READ]          # CAS 카운터는 열지 않는다(두 번 세지 않게)

    def traffic():
        perf.add(READ, 32, 10_000_000)       # 소켓 1, 인스턴스 2개 × 1천만 × 64 B = 1.28 GB
        perf.add(WRITE, 32, 5_000_000)
        perf.add(READ, 0, 1_000_000)
    vals, fail = two_reads(ch, fields, env, "imc", StepClock(), traffic)
    assert vals["socket:1|dram_read"] == pytest.approx(1.28)
    assert vals["socket:1|dram_write"] == pytest.approx(0.64)
    assert vals["socket:0|dram_read"] == pytest.approx(0.128) and vals["socket:0|dram_write"] == 0
    assert fail == {} and [a.status for a in avail] == ["ok", "ok"]


def test_older_xeons_fall_back_to_cas_counts(tmp_path):
    h = dev_node(tmp_path)
    for i in range(2):
        h.uncore_pmu(f"uncore_imc_{i}", 79 + i, "0,32", {
            "cas_count_read": ("event=0x04,umask=0x0f", "6.103515625e-5", "MiB"),
            "cas_count_write": ("event=0x04,umask=0x30", "6.103515625e-5", "MiB")})
    perf = FakePerf()
    env = HostEnv(root=h.root, perf=perf)
    fields, avail = MemoryChannel().probe(env, tp.build(env), "profile")
    assert len(fields) == 4 and {f.verified for f in fields} == {"documented"}
    assert {k[1] for k in perf.counts} == {CAS_READ, 0x3004}


def test_no_memory_controller_pmu_is_a_reason_not_a_failure(tmp_path):
    h, env, perf, ch, fields, avail = setup(tmp_path, imc=False)
    assert fields == [] and perf.opened == {}
    assert avail[0].status == "unsupported" and "Intel IMC" in avail[0].reason


def test_a_socket_that_cannot_be_opened_is_left_out_whole(tmp_path):
    h = dev_node(tmp_path).imc_icelake()
    perf = FakePerf()
    perf.deny.add((92, 32))               # 소켓 1 의 두 번째 인스턴스만 거부
    env = HostEnv(root=h.root, perf=perf)
    (h.root / "proc" / "sys" / "kernel").mkdir(parents=True)
    (h.root / "proc" / "sys" / "kernel" / "perf_event_paranoid").write_text("2\n")
    ch = MemoryChannel()
    fields, avail = ch.probe(env, tp.build(env), "always")
    assert {f.target for f in fields} == {"socket:0"}                  # 일부만 합하면 틀린 값이 된다
    st = {a.target: a for a in avail}
    assert st["socket:1"].status == "denied" and "perf_event_paranoid=2" in st["socket:1"].reason
    opened_s1 = [h_ for h_, k in perf.opened.items() if k[2] == 32]
    assert sorted(perf.closed) == sorted(opened_s1)                    # 쓰지 않는 핸들은 닫았다
    ch.stop()
    assert sorted(perf.closed) == sorted(perf.opened)


def test_a_multiplexed_counter_empties_its_socket_for_that_tick(tmp_path):
    h, env, perf, ch, fields, avail = setup(tmp_path)

    def mux():
        perf.mux.add((92, READ, 32))
        perf.add(READ, 0, 1000)
    vals, fail = two_reads(ch, fields, env, "imc", StepClock(), mux)
    assert vals["socket:1|dram_read"] is None and vals["socket:1|dram_write"] is None
    assert vals["socket:0|dram_read"] == pytest.approx(1000 * 2 * 64 / 1e9)
    assert fail == {"socket:1": "multiplexed"}


def test_an_event_this_reader_cannot_encode_is_unsupported(tmp_path):
    h = dev_node(tmp_path)
    h.uncore_pmu("uncore_imc_free_running_0", 91, "0,32", {
        "read": ("event=0xff,umask=0x20,ch_mask=0x3", "6.103515625e-5", "MiB"),
        "write": ("event=0xff,umask=0x21", "6.103515625e-5", "MiB")})
    env = HostEnv(root=h.root, perf=FakePerf())
    fields, avail = MemoryChannel().probe(env, tp.build(env), "always")
    assert fields == [] and any(a.status == "unsupported" and "ch_mask" in a.reason for a in avail)


def test_collect_writes_memory_columns_and_the_page_draws_them(host, tmp_path):
    """collect 에 넣으면 소켓별 열이 생기고, 타임라인에 소켓마다 메모리 줄이 그려진다."""
    import csv
    from observability import timeline
    from test_collect import FakeTime, run
    h, env0, stats = host
    h.imc_icelake()
    perf = FakePerf()
    env = HostEnv(root=h.root, ethtool=env0._ethtool, runner=env0._runner, perf=perf)
    ft = FakeTime()
    ft.on_sleep = lambda mono: perf.add(READ, 32, 1_000_000)
    c, status = run(env, tmp_path / "r", ft, duration_s=3, channels=["memory", "kernel"])
    rows = list(csv.DictReader(open(tmp_path / "r" / "series.csv")))
    col = "memory__socket_1__dram_read_GBps"
    assert status == "finished" and col in rows[0] and all(r["status.imc"] == "ok" for r in rows)
    assert all(float(r[col]) > 0 for r in rows) and all(float(r["memory__socket_0__dram_read_GBps"]) == 0 for r in rows)
    text = timeline.page(c.topo, c.run_doc(), rows, "t", "s")
    assert "메모리 소켓 1" in text and "NUMA 1 · 프로세스 구분 없음" in text and "DRAM 읽기·쓰기" in text
    assert text.count("(공통 축)") == 2                                   # 두 소켓이 같은 축
    tops = re.findall(r"([0-9.e+-]+) GB/s \(공통 축\)", text)
    assert len(set(tops)) == 1
    from observability.watch import render
    assert "메모리 소켓 1" in render(c, {**{k: (float(v) if v.replace('.', '', 1).isdigit() else v) for k, v in rows[-1].items()},
                                       "tick_ms": int(rows[-1]["tick_ms"])})
    assert sorted(perf.closed) == sorted(perf.opened)                  # 끝낼 때 모두 닫았다
