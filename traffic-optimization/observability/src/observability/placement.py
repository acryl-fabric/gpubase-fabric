# Copyright 2026 ACRYL Inc. and the JONATHAN GPUBASE Fabric contributors
# SPDX-License-Identifier: MPL-2.0
#
# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""감싼 작업이 실제로 쓸 수 있었던 CPU·메모리 노드(작업 배치)를 실행 중에 모은다.

감독 PID 의 첫 마스크만으로는 부족하다. 작업은 실행된 뒤 taskset·numactl·pthread_setaffinity 로 스레드마다
친화성을 바꾸고, 자식 프로세스를 띄운다. 그래서 느린 주기(기본 5초, 첫 표본은 1초 뒤)로 작업 프로세스
나무(`/proc/<pid>/task/<tid>/children`)의 모든 스레드에서 `/proc/<pid>/task/<tid>/status` 의
`Cpus_allowed_list`·`Mems_allowed_list` 를 읽어 합친다. 수집 틱과 따로 도는 스레드라 0.1초 틱을 밀지 않는다.

- cpus·mems: 모든 표본·스레드의 합집합. 감싼 셸처럼 놀고 있는 스레드의 넓은 마스크도 들어간다.
- affinity_sets: 서로 다른 친화성 집합마다 본 스레드 수의 최댓값과 그 스레드들이 표본 사이에 쓴 CPU 시간
  (`/proc/.../stat` 의 utime+stime 증가, cpu_s)과 평균 코어 수(cores). 작업 안에서 풀을 나눠 묶었으면 여러 개.
- cpus_active: CPU 시간의 5% 이상을 쓴 집합들의 합집합(실제로 일한 CPU). changed: 표본 사이에 합집합이나
  집합 목록이 바뀌었다.
- cgroup: 작업의 cgroup 에서 유효 cpuset 과 CPU 상한(v2 `cpu.max`, v1 `cfs_quota_us cfs_period_us`).
- 상주 메모리: 표본마다 프로세스 나무의 `/proc/<pid>/status` RssAnon(익명)·RssShmem(공유: CUDA 고정 메모리가 여기
  잡힌다, 12/5 *2 커널 OOM 기록에서 shmem-rss 40 GB)을 합해 최댓값을 둔다(rss_gib_max 등). 5초 표본이라 짧은
  순간 최대는 놓칠 수 있다. 어느 NUMA 노드에 놓였는지는 모른다(numa_maps 를 읽지 않음).
- 메모리 정책(numactl --membind, set_mempolicy)은 `/proc/<pid>/numa_maps` 에만 보이는데, 큰 프로세스에서는 읽기가
  비싸고 주소 공간 잠금을 잡아 작업을 방해할 수 있어 읽지 않는다. Mems_allowed_list 는 cpuset 이 허락한 노드다.
