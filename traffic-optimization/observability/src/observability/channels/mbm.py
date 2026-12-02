# Copyright 2026 ACRYL Inc. and the JONATHAN GPUBASE Fabric contributors
# SPDX-License-Identifier: MPL-2.0
#
# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""코어가 만든 메모리 트래픽을 소켓(L3 도메인)별로: resctrl MBM(Memory Bandwidth Monitoring).

Intel RDT·AMD PQoS 의 기능을 리눅스 resctrl 파일 시스템으로 읽는다. 커널 공통 인터페이스라 CPU 별 표가 없다.
- mbm_total_bytes: 그 도메인의 코어가 메모리로 보낸 트래픽(읽기와 writeback) 전부.
- mbm_local_bytes: 그 가운데 같은 소켓 메모리로 간 것. total − local 이 원격(다른 소켓 메모리) 트래픽이다.
- 요청한 쪽(코어가 있는 소켓)으로 센다. 장치 DMA(GPU·NVMe·NIC)는 세지 않는다. DRAM 쪽 총량은 memory 채널
  (메모리 컨트롤러 카운터)이 본다. 둘은 보는 자리가 달라 합하거나 빼지 않는다.

선택 채널이다. resctrl 은 root 가 마운트해야 한다(`mount -t resctrl resctrl /sys/fs/resctrl`, 재부팅하면 풀림).
마운트가 없거나 CPU 가 MBM 을 지원하지 않으면 열을 만들지 않고 이유를 남긴다. 값 읽기는 일반 사용자도 된다.

노드 전체 값: 기본 그룹(/sys/fs/resctrl/mon_data, 자기 모니터링 그룹 포함)과 관리자가 만든 다른 제어 그룹
(/sys/fs/resctrl/<그룹>/mon_data)을 모두 더한다. 커널이 제어 그룹의 mon_data 를 그 아래 모니터링 그룹까지
합해 주므로 이중으로 세지 않는다. 그룹이 새로 생기면 0 부터 세므로 합이 이어지고, 없어지면 합이 줄어 그 틱은
리셋(빈 값)이 된 뒤 다음 틱부터 다시 맞는다. 값이 숫자가 아니면(Unavailable, Error, Unassigned) 그 소켓 값은
그 틱에 빈다.

도메인 mon_L3_XX 의 XX 는 L3 캐시 id 다. 그 id 를 가진 CPU 의 physical_package_id 로 소켓을 정한다.
"""
import re

from .base import Availability, Channel, Field, Snapshot

RESCTRL = "/sys/fs/resctrl"
SYS_CPU = "/sys/devices/system/cpu"
EVENTS = (("total", "mbm_total_bytes"), ("local", "mbm_local_bytes"))
SKIP = {"info", "mon_data", "mon_groups"}


def _domain_sockets(env, ids):
    """L3 캐시 id → 소켓 id. CPU 를 차례로 보며 index3 id 가 맞는 첫 CPU 의 패키지."""
    out, want = {}, set(ids)
    for name in env.listdir(SYS_CPU) or []:
        if not re.match(r"^cpu\d+$", name) or not want:
            continue
        cid = env.read_int(f"{SYS_CPU}/{name}/cache/index3/id")
        if cid in want:
            pkg = env.read_int(f"{SYS_CPU}/{name}/topology/physical_package_id")
            if pkg is not None and pkg >= 0:
                out[cid] = f"socket:{pkg}"
            want.discard(cid)
    return out


class MbmChannel(Channel):
    name = "mbm"

    def __init__(self):
        self.domains = []          # (도메인 디렉터리 이름, 대상)

    def groups(self, mode):
        return {"mbm": 0}

    def _group_dirs(self, env):
        """mon_data 를 가진 그룹들: 기본 그룹 + 최상위 제어 그룹."""
        dirs = [RESCTRL]
        for name in env.listdir(RESCTRL) or []:
            if name not in SKIP and env.isdir(f"{RESCTRL}/{name}/mon_data"):
                dirs.append(f"{RESCTRL}/{name}")
        return dirs

    def probe(self, env, topo, mode):
        node = lambda st, why: ([], [Availability(self.name, "node", st, why)])
        if not env.isdir(f"{RESCTRL}/info"):
            if env.isdir(RESCTRL):
                return node("unsupported", "resctrl 이 마운트되지 않았다(root: mount -t resctrl resctrl /sys/fs/resctrl)")
            return node("unsupported", "커널에 resctrl 이 없다")
        feats = (env.read(f"{RESCTRL}/info/L3_MON/mon_features") or "").split()
        events = [(op, ev) for op, ev in EVENTS if ev in feats]
        if not events:
            return node("unsupported", "CPU 가 메모리 대역폭 모니터링(MBM)을 지원하지 않는다(L3_MON 에 mbm 이벤트 없음)")
        doms = [d for d in env.listdir(f"{RESCTRL}/mon_data") or [] if re.match(r"^mon_L3_\d+$", d)]
        if not doms:
            return node("unsupported", "mon_data 에 L3 도메인이 없다")
        sock = _domain_sockets(env, [int(d.rsplit("_", 1)[1]) for d in doms])
        vendor = "GenuineIntel" if "GenuineIntel" in (env.read("/proc/cpuinfo") or "")[:4096] else "other"
        self.domains = [(d, sock.get(int(d.rsplit("_", 1)[1]), f"l3:{int(d.rsplit('_', 1)[1])}")) for d in doms]
        first = self._read(env)
        fields, avail = [], []
        for d, target in self.domains:
            if target in first.fail:
                st = first.fail[target]
                avail.append(Availability(self.name, target, st, f"{d} 첫 읽기: {st}"))
                continue
            for op, ev in events:
                fields.append(Field(self.name, "mbm", target, f"mbm_{op}", "GBps", "rate", (f"mbm:{d}:{ev}",),
                                    calc="rate", scale=1e-9, scope="core_memory_traffic", direction=None,
                                    dims={"op": op, "domain": d, "counts": "core requests (no device DMA)"},
                                    source=f"resctrl {ev} ({d}, 모든 그룹 합)",
                                    verified="measured" if vendor == "GenuineIntel" else "documented",
                                    topo_ref=target if target.startswith("socket:") else None))
            avail.append(Availability(self.name, target, "ok"))
        self._events = events
        return fields, avail

    def _read(self, env, clock=None):
        t0 = clock.now() if clock else 0.0
        values, fail = {}, {}
        groups = self._group_dirs(env)
        for d, target in self.domains:
            for op, ev in getattr(self, "_events", EVENTS):
                total, bad = 0, None
                for g in groups:
                    st, text = env.read_status(f"{g}/mon_data/{d}/{ev}")
                    if st != "ok" or not (text or "").strip().isdigit():
                        bad = st if st != "ok" else "unavailable"
                        break
                    total += int(text)
                if bad:
                    fail[target] = bad
                else:
                    values[f"mbm:{d}:{ev}"] = total
        for d, target in self.domains:          # 한 이벤트라도 못 읽은 소켓은 그 틱에 통째로 비운다
            if target in fail:
                for _, ev in EVENTS:
                    values.pop(f"mbm:{d}:{ev}", None)
        return Snapshot(t0, clock.now() if clock else 0.0, values, fail)

    def read(self, env, group, clock):
        return self._read(env, clock)
