# Copyright 2026 ACRYL Inc. and the JONATHAN GPUBASE Fabric contributors
# SPDX-License-Identifier: MPL-2.0
#
# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""배치 후보: 작업마다 (GPU 조합, CPU NUMA 노드, 같은 소켓의 메모리 NUMA 노드)를 고르고 CPU 마스크를 정한다.

CPU 마스크는 그 NUMA 노드의 CPU 에서 고정 작업의 좁은 마스크(독점으로 본다)를 뺀 나머지다. 새 작업끼리는 CPU 를
나눌 수 있다. 작업의 CPU 와 메모리를 다른 소켓에 두는 후보는 만들지 않는다. 메모리 정책은 설정 mem_policy
(preferred/bind)로 둔다. NVMe·NIC 는 프로파일의 장치에 고정이다.
"""
import itertools
from dataclasses import dataclass


@dataclass(frozen=True)
class Choice:
    """작업 하나의 배치 선택(마스크를 정하기 전)."""
    gpus: tuple            # BDF
    cpu_numa: str
    cpu_mode: str          # whole(NUMA 노드 전체) | given(고정 작업)
    mem_numa: str | None   # None = 모름(고정 작업의 default 정책)
    mem_policy: str        # preferred | bind | default
    cpus_given: frozenset = frozenset()

    def key(self):
        return f"{','.join(self.gpus)}|{self.cpu_numa}:{self.cpu_mode}|{self.mem_numa}:{self.mem_policy}"


@dataclass(frozen=True)
class Fixed:
    """이미 돌고 있는 작업(상태 파일)."""
    name: str
    choice: Choice


def gpus_needed(demand, jobs_cfg):
    n = (jobs_cfg.get(demand.name) or {}).get("gpus")
    return len(demand.gpus) if n is None else int(n)


def options(node, demand, need, cfg, taken_gpus=()):
    """작업 하나의 선택 목록. taken_gpus 는 고정 작업이 쓰는 GPU(뺀다)."""
    gpus = [g for g in sorted(node.gpus) if g not in set(taken_gpus)]
    combos = list(itertools.combinations(gpus, need)) if need else [()]
    pairs = [(c, m) for c in sorted(node.numa) for m in sorted(node.numa) if same_socket(node, c, m)]
    return [Choice(g, c, "whole", m, cfg["mem_policy"]) for g in combos for c, m in pairs]


def same_socket(node, a, b):
    """두 NUMA 노드가 같은 소켓인가(소켓을 모르면 같은 노드일 때만)."""
    return a == b or (node.socket_of(a) is not None and node.socket_of(a) == node.socket_of(b))


def resolve(node, names, choices, fixed):
    """선택 → 작업별 CPU 마스크. 반환 (masks, 불가 사유 목록).

    고정 작업 마스크는 그대로 두고, 그중 NUMA 노드 CPU 의 일부만 가진 마스크는 독점으로 본다. 새 작업은 그 NUMA
    노드의 CPU 에서 독점 마스크를 뺀 나머지."""
    masks = {}
    reasons = []
    exclusive = {nid: set() for nid in node.numa}
    for f in fixed:
        masks[f.name] = f.choice.cpus_given
        for nid, n in node.numa.items():
            part = f.choice.cpus_given & n.cpus
            if part and part != n.cpus:
                exclusive[nid] |= part
    for name, ch in zip(names, choices):
        rest = node.numa[ch.cpu_numa].cpus - exclusive[ch.cpu_numa]
        if not rest:
            reasons.append(f"CPU 없음: {name} 의 {ch.cpu_numa} 에 남은 CPU 가 없다")
        masks[name] = frozenset(rest)
    return masks, reasons


def baseline_gpu_local(node, names, demands, needs, cfg, taken_gpus=()):
    """기준선 B1: GPU 번호 순서로 빈 GPU, CPU·메모리는 첫 GPU 의 NUMA 노드 전체(preferred). GPU 가 없으면 첫 노드."""
    free = [b for b, g in sorted(node.gpus.items(), key=lambda kv: (kv[1].index is None, kv[1].index, kv[0]))
            if b not in set(taken_gpus)]
    out = []
    first = sorted(node.numa)[0]
    for name in names:
        need = needs[name]
        gs, free = tuple(sorted(free[:need])), free[need:]
        if len(gs) < need:
            return None
        nid = node.gpus[gs[0]].numa if gs and node.gpus[gs[0]].numa else first
        out.append(Choice(gs, nid, "whole", nid, "preferred"))
    return out


def baseline_socket_split(node, names, demands, needs, cfg, taken_gpus=()):
    """기준선 B2: 프로파일 없이 작업을 NUMA 노드에 번갈아(CPU·메모리 함께), GPU 는 B1 과 같다."""
    b1 = baseline_gpu_local(node, names, demands, needs, cfg, taken_gpus)
    if b1 is None:
        return None
    ids = sorted(node.numa)
    return [Choice(c.gpus, ids[i % len(ids)], "whole", ids[i % len(ids)], "preferred") for i, c in enumerate(b1)]


def changes(a, b):
    """두 선택 목록이 다른 항목 수(GPU, CPU 노드, CPU 방식, 메모리 노드)."""
    n = 0
    for x, y in zip(a, b):
        n += (x.gpus != y.gpus) + (x.cpu_numa != y.cpu_numa) + (x.cpu_mode != y.cpu_mode) + (x.mem_numa != y.mem_numa)
    return n
