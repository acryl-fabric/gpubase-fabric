# Copyright 2026 ACRYL Inc. and the JONATHAN GPUBASE Fabric contributors
# SPDX-License-Identifier: MPL-2.0
#
# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""task 채널: 감싼 작업의 CPU 시간·사이클·명령어·LLC 미스·문맥 전환. 가짜 perf, 실제 카운터는 열지 않는다."""
import csv
import json

import pytest

from observability import perfev
from observability import topology as tp
from observability.__main__ import main
from observability.channels.task import TaskChannel
from observability.hostenv import HostEnv

from channel_util import StepClock, two_reads
from fakehost import FakePerf, dev_node
from test_collect import host        # noqa: F401  (fixture)

PID = 4242
HW, SW = perfev.HARDWARE, perfev.SOFTWARE


def setup(tmp_path, perf, pid=PID):
    h = dev_node(tmp_path)
    (h.root / "proc").mkdir(exist_ok=True)
    (h.root / "proc" / "cpuinfo").write_text("vendor_id\t: GenuineIntel\n")
    env = HostEnv(root=h.root, perf=perf)
    ch = TaskChannel()
    ch.pid = pid
    fields, avail = ch.probe(env, tp.build(env), "profile")
    return env, ch, fields, avail


def test_counters_follow_the_job_from_exec_including_children(tmp_path):
    perf = FakePerf()
    env, ch, fields, avail = setup(tmp_path, perf)
    assert [f.metric for f in fields] == ["cpu_cores", "cycles", "instructions", "llc_miss_mem",
                                          "context_switches", "cpu_migrations"]
    assert all(k[3] == PID and k[2] == -1 for k in perf.opened.values())               # 그 작업, 모든 CPU
    want = perfev.DISABLED | perfev.INHERIT | perfev.ENABLE_ON_EXEC
    assert all(fl == want for fl in perf.flags.values())                                # exec 때 켜고 자식 상속
    assert {f.verified for f in fields} == {"measured"} and all(f.dims["kernel"] for f in fields)

    def work():                                    # 1초 동안 코어 2.5개, 명령어 30억, LLC 미스 1천만
        perf.add(2_500_000_000, ptype=SW, config=1)
        perf.add(3_000_000_000, ptype=HW, config=1)
        perf.add(10_000_000, ptype=HW, config=3)
        perf.add(120, ptype=SW, config=3)
    vals, fail = two_reads(ch, fields, env, "task", StepClock(), work)
    assert vals["task|cpu_cores"] == pytest.approx(2.5) and vals["task|instructions"] == pytest.approx(3.0)
    assert vals["task|llc_miss_mem"] == pytest.approx(0.64) and vals["task|context_switches"] == pytest.approx(120)
    assert vals["task|cycles"] == 0 and fail == {}


def test_kernel_counting_refused_falls_back_to_user_space(tmp_path):
    perf = FakePerf()
    perf.deny_flags = perfev.EXCLUDE_KERNEL             # 커널 쪽을 빼지 않은 열기는 거부(paranoid 2)
    env, ch, fields, avail = setup(tmp_path, perf)
    assert len(fields) == 6 and not any(f.dims["kernel"] for f in fields)
    assert all(fl & perfev.EXCLUDE_KERNEL for fl in perf.flags.values())


def test_without_a_hardware_pmu_only_software_counters_remain(tmp_path):
    perf = FakePerf()
    perf.missing_types.add(HW)                           # 가상 머신 등
    env, ch, fields, avail = setup(tmp_path, perf)
    assert [f.metric for f in fields] == ["cpu_cores", "context_switches", "cpu_migrations"]
    assert {a.metric for a in avail if a.status == "unsupported"} == {"cycles", "instructions", "llc_miss_mem"}


def test_a_multiplexed_counter_is_left_empty_for_the_tick(tmp_path):
    perf = FakePerf()
    env, ch, fields, avail = setup(tmp_path, perf)
    vals, fail = two_reads(ch, fields, env, "task", StepClock(), lambda: perf.mux.add((HW, 3, -1, PID)))
    assert vals["task|llc_miss_mem"] is None and vals["task|cpu_cores"] == 0 and fail == {"task": "multiplexed"}
    ch.stop()
    assert sorted(perf.closed) == sorted(perf.opened)


def test_no_wrapped_command_means_no_task_counters(tmp_path):
    env, ch, fields, avail = setup(tmp_path, FakePerf(), pid=None)
    assert fields == [] and avail[0].status == "disabled"


def test_collect_adds_task_columns_when_it_wraps_a_command(host, tmp_path):
    from observability import timeline
    h, env, stats = host
    out = tmp_path / "r"
    rc = main(["collect", "--out", str(out), "-i", "0.05", "--channels", "link", "--no-tools", "--pre", "0.1",
               "--post", "0.1", "--", "sh", "-c", "sleep 0.2"], env=env)
    assert rc == 0
    run = json.load(open(out / "run.json"))
    cols = [c["col"] for c in run["columns"] if c.get("channel") == "task"]
    assert "task__task__cpu_cores_cores" in cols and "task__task__llc_miss_mem_GBps" in cols
    assert {p[3] for p in env._perf.opened.values()} == {run["task"]["pid"]}         # 감독(곧 작업)의 pid
    rows = list(csv.DictReader(open(out / "series.csv")))
    assert all(r["status.task"] == "ok" for r in rows)
    text = timeline.page(json.load(open(out / "topology.json")), run, rows, "t", "s")
    assert "CPU 사용 (코어 수)" in text and "메모리 요청 (LLC 미스, 추정)" in text
    # 감싸지 않으면 task 채널은 없다
    out2 = tmp_path / "r2"
    assert main(["collect", "--out", str(out2), "--duration", "1", "--channels", "link,task", "--no-tools"], env=env) == 0
    assert not [c for c in json.load(open(out2 / "run.json"))["columns"] if c.get("channel") == "task"]
