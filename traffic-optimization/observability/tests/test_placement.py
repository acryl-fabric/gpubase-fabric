# Copyright 2026 ACRYL Inc. and the JONATHAN GPUBASE Fabric contributors
# SPDX-License-Identifier: MPL-2.0
#
# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""작업 배치(placement.py): 프로세스 나무의 스레드 친화성 합치기, cgroup 제한, 감싼 작업의 run.json."""
import json
import os
import sys

from observability import collect
from observability import placement as pl
from observability.hostenv import HostEnv
from observability.__main__ import main

from test_collect import host        # noqa: F401  (fixture)


def proc(root, pid, threads, children=(), anon_kb=None, shmem_kb=None):
    """가짜 /proc/<pid>: threads = {tid: (cpus, mems[, CPU 틱])}, 첫 스레드의 children 파일에 자식 pid.
    anon_kb·shmem_kb 를 주면 프로세스 status 에 RssAnon·RssShmem."""
    if anon_kb is not None or shmem_kb is not None:
        d = root / "proc" / str(pid)
        d.mkdir(parents=True, exist_ok=True)
        (d / "status").write_text(f"Name:\tx\nRssAnon:\t{anon_kb or 0} kB\nRssShmem:\t{shmem_kb or 0} kB\n")
    for i, (tid, (cpus, mems, *ticks)) in enumerate(threads.items()):
        d = root / "proc" / str(pid) / "task" / str(tid)
        d.mkdir(parents=True, exist_ok=True)
        (d / "status").write_text(f"Name:\tx\nCpus_allowed:\tff\nCpus_allowed_list:\t{cpus}\n"
                                  f"Mems_allowed_list:\t{mems}\n")
        (d / "children").write_text(" ".join(map(str, children)) + " " if i == 0 and children else "")
        t = ticks[0] if ticks else 0               # utime 은 14번째, stime 은 15번째 칸(이름에 공백·괄호)
        (d / "stat").write_text(f"{tid} (a (b) c) S 1 1 1 0 -1 0 0 0 0 0 {t} 0 0 0 20 0 1 0\n")


def test_cpulists_are_written_back_as_ranges():
    assert pl.format_cpulist({0, 1, 2, 5, 7, 8}) == "0-2,5,7-8"
    assert pl.format_cpulist(set()) == ""


def test_every_thread_of_the_job_and_its_children_is_counted(tmp_path):
    proc(tmp_path, 100, {100: ("0-127", "0-1"), 101: ("32-39", "1")}, children=(200,))
    proc(tmp_path, 200, {200: ("40-41", "1")})
    proc(tmp_path, 300, {300: ("0", "0")})                       # 작업 밖 프로세스
    s = pl.sample(HostEnv(root=tmp_path), 100)
    assert s["processes"] == 2 and sorted(x[:2] for x in s["threads"]) == [("0-127", "0-1"), ("32-39", "1"), ("40-41", "1")]
    assert pl.cpu_ticks("7 (a) b) R 1 1 1 0 -1 0 0 0 0 0 30 12 0 0") == 42
    assert pl.sample(HostEnv(root=tmp_path), 999) == {"processes": 0, "threads": [], "rss_anon_kb": 0,
                                                      "rss_shmem_kb": 0}      # 끝난 작업


def test_cgroup_limits_come_from_v2_or_the_v1_controllers(tmp_path):
    (tmp_path / "proc" / "100").mkdir(parents=True)
    (tmp_path / "proc" / "100" / "cgroup").write_text("0::/job.slice/a.scope\n")
    cg = tmp_path / "sys" / "fs" / "cgroup"
    (cg / "job.slice" / "a.scope").mkdir(parents=True)
    (cg / "cgroup.controllers").write_text("cpuset cpu\n")
    for name, text in (("cpuset.cpus.effective", "32-39"), ("cpuset.mems.effective", "1"), ("cpu.max", "400000 100000")):
        (cg / "job.slice" / "a.scope" / name).write_text(text + "\n")
    assert pl.cgroup(HostEnv(root=tmp_path), 100) == {"version": 2, "path": "/job.slice/a.scope", "cpus_effective": "32-39",
                                                      "mems_effective": "1", "cpu_max": "400000 100000"}
    v1 = tmp_path / "v1"
    (v1 / "proc" / "7").mkdir(parents=True)
    (v1 / "proc" / "7" / "cgroup").write_text("13:cpuset:/\n4:cpu,cpuacct:/user.slice\n0::/user.slice/s.scope\n")
    (v1 / "sys" / "fs" / "cgroup" / "cpuset").mkdir(parents=True)
    (v1 / "sys" / "fs" / "cgroup" / "cpuset" / "cpuset.effective_cpus").write_text("0-127\n")
    (v1 / "sys" / "fs" / "cgroup" / "cpuset" / "cpuset.effective_mems").write_text("0-1\n")
    cpu = v1 / "sys" / "fs" / "cgroup" / "cpu,cpuacct" / "user.slice"
    cpu.mkdir(parents=True)
    (cpu / "cpu.cfs_quota_us").write_text("-1\n")
    (cpu / "cpu.cfs_period_us").write_text("100000\n")
    assert pl.cgroup(HostEnv(root=v1), 7) == {"version": 1, "path": "/", "cpus_effective": "0-127", "mems_effective": "0-1",
                                              "cpu_max": "max 100000"}


