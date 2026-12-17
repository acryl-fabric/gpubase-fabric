# Copyright 2026 ACRYL Inc. and the JONATHAN GPUBASE Fabric contributors
# SPDX-License-Identifier: MPL-2.0
#
# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""감싼 작업(collect -- 명령)의 CPU 쪽 카운터: 작업이 띄운 스레드·자식 프로세스까지 합한다.

카운터를 감독 프로세스의 pid 에 "exec 때 켜짐(enable_on_exec) + 자식 상속(inherit)"으로 붙인다. 감독이 명령으로
exec 하는 순간부터 세고, 그 뒤 생긴 스레드와 자식의 값도 읽을 때 커널이 합해 준다. perf 프로그램은 쓰지 않는다
(perfev, perf_event_open). 자기 프로세스라 perf_event_paranoid ≤ 2 면 열린다. 커널 쪽을 세는 것이 거부되면
(paranoid 2) 사용자 공간만 센다(dims.kernel=false).

| 지표 | 이벤트 | 단위 |
|---|---|---|
| cpu_cores | task-clock(CPU 시간 ns) | 코어 수(1 = 코어 하나를 다 씀) |
| cycles, instructions | 사이클, 명령어 | 초당 10억(G/s). 둘의 비가 IPC(요약에서) |
| llc_miss_mem | cache-misses × 64 B | GB/s. 작업 코어가 만든 메모리 요청 추정(장치 DMA 제외, 프리페치 일부 포함, 요청한 소켓 기준) |
| context_switches, cpu_migrations | 문맥 전환, CPU 이동 | 초당 |

`cache-misses` 는 일반 이벤트라 벤더마다 뜻이 다르다. Intel 에서는 LLC 미스(longest_lat_cache.miss)와 같고, 시험
노드에서 IMC 대비 로컬 −2~4% 였다(measured). 다른 벤더는 documented. 다중화돼 실제로 센 시간이 켜진 시간보다
짧으면 그 지표는 그 틱에 비운다.
"""
from ..perfev import DISABLED, ENABLE_ON_EXEC, EXCLUDE_HV, EXCLUDE_KERNEL, GENERIC, INHERIT
from .base import Availability, Channel, Field, Snapshot

BASE_FLAGS = DISABLED | INHERIT | ENABLE_ON_EXEC
# (지표, 일반 이벤트, 단위, scale, 범위)
EVENTS = [
    ("cpu_cores", "task-clock", "cores", 1e-9, "task_cpu_time"),
    ("cycles", "cycles", "G_per_s", 1e-9, "task_core"),
    ("instructions", "instructions", "G_per_s", 1e-9, "task_core"),
    ("llc_miss_mem", "cache-misses", "GBps", 64e-9, "task_core_memory_requests_est"),
    ("context_switches", "context-switches", "per_s", 1.0, "task_sched"),
    ("cpu_migrations", "cpu-migrations", "per_s", 1.0, "task_sched"),
]


class TaskChannel(Channel):
    name = "task"

    def __init__(self):
        self.pid = None            # collect 가 감독 프로세스의 pid 를 넣는다
        self.counters = []         # (지표, 핸들)
        self._env = None

    def groups(self, mode):
        return {"task": 0}

    def probe(self, env, topo, mode):
        self._env = env
        if self.pid is None:
            return [], [Availability(self.name, "task", "disabled", "명령을 감싸지 않았다(collect -- 명령)")]
        intel = "GenuineIntel" in (env.read("/proc/cpuinfo") or "")[:4096]
        fields, avail = [], []
        for metric, ev, unit, scale, scope in EVENTS:
            ptype, config = GENERIC[ev]
            kernel = True
            st, h = env.perf_open(ptype, config, -1, pid=self.pid, flags=BASE_FLAGS)
            if st == "denied":           # paranoid 2: 커널 쪽은 빼고 다시
                kernel = False
                st, h = env.perf_open(ptype, config, -1, pid=self.pid, flags=BASE_FLAGS | EXCLUDE_KERNEL | EXCLUDE_HV)
            if st != "ok":
                avail.append(Availability(self.name, "task", st, f"{ev} 를 열지 못했다: {st}"
                                          + (f" (perf_event_paranoid={env.read('/proc/sys/kernel/perf_event_paranoid', '?')})"
                                             if st == "denied" else ""), metric=metric))
                continue
            self.counters.append((metric, h))
            verified = "measured" if (metric != "llc_miss_mem" or intel) else "documented"
            fields.append(Field(self.name, "task", "task", metric, unit, "rate", (f"task:{metric}",), calc="rate",
                                scale=scale, scope=scope, direction=None,
                                dims={"event": ev, "kernel": kernel, "inherit": True},
                                source=f"perf_event_open {ev} (작업과 그 자식·스레드)", verified=verified))
        if fields:
            avail.append(Availability(self.name, "task", "ok"))
        return fields, avail

    def read(self, env, group, clock):
        t0 = clock.now()
        values, fail = {}, {}
        for metric, h in self.counters:
            try:
                v, enabled, running = env.perf_read(h)
            except OSError:
                fail["task"] = "error"
                continue
            if running < enabled:
                fail.setdefault("task", "multiplexed")
                continue
            values[f"task:{metric}"] = v
        return Snapshot(t0, clock.now(), values, fail)

    def stop(self):
        for _, h in self.counters:
            self._env.perf_close(h)
        self.counters = []
