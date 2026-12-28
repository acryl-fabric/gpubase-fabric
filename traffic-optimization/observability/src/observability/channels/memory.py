# Copyright 2026 ACRYL Inc. and the JONATHAN GPUBASE Fabric contributors
# SPDX-License-Identifier: MPL-2.0
#
# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""메모리 컨트롤러 카운터로 소켓별 DRAM 읽기·쓰기 바이트(uncore).

CPU 안의 메모리 컨트롤러가 DRAM 에 보낸 읽기·쓰기를 센다. 코어가 만든 요청과 장치 DMA(GPU·NVMe·NIC)가
모두 들어간다. 단 LLC 에서 끝난 DMA 쓰기(DDIO)처럼 DRAM 까지 가지 않은 것은 안 보인다. 소켓 합계라서
어느 프로세스가 썼는지는 모른다.

CPU 종류마다 PMU·이벤트 이름이 달라 표(TABLE)로 정한다. 위에서부터 맞는 줄 하나만 쓴다(같은 트래픽을 두
번 세지 않게). 맞는 줄이 없으면(다른 벤더, 가상 머신, 커널에 PMU 없음) 열을 만들지 않고 이유를 남긴다.
- Intel Ice Lake 이후: uncore_imc_free_running_N 의 read·write(늘 세는 카운터). 시험 노드에서 IMC 를
  perf stat 으로 읽은 값, triad 계산치, LLC 미스, GPU 복사량과 맞춰 봤다(measured).
- Intel 그 전(Skylake·Cascade Lake): uncore_imc_N 의 cas_count_read·cas_count_write(문서 기준, 미검증).
- AMD(amd_umc)·Arm: 아직 없다. 장비가 생기면 줄을 더한다.