def test_samples_are_merged_and_a_change_of_affinity_is_flagged(tmp_path):
    now = [0.0]
    proc(tmp_path, 100, {100: ("0-127", "0-1", 5), 101: ("32-39", "1", 0), 102: ("32-39", "1", 0)})
    s = pl.PlacementSampler(HostEnv(root=tmp_path), 100, clock=lambda: now[0], hz=100)
    s.take()
    assert s.as_dict()["changed"] is False
    now[0] = 10.0          # 10초 동안: 감싼 셸(0-127)은 놀고, 풀 32-39 의 두 스레드가 코어 2개, 새 풀 40-43 이 생김
    proc(tmp_path, 100, {100: ("0-127", "0-1", 6), 101: ("32-39", "1", 1000), 102: ("32-39", "1", 1000),
                         103: ("40-43", "1", 50)})
    s.take()
    d = s.as_dict()
    assert (d["samples"], d["cpus"], d["mems"], d["threads_max"], d["changed"]) == (2, "0-127", "0-1", 4, True)
    assert d["cpus_active"] == "32-39" and d["measured_s"] == 10.0      # 새 스레드(103)는 지난 표본이 없어 안 센다
    assert d["affinity_sets"][0] == {"cpus": "32-39", "mems": "1", "threads_max": 2, "cpu_s": 20.0, "cores": 2.0}
    assert {x["cpus"]: x["cpu_s"] for x in d["affinity_sets"]} == {"32-39": 20.0, "0-127": 0.01, "40-43": 0.0}
    assert d["memory_policy"] == "not_recorded"


def test_a_wrapped_job_records_where_it_could_run(host, tmp_path, monkeypatch):
    """실제 /proc 로 감싼 작업을 표본 조사한다: 작업이 스스로 CPU 하나에 묶으면 그 CPU 가 남는다."""
    h, env, stats = host
    real = HostEnv(root="/")          # 실제 /proc 만 읽는다(자기 자식 프로세스). 하드웨어는 건드리지 않는다
    monkeypatch.setattr(collect, "PlacementSampler",
                        lambda env, pid: pl.PlacementSampler(real, pid, first_s=0.3, period_s=0.3))
    cpu = min(os.sched_getaffinity(0))
    job = f"import os, time; os.sched_setaffinity(0, {{{cpu}}}); time.sleep(1.2)"
    out = tmp_path / "r"
    assert main(["collect", "--out", str(out), "-i", "0.1", "--channels", "link", "--no-tools", "--pre", "0.1",
                 "--post", "0.1", "--", sys.executable, "-c", job], env=env) == 0
    p = json.load(open(out / "run.json"))["task"]["placement"]
    assert p["samples"] >= 1 and p["cpus"] == str(cpu) and p["processes_max"] == 1
    assert p["cpus_active"] in (str(cpu), None)          # 잠자는 작업은 CPU 시간이 거의 없다


def test_resident_memory_of_the_tree_is_summed_and_the_peak_kept(tmp_path):
    now = [0.0]
    proc(tmp_path, 100, {100: ("0-63", "0-1", 0)}, children=(200,), anon_kb=4 * 2 ** 20, shmem_kb=0)
    proc(tmp_path, 200, {200: ("0-63", "0-1", 0)}, anon_kb=10 * 2 ** 20, shmem_kb=30 * 2 ** 20)   # 고정 메모리 30 GiB
    s = pl.PlacementSampler(HostEnv(root=tmp_path), 100, clock=lambda: now[0], hz=100)
    s.take()
    now[0] = 5.0
    proc(tmp_path, 200, {200: ("0-63", "0-1", 0)}, anon_kb=2 * 2 ** 20, shmem_kb=1 * 2 ** 20)     # 줄어도 최댓값은 남는다
    s.take()
    d = s.as_dict()
    assert (d["rss_gib_max"], d["rss_anon_gib_max"], d["rss_shmem_gib_max"]) == (44.0, 14.0, 30.0)
