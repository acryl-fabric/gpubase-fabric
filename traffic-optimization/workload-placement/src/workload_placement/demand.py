# Copyright 2026 ACRYL Inc. and the JONATHAN GPUBASE Fabric contributors
# SPDX-License-Identifier: MPL-2.0
#
# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""작업 수요: 혼자 프로파일(prediction.json)의 자원 행을 장치에서 떼어 역할별 수요로 만든다.

프로파일의 자원 id 는 노드의 실제 장치에 묶여 있다("<노드>/dram:socket:0", "<노드>/gpu_link:<BDF>/in" …).
다른 배치를 평가하려고 수요를 역할(GPU 연산·GPU 링크, 소켓 메모리, CPU 코어, 상주 메모리, NVMe, NIC)로 바꾼다.
NVMe 는 데이터가 있는 장치라 옮기지 않는다. 수요는 배치를 바꿔도 같다고 가정한다(혼자 수요).

"쓴다"는 관측 툴과 같다: 단독 p95 > use_threshold_GBps(유휴 잡음 기준, prediction.json 에 적힌 값).
GPU 연산(SM 활동)은 더할 수 없는 값이라 p50 ≥ gpu_use_sm 으로 본다.
작업의 단계가 여럿이면 자원마다 p95 가 가장 큰 단계를 쓴다.
"""
from dataclasses import dataclass, field

from .inputs import InputError, parse_cpulist

PROC_SIG = "연산 프로세스 수"       # 관측 툴 GPU 연산 행의 신호 이름(signal_base 의 열쇠)
ROLE_NAMES = {"gpu": "GPU 연산", "gpu_link": "GPU 링크", "nic": "네트워크", "dram": "소켓 메모리",
              "nvme": "저장 장치", "cpu": "CPU"}


@dataclass
class Demand:
    name: str
    gpus: list = field(default_factory=list)        # 프로파일에서 쓴 GPU(BDF 정렬)
    gpu: list = field(default_factory=list)         # 위와 같은 순서로 {"sm","in","out"} → (p50, p95)
    dram: tuple = (0.0, 0.0)                         # 소켓 메모리 합 (p50, p95) GB/s
    dram_home: list = field(default_factory=list)   # 프로파일에서 메모리를 쓴 소켓
    dram_split: dict = field(default_factory=dict)  # 소켓 → (p50, p95), 프로파일 그대로(메모리 위치를 모를 때 씀)
    cores: float | None = None                      # 일한 코어 수 p50
    cores_mean: float | None = None                 # 일한 코어 수 평균(일한 집합별 평균의 합)
    cpu_set: frozenset = frozenset()
    cpu_numa: list = field(default_factory=list)
    rss_gib: float | None = None
    anon_gib: float | None = None
    shmem_gib: float | None = None
    nvme: dict = field(default_factory=dict)        # BDF → {"read"|"write": (p50, p95)}
    nic: dict = field(default_factory=dict)         # netdev → {"tx"|"rx": (p50, p95)}
    spec: dict = field(default_factory=dict)        # 자원 id(노드 뺀 것) → 사양 GB/s
    progress: dict | None = None
    ratios: dict = field(default_factory=dict)      # 역할 → 사양 대비 비율(작업 요약)
    main: str | None = None                         # 비율이 가장 큰 역할
    notes: list = field(default_factory=list)

    def cpu_load(self):
        """바쁜 코어 수 추정: max(코어 p50, 코어 평균). 모르면 None."""
        xs = [x for x in (self.cores, self.cores_mean) if x is not None]
        return max(xs) if xs else None


def split_id(rid):
    """'<노드>/<종류>:<나머지>' → (노드, 종류, 나머지). 나머지 끝의 '/방향'은 그대로 둔다."""
    node, sep, rest = rid.partition("/")
    if not sep:
        raise InputError(f"자원 id 에 노드가 없다: {rid}")
    kind, _, tail = rest.partition(":")
    return node, kind, tail


def _uses(item):
    p95, thr = item.get("p95"), item.get("use_threshold_GBps")
    return p95 is not None and thr is not None and p95 > thr


def _pair(item):
    return (item.get("p50") or 0.0, item.get("p95") or 0.0)


def job_names(pred):
    return list((pred.get("jobs") or {}).keys())


def demand_of(pred, job, node, cfg):
    """prediction.json(dict)의 작업 하나 → Demand. node 는 inputs.Node(그 노드의 행만 쓴다)."""
    phases = (pred.get("jobs") or {}).get(job)
    if not phases:
        raise InputError(f"prediction 에 작업 {job} 이 없다")
    meta = pred.get("resources") or {}
    d = Demand(job)
    best = {}                       # 자원 id → (p95, item)
    procs = {}                      # GPU BDF → 연산 프로세스 수(혼자 기준 중앙값)의 단계 최댓값
    other_nodes = set()
    for ph in phases:
        for rid, item in (ph.get("resources") or {}).items():
            nd, kind, tail = split_id(rid)
            if nd != node.name:
                other_nodes.add(nd)
                continue
            if kind == "gpu_compute":
                n = (item.get("signal_base") or {}).get(PROC_SIG)
                if n is not None:
                    procs[tail] = max(n, procs.get(tail, 0.0))
            p95 = item.get("p95")
            if p95 is None:
                continue
            if rid not in best or p95 > best[rid][0]:
                best[rid] = (p95, item)
    if not best:
        raise InputError(f"작업 {job} 의 프로파일에 노드 {node.name} 의 자원 행이 없다"
                         + (f"(다른 노드: {', '.join(sorted(other_nodes))})" if other_nodes else ""))
    if other_nodes:
        d.notes.append(f"다른 노드의 행은 쓰지 않음: {', '.join(sorted(other_nodes))}")

    gpu = {}
    dram = {}
    for rid, (_, item) in best.items():
        _, kind, tail = split_id(rid)
        m = meta.get(rid) or {}
        spec = m.get("rated_GBps") or m.get("spec_GBps") or item.get("rated_GBps") or item.get("spec_GBps")
        key = rid.partition("/")[2]
        if spec:
            d.spec[key] = spec
        if kind == "gpu_compute":
            g = gpu.setdefault(tail, {"sm": (0.0, 0.0), "in": (0.0, 0.0), "out": (0.0, 0.0), "used": False})
            g["sm"] = _pair(item)
            g["used"] |= (item.get("p50") or 0.0) >= cfg["gpu_use_sm"]
        elif kind == "gpu_link":
            bdf, _, direction = tail.rpartition("/")
            g = gpu.setdefault(bdf, {"sm": (0.0, 0.0), "in": (0.0, 0.0), "out": (0.0, 0.0), "used": False})
            if _uses(item) and direction in ("in", "out"):
                g[direction] = _pair(item)
                g["used"] = True
        elif kind == "dram" and _uses(item):
            dram[tail] = _pair(item)
        elif kind == "nvme" and _uses(item):
            bdf, _, direction = tail.rpartition("/")
            d.nvme.setdefault(bdf, {})[direction] = _pair(item)
        elif kind == "nic_line" and _uses(item):
            nd, _, direction = tail.rpartition("/")
            d.nic.setdefault(nd, {})[direction] = _pair(item)
    if not any(g["used"] for g in gpu.values()) and not any(
            (it.get("p50") is not None) for rid, (_, it) in best.items() if split_id(rid)[1] == "gpu_compute"):
        # SM 활동이 없는 프로파일(GPU 지표 꺼짐): 프로세스 수로만 — 다른 사용자의 프로세스가 섞일 수 있다
        for b, n in procs.items():
            if n >= 1:
                gpu.setdefault(b, {"sm": (0.0, 0.0), "in": (0.0, 0.0), "out": (0.0, 0.0), "used": False})["used"] = True
                d.notes.append(f"GPU {b}: SM 활동이 없어 연산 프로세스 수로만 사용을 판단")
    d.gpus = sorted(b for b, g in gpu.items() if g["used"])
    d.gpu = [{k: gpu[b][k] for k in ("sm", "in", "out")} for b in d.gpus]
    d.dram_home = sorted(dram)
    d.dram_split = dict(dram)
    d.dram = (sum(x[0] for x in dram.values()), sum(x[1] for x in dram.values()))

    cpu_ph = max((ph for ph in phases if ph.get("cpu")), key=lambda p: p["cpu"].get("cores_p50") or 0.0, default=None)
    if cpu_ph:
        c = cpu_ph["cpu"]
        d.cores = c.get("cores_p50")
        ms = [s.get("cores") for s in c.get("sets") or []]
        d.cores_mean = sum(ms) if ms and None not in ms else None
        d.cpu_set = frozenset().union(*[parse_cpulist(s.get("cpus")) for s in c.get("sets") or []])
        d.cpu_numa = node.numa_of_cpus(d.cpu_set)
    else:
        d.notes.append("CPU 집합을 모름(작업 감싸기 정보 없음)")
    for ph in phases:
        mem = ph.get("memory") or {}
        for attr, key in (("rss_gib", "rss_gib_max"), ("anon_gib", "rss_anon_gib_max"), ("shmem_gib", "rss_shmem_gib_max")):
            v = mem.get(key)
            if v is not None:
                setattr(d, attr, max(v, getattr(d, attr) or 0.0))
    if d.rss_gib is None:
        d.notes.append("상주 메모리를 모름 → 메모리 용량 점검에서 뺌")
    run = next((ph for ph in phases if ph.get("phase") == "run"), phases[0])
    d.progress = run.get("progress")
    _summarize(d, node)
    return d


def _summarize(d, node):
    """작업 요약(계획서의 '연산–통신 비율'): 역할마다 사양 대비 비율, 가장 큰 것이 주 사용 자원."""
    r = {}
    if d.gpu:
        r["gpu"] = max(g["sm"][0] for g in d.gpu)
        links = [g[k][0] / d.spec[f"gpu_link:{b}/{k}"] for b, g in zip(d.gpus, d.gpu) for k in ("in", "out")
                 if d.spec.get(f"gpu_link:{b}/{k}")]
        if links:
            r["gpu_link"] = max(links)
    nic = [v[0] / d.spec[f"nic_line:{nd}/{k}"] for nd, dirs in d.nic.items() for k, v in dirs.items()
           if d.spec.get(f"nic_line:{nd}/{k}")]
    if nic:
        r["nic"] = max(nic)
    dram = [d.spec[f"dram:{s}"] for s in d.dram_home if d.spec.get(f"dram:{s}")]
    if dram:
        r["dram"] = d.dram[0] / min(dram)
    nv = [sum(v[0] for v in dirs.values()) / d.spec[f"nvme:{b}/read"] for b, dirs in d.nvme.items()
          if d.spec.get(f"nvme:{b}/read")]
    if nv:
        r["nvme"] = max(nv)
    if d.cores is not None and d.cpu_numa:
        per = min(len(node.numa[n].cpus) for n in d.cpu_numa)
        r["cpu"] = d.cores / per if per else 0.0
    d.ratios = r
    d.main = max(r, key=r.get) if r and max(r.values()) > 0 else None
