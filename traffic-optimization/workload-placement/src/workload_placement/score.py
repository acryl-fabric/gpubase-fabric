# Copyright 2026 ACRYL Inc. and the JONATHAN GPUBASE Fabric contributors
# SPDX-License-Identifier: MPL-2.0
#
# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""배치 하나(작업마다 선택과 CPU 마스크)의 예상 사용률과 제약.

예상 사용률은 자원마다 (그 자원을 쓰는 작업들의 혼자 값 합 + 배경) / 사양이다.
- 더하는 자원: 소켓 메모리, GPU PCIe 링크, NVMe, NIC 회선(방향별). 혼자 값은 p95다.
- 소켓 CPU: 작업마다 바쁜 코어 max(코어 p50, 코어 평균)의 합 / 소켓의 물리 코어. 마스크가 여러 소켓에 걸치면
  CPU 수 비율로 나눈다.
사양을 모르는 자원은 점수에서 빼고 따로 보인다. 저하량을 예측하지 않는다.

제약(어기면 그 배치는 불가): GPU 하나에 작업 하나, 새 작업의 CPU 와 메모리는 같은 소켓, 새 작업의 메모리를
받는 NUMA 노드마다 상주 메모리 합 ≤ mem_capacity_share × 노드 메모리.
"""
import statistics
from collections import defaultdict
from dataclasses import dataclass, field

from .demand import split_id
from .inputs import parse_cpulist

ADDITIVE = ("gpu_link", "dram", "nvme", "nic_line")
ZERO = (0.0, 0.0)


@dataclass
class Context:
    """평가에 쓰는 노드 사실: 사양(자원 id → (GB/s, 출처)), 배경(자원 id → GB/s), CPU → 물리 코어(짝 묶음 번호)."""
    node: object
    specs: dict
    background: dict
    core_of: dict = field(default_factory=dict)

    def cores(self, cpus):
        """CPU 집합의 물리 코어 수. 짝 정보가 없는 CPU 는 하나가 코어 하나."""
        return len({self.core_of.get(c, ("cpu", c)) for c in cpus})


def context(node, pred):
    specs, bgs = {}, defaultdict(list)
    for rid, m in (pred.get("resources") or {}).items():
        nd, _, _ = split_id(rid)
        if nd != node.name:
            continue
        key = rid.partition("/")[2]
        if m.get("rated_GBps"):
            specs[key] = (m["rated_GBps"], "rated")
        elif m.get("spec_GBps"):
            specs[key] = (m["spec_GBps"], m.get("spec_source") or "spec")
    for b, g in node.gpus.items():
        for k in ("in", "out"):
            if f"gpu_link:{b}/{k}" not in specs and g.link_GBps:
                specs[f"gpu_link:{b}/{k}"] = (g.link_GBps, "topology link cap_GBps")
    for nd, p in node.ports.items():
        for k in ("tx", "rx"):
            if f"nic_line:{nd}/{k}" not in specs and p.line_GBps:
                specs[f"nic_line:{nd}/{k}"] = (p.line_GBps, "netdev line")
    for phases in (pred.get("jobs") or {}).values():
        for ph in phases:
            for rid, it in (ph.get("resources") or {}).items():
                if rid.partition("/")[0] == node.name and it.get("background") not in (None, 0):
                    bgs[rid.partition("/")[2]].append(it["background"])
    core_of = {c: (nid, i) for nid, n in node.numa.items() for i, g in enumerate(n.smt or ()) for c in parse_cpulist(g)}
    return Context(node, specs, {k: statistics.median(v) for k, v in bgs.items()}, core_of)


def socket_of_cpus(node, cpus):
    """CPU 집합이 한 소켓 안이면 그 소켓, 아니면 None."""
    socks = {node.socket_of(n) for n in node.numa_of_cpus(cpus)}
    return socks.pop() if len(socks) == 1 else None


def loads(ctx, names, choices, demands):
    """물리 자원 id → [(작업, p50, p95)]. GPU 연산(gpu:BDF)은 SM 활동이다."""
    node = ctx.node
    users = defaultdict(list)
    for name, ch in zip(names, choices):
        d = demands[name]
        for i, b in enumerate(ch.gpus):
            g = d.gpu[i] if i < len(d.gpu) else {"sm": ZERO, "in": ZERO, "out": ZERO}
            users[f"gpu:{b}"].append((name, *g["sm"]))
            for k in ("in", "out"):
                if g[k][1] > 0:
                    users[f"gpu_link:{b}/{k}"].append((name, *g[k]))
        if ch.mem_numa is not None:
            if d.dram[1] > 0:
                users[f"dram:{node.socket_of(ch.mem_numa)}"].append((name, *d.dram))
        else:                                   # 메모리 위치를 모름: 프로파일의 소켓 그대로
            for s, v in d.dram_split.items():
                users[f"dram:{s}"].append((name, *v))
        for b, dirs in d.nvme.items():
            for k, v in dirs.items():
                users[f"nvme:{b}/{k}"].append((name, *v))
        for nd, dirs in d.nic.items():
            for k, v in dirs.items():
                users[f"nic_line:{nd}/{k}"].append((name, *v))
    return users


def utilization(ctx, names, choices, masks, demands):
    """→ (자원 id → 항목, 사양 모르는 자원 id → 항목). 항목 = ratio(사양 모름이면 None), total, spec, 작업별 값."""
    node = ctx.node
    use, unknown = {}, {}
    for key, us in loads(ctx, names, choices, demands).items():
        if key.partition(":")[0] not in ADDITIVE:
            continue
        bg = ctx.background.get(key, 0.0)
        total = sum(u[2] for u in us) + bg
        spec, src = ctx.specs.get(key, (None, None))
        it = {"total": total, "background": bg, "spec": spec, "spec_source": src, "unit": "GB/s p95",
              "jobs": {u[0]: u[2] for u in us}, "ratio": total / spec if spec else None}
        (use if spec else unknown)[key] = it
    socks = defaultdict(set)
    for nid, n in node.numa.items():
        socks[node.socket_of(nid)] |= n.cpus
    busy = defaultdict(dict)
    for name in names:
        m, load = masks.get(name) or frozenset(), demands[name].cpu_load()
        if not m or not load:
            continue
        for s, cpus in socks.items():
            part = len(m & cpus) / len(m)
            if part:
                busy[s][name] = load * part
    for s, js in sorted(busy.items()):
        cores = ctx.cores(socks[s])
        total = sum(js.values())
        use[f"cpu:{s}"] = {"total": total, "background": 0.0, "spec": cores, "spec_source": "socket physical cores",
                           "unit": "바쁜 코어", "jobs": js, "ratio": total / cores}
    return use, unknown


def vector(use):
    """예상 사용률을 큰 것부터 늘어놓은 벡터(소수 여섯째 자리, 0 뺌). 작을수록 앞이고 사전식으로 견준다."""
    return tuple(x for x in sorted((round(u["ratio"], 6) for u in use.values()), reverse=True) if x > 0)


def ordered(use):
    """예상 사용률이 큰 자원부터(같으면 자원 id 순)."""
    return sorted(use.items(), key=lambda kv: (-round(kv[1]["ratio"], 6), kv[0]))


def violations(node, names, choices, masks, demands, cfg, new):
    """제약 위반 목록. new 는 새로 놓는 작업 이름(고정 작업의 자리는 이미 정해져 있어 CPU·메모리 소켓을 보지 않는다)."""
    out = []
    by_gpu = defaultdict(list)
    for name, ch in zip(names, choices):
        for b in ch.gpus:
            by_gpu[b].append(name)
    for b, js in sorted(by_gpu.items()):
        if len(js) >= 2:
            out.append(f"GPU 나눔: {node.gpu_name(b)} 에 {', '.join(sorted(js))}")
    for name, ch in zip(names, choices):
        if name in new and ch.mem_numa is not None:
            cs = socket_of_cpus(node, masks.get(name) or ())
            if cs is not None and cs != node.socket_of(ch.mem_numa):
                out.append(f"CPU·메모리 다른 소켓: {name}")
    total, recv = defaultdict(float), set()
    for name, ch in zip(names, choices):
        nid = ch.mem_numa or (node.numa_of_cpus(masks.get(name) or ()) or [None])[0]
        if nid is None:
            continue
        if name in new:
            recv.add(nid)
        if demands[name].rss_gib is not None:
            total[nid] += demands[name].rss_gib
    share = cfg["mem_capacity_share"]
    for nid in sorted(recv):
        cap = node.numa[nid].mem_gib
        if cap and total[nid] > share * cap:
            out.append(f"메모리 용량: {nid} 상주 합 {total[nid]:.0f} > {share:g} × {cap:.0f} GiB")
    return out


def sock_name(sid):
    return f"소켓{sid.split(':', 1)[1]}" if isinstance(sid, str) and sid.startswith("socket:") else str(sid)


def resource_name(key, node):
    """자원 id → 사람이 보는 이름(GPU0 PCIe 링크 TX, nvme0 읽기, 소켓0 메모리, 소켓0 CPU, NIC eth0 회선 TX).
    방향은 장치 기준."""
    kind, _, rest = key.partition(":")
    dev, _, direction = rest.rpartition("/") if "/" in rest else (rest, "", "")
    if kind == "gpu_link":
        return f"{node.gpu_name(dev)} PCIe 링크 {({'out': 'TX', 'in': 'RX'}).get(direction, direction)}"
    if kind == "nvme":
        return f"{node.nvme_name(dev)} {({'read': '읽기', 'write': '쓰기'}).get(direction, direction)}"
    if kind == "dram":
        return f"{sock_name(rest)} 메모리"
    if kind == "cpu":
        return f"{sock_name(rest)} CPU"
    if kind == "nic_line":
        return f"NIC {dev.split(':', 1)[-1]} 회선 {direction.upper()}"
    return key