PMU 마다 sysfs 의 type, cpumask(소켓마다 CPU 하나), events/<이름>(config 문자열), .scale·.unit 을 읽고
perf_event_open 으로 소켓마다 연다(HostEnv.perf_open). 같은 소켓의 모든 PMU 인스턴스를 합한다.
권한: perf_event_paranoid ≤ 0 또는 CAP_PERFMON. 다중화돼 실제로 센 시간이 켜진 시간보다 짧으면 그 소켓
값은 그 틱에 비운다(free-running 카운터는 다중화되지 않는다).
"""
import re

from ..perfev import encode
from ..topology_enrich import parse_cpulist
from .base import Availability, Channel, Field, Snapshot

EVSRC = "/sys/bus/event_source/devices"
GB = 1e9
UNIT_BYTES = {"MiB": 1 << 20, "KiB": 1 << 10, "B": 1, "Bytes": 1}

# (PMU 이름 정규식, 읽기 이벤트, 쓰기 이벤트, 검증, 이름)
TABLE = [
    (r"^uncore_imc_free_running_\d+$", "read", "write", "measured", "Intel IMC free-running"),
    (r"^uncore_imc_\d+$", "cas_count_read", "cas_count_write", "documented", "Intel IMC CAS"),
]


class MemoryChannel(Channel):
    name = "memory"

    def __init__(self):
        self.counters = []        # (원본 키, 핸들, 대상)
        self._env = None

    def groups(self, mode):
        return {"imc": 0}

    def probe(self, env, topo, mode):
        self._env = env
        pmus = env.listdir(EVSRC) or []
        for pattern, rd, wr, verified, label in TABLE:
            names = [p for p in pmus if re.match(pattern, p)
                     and env.exists(f"{EVSRC}/{p}/events/{rd}") and env.exists(f"{EVSRC}/{p}/events/{wr}")]
            if names:
                break
        else:
            return [], [Availability(self.name, "node", "unsupported",
                                     "메모리 컨트롤러 카운터 표에 맞는 PMU 가 없다(지금은 Intel IMC 만)")]
        keys, scale, problems = {}, {}, {}
        for p in names:
            base = f"{EVSRC}/{p}"
            ptype = env.read_int(f"{base}/type")
            formats = {f: env.read(f"{base}/format/{f}") for f in env.listdir(f"{base}/format") or []}
            cpus = sorted(parse_cpulist(env.read(f"{base}/cpumask") or ""))
            for op, ev in (("read", rd), ("write", wr)):
                try:
                    config = encode(env.read(f"{base}/events/{ev}") or "", formats)
                    per_count = float(env.read(f"{base}/events/{ev}.scale") or 1) * \
                        UNIT_BYTES[env.read(f"{base}/events/{ev}.unit") or "B"]
                except (ValueError, KeyError) as e:
                    problems.setdefault("node", ("unsupported", f"{p}/{ev}: {e}"))
                    continue
                for cpu in cpus:
                    pkg = env.read_int(f"/sys/devices/system/cpu/cpu{cpu}/topology/physical_package_id")
                    target = f"socket:{pkg}" if pkg is not None and pkg >= 0 else f"cpu:{cpu}"
                    if ptype is None:
                        problems.setdefault(target, ("unsupported", f"{p}: type 이 없다"))
                        continue
                    st, h = env.perf_open(ptype, config, cpu)
                    if st != "ok":
                        problems.setdefault(target, (st, f"{p}/{ev} 를 CPU {cpu} 에서 열지 못했다: {st}"))
                        continue
                    key = f"imc:{p}:{cpu}:{ev}"
                    self.counters.append((key, h, target))
                    keys.setdefault((target, op), []).append(key)
                    if scale.setdefault((target, op), per_count) != per_count:
                        problems.setdefault(target, ("unsupported", f"{p}/{ev}: 인스턴스마다 단위가 다르다"))
        first = self._read(env)
        fields, avail = [], []
        for target in sorted({t for t, _ in keys}, key=_order):
            if target in problems:          # 소켓의 일부만 열렸으면 합이 틀리므로 그 소켓은 쓰지 않는다
                continue
            bad = [k for op in ("read", "write") for k in keys.get((target, op), []) if k not in first.values]
            if bad or not all((target, op) in keys for op in ("read", "write")):
                problems[target] = ("error", f"첫 읽기 실패: {', '.join(bad) or '읽기·쓰기 짝이 없다'}")
                continue
            for op in ("read", "write"):
                ks = tuple(keys[(target, op)])
                fields.append(Field(self.name, "imc", target, f"dram_{op}", "GBps", "rate", ks, calc="rate",
                                    scale=scale[(target, op)] / GB, scope="dram", direction=None,
                                    dims={"op": op, "pmu": label, "instances": len(ks)},
                                    source=f"{label} {rd if op == 'read' else wr} × {len(ks)}", verified=verified,
                                    topo_ref=target if target.startswith("socket:") else None))
            avail.append(Availability(self.name, target, "ok"))
        for target, (st, why) in sorted(problems.items()):
            if st == "denied":
                why += f" (perf_event_paranoid={env.read('/proc/sys/kernel/perf_event_paranoid', '?')}, " \
                       "0 이하 또는 CAP_PERFMON 필요)"
            avail.append(Availability(self.name, target, st, why))
        used = {k for f in fields for k in f.keys}
        for key, h, _ in [c for c in self.counters if c[0] not in used]:
            env.perf_close(h)
        self.counters = [c for c in self.counters if c[0] in used]
        return fields, avail

    def _read(self, env, clock=None):
        t0 = clock.now() if clock else 0.0
        values, fail = {}, {}
        for key, h, target in self.counters:
            try:
                v, enabled, running = env.perf_read(h)
            except OSError:
                fail[target] = "error"
                continue
            if running < enabled:
                fail[target] = "multiplexed"
                continue
            values[key] = v
        for key, h, target in self.counters:      # 소켓의 한 인스턴스라도 빠지면 그 소켓은 비운다(합이 틀리므로)
            if target in fail:
                values.pop(key, None)
        return Snapshot(t0, clock.now() if clock else 0.0, values, fail)

    def read(self, env, group, clock):
        return self._read(env, clock)

    def stop(self):
        for _, h, _ in self.counters:
            self._env.perf_close(h)
        self.counters = []


def _order(target):
    kind, _, n = target.partition(":")
    return (kind, int(n) if n.isdigit() else 0)