"""
import threading
import time

from .channels.kernel import user_hz
from .topology_enrich import parse_cpulist

FIRST_S = 1.0          # 작업이 실행 직후 친화성을 정하는 동안(numactl 등)은 건너뛴다
PERIOD_S = 5.0
MAX_TASKS = 4096       # 프로세스 나무가 이보다 크면 여기까지만 본다
ACTIVE_SHARE = 0.05    # cpus_active 에 넣는 집합의 CPU 시간 몫


def format_cpulist(cpus):
    """{0,1,2,5} → '0-2,5'."""
    out, run = [], None
    for c in sorted(cpus):
        if run and c == run[1] + 1:
            run[1] = c
        else:
            if run:
                out.append(run)
            run = [c, c]
    if run:
        out.append(run)
    return ",".join(f"{a}" if a == b else f"{a}-{b}" for a, b in out)


def _field(text, key):
    for line in (text or "").splitlines():
        if line.startswith(key + ":"):
            return line.split(":", 1)[1].strip()
    return None


def tree(env, pid):
    """pid 와 그 자손 프로세스(스레드의 children 파일을 따라간다)."""
    seen, todo = [], [pid]
    while todo and len(seen) < MAX_TASKS:
        p = todo.pop()
        if p in seen:
            continue
        tids = env.listdir(f"/proc/{p}/task")
        if tids is None:
            continue
        seen.append(p)
        for t in tids:
            for c in (env.read(f"/proc/{p}/task/{t}/children") or "").split():
                if c.isdigit():
                    todo.append(int(c))
    return seen


def cpu_ticks(stat):
    """/proc/<pid>/task/<tid>/stat → utime + stime(클록 틱). 이름에 괄호·공백이 있어도 마지막 ')' 뒤로 센다."""
    rest = (stat or "").rpartition(")")[2].split()
    try:
        return int(rest[11]) + int(rest[12])
    except (IndexError, ValueError):
        return None


def _kb(text, key):
    v = _field(text, key)
    try:
        return int(v.split()[0]) if v else None
    except (ValueError, IndexError):
        return None


def sample(env, pid):
    """→ {"processes": n, "threads": [(cpus 문자열, mems 문자열, (pid, tid), CPU 틱 또는 None)],
    "rss_anon_kb": 합, "rss_shmem_kb": 합}. 작업이 끝났으면 빈 목록."""
    procs, threads = tree(env, pid), []
    anon = shmem = 0
    for p in procs:
        st = env.read(f"/proc/{p}/status")
        anon += _kb(st, "RssAnon") or 0
        shmem += _kb(st, "RssShmem") or 0
        for t in env.listdir(f"/proc/{p}/task") or []:
            st = env.read(f"/proc/{p}/task/{t}/status")
            cpus, mems = _field(st, "Cpus_allowed_list"), _field(st, "Mems_allowed_list")
            if cpus is not None:
                threads.append((cpus, mems or "", (p, t), cpu_ticks(env.read(f"/proc/{p}/task/{t}/stat"))))
    return {"processes": len(procs), "threads": threads, "rss_anon_kb": anon, "rss_shmem_kb": shmem}


def cgroup(env, pid):
    """작업 cgroup 의 유효 cpuset 과 CPU 상한. v2(0::경로)를 먼저, 없으면 v1 의 cpuset·cpu 컨트롤러."""
    lines = [l.split(":", 2) for l in (env.read(f"/proc/{pid}/cgroup") or "").splitlines() if l.count(":") >= 2]
    v2 = next((path for hid, ctl, path in lines if hid == "0" and ctl == ""), None)
    if v2 is not None and env.exists("/sys/fs/cgroup/cgroup.controllers"):
        base = "/sys/fs/cgroup" + (v2 if v2 != "/" else "")
        return {"version": 2, "path": v2, "cpus_effective": env.read(f"{base}/cpuset.cpus.effective"),
                "mems_effective": env.read(f"{base}/cpuset.mems.effective"), "cpu_max": env.read(f"{base}/cpu.max")}
    out = {"version": 1}
    for _, ctl, path in lines:
        names = ctl.split(",")
        rel = path if path != "/" else ""
        if "cpuset" in names:
            base = f"/sys/fs/cgroup/cpuset{rel}"
            out.update(path=path, cpus_effective=env.read(f"{base}/cpuset.effective_cpus"),
                       mems_effective=env.read(f"{base}/cpuset.effective_mems"))
        if "cpu" in names:
            for mount in (ctl, "cpu,cpuacct", "cpu"):
                q = env.read(f"/sys/fs/cgroup/{mount}{rel}/cpu.cfs_quota_us")
                if q is not None:
                    out["cpu_max"] = f"{'max' if q.strip() == '-1' else q} " \
                                     f"{env.read(f'/sys/fs/cgroup/{mount}{rel}/cpu.cfs_period_us') or ''}".strip()
                    break
    return out if len(out) > 1 else None


class PlacementSampler:
    """작업 pid 를 느린 주기로 표본 조사한다. start() → (작업 동안) → stop() → as_dict()."""

    def __init__(self, env, pid, first_s=FIRST_S, period_s=PERIOD_S, clock=None, hz=None):
        self.env, self.pid, self.first_s, self.period_s = env, pid, first_s, period_s
        self.clock = clock or time.monotonic
        self.hz = hz or user_hz()
        self.ticks = {}                 # (pid, tid) → 지난 표본의 CPU 틱
        self.cpu_ticks = {}             # (cpus, mems) → 표본 사이에 쓴 CPU 틱의 합
        self.first_t = self.last_t = None
        self._stop = threading.Event()
        self._lock = threading.Lock()
        self._thread = None
        self.samples = 0
        self.cpus, self.mems = set(), set()
        self.sets = {}                  # (cpus, mems) → 본 스레드 수의 최댓값
        self.procs_max = self.threads_max = 0
        self.changed = False
        self.cgroup = None
        self.errors = 0
        self.rss_max = self.anon_max = self.shmem_max = 0      # kB

    def start(self):
        self._thread = threading.Thread(target=self._loop, name="placement", daemon=True)
        self._thread.start()

    def _loop(self):
        wait = self.first_s
        while not self._stop.wait(wait):
            self.take()
            wait = self.period_s

    def take(self):
        try:
            s = sample(self.env, self.pid)
            cg = cgroup(self.env, self.pid) if self.cgroup is None else None
        except Exception:               # 표본 하나가 실패해도 수집은 계속한다
            with self._lock:
                self.errors += 1
            return
        if not s["threads"]:
            return
        counts, used = {}, {}
        for c, m, tid, ticks in s["threads"]:
            counts[(c, m)] = counts.get((c, m), 0) + 1
            old = self.ticks.get(tid)
            if ticks is not None and old is not None and ticks >= old:
                used[(c, m)] = used.get((c, m), 0) + ticks - old
        self.ticks = {tid: ticks for _, _, tid, ticks in s["threads"] if ticks is not None}
        now = self.clock()
        with self._lock:
            for key, n in used.items():
                self.cpu_ticks[key] = self.cpu_ticks.get(key, 0) + n
            self.first_t = now if self.first_t is None else self.first_t
            self.last_t = now
            before = (set(self.cpus), set(self.sets))
            for (c, m), n in counts.items():
                self.cpus |= parse_cpulist(c)
                self.mems |= parse_cpulist(m)
                self.sets[(c, m)] = max(self.sets.get((c, m), 0), n)
            if self.samples and before != (self.cpus, set(self.sets)):
                self.changed = True
            self.samples += 1
            self.procs_max = max(self.procs_max, s["processes"])
            self.threads_max = max(self.threads_max, len(s["threads"]))
            if cg is not None:
                self.cgroup = cg
            a, sh = s.get("rss_anon_kb", 0), s.get("rss_shmem_kb", 0)
            self.rss_max = max(self.rss_max, a + sh)
            self.anon_max, self.shmem_max = max(self.anon_max, a), max(self.shmem_max, sh)

    def stop(self):
        self._stop.set()
        if self._thread is not None:
            self._thread.join(timeout=5)

    def as_dict(self):
        with self._lock:
            span = (self.last_t - self.first_t) if self.first_t is not None else 0
            total = sum(self.cpu_ticks.values())
            sec = lambda key: self.cpu_ticks.get(key, 0) / self.hz
            active = set()
            for key, n in self.cpu_ticks.items():
                if total and n >= ACTIVE_SHARE * total:
                    active |= parse_cpulist(key[0])
            return {"samples": self.samples, "period_s": self.period_s, "processes_max": self.procs_max,
                    "threads_max": self.threads_max,
                    "cpus": format_cpulist(self.cpus) if self.cpus else None,
                    "mems": format_cpulist(self.mems) if self.mems else None,
                    "cpus_active": format_cpulist(active) if active else None,
                    "measured_s": round(span, 3),
                    "affinity_sets": [{"cpus": c, "mems": m, "threads_max": n, "cpu_s": round(sec((c, m)), 3),
                                       "cores": round(sec((c, m)) / span, 3) if span > 0 else None}
                                      for (c, m), n in sorted(self.sets.items(),
                                                              key=lambda kv: (-self.cpu_ticks.get(kv[0], 0), -kv[1]))],
                    "changed": self.changed, "cgroup": self.cgroup, "errors": self.errors,
                    "rss_gib_max": round(self.rss_max / 2 ** 20, 3), "rss_anon_gib_max": round(self.anon_max / 2 ** 20, 3),
                    "rss_shmem_gib_max": round(self.shmem_max / 2 ** 20, 3),
                    "memory_policy": "not_recorded"}
