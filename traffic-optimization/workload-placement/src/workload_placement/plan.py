# Copyright 2026 ACRYL Inc. and the JONATHAN GPUBASE Fabric contributors
# SPDX-License-Identifier: MPL-2.0
#
# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""사전 배치(plan): 후보 전수(또는 탐욕) → 제약 → 예상 사용률 정렬 → 선택·차선 또는 배치 불가.

정렬 열쇠(작을수록 앞): 자원별 예상 사용률을 큰 것부터 늘어놓은 벡터(사전식, 가장 붐비는 자원이 가장 덜
붐비는 배치가 앞), 기준선 B1 에서 바꾼 항목 수, 배정 문자열. 점수 하나로 섞지 않는다.
"""
import itertools
import time
from collections import Counter

from . import VERSION
from .candidates import (Choice, Fixed, baseline_gpu_local, baseline_socket_split, changes, gpus_needed, options,
                         resolve)
from .demand import ROLE_NAMES, demand_of, job_names
from .inputs import SCHEMAS, InputError, format_cpulist, node_from_topology, parse_cpulist
from .score import context, ordered, resource_name, utilization, vector, violations

JOB_KEYS = ("gpus",)   # jobs.json 에서 작업마다 쓸 수 있는 키
STATE_POLICIES = ("bind", "preferred", "default")


def fixed_from_state(node, state):
    """state.json(dict) → [Fixed]. 상태는 적용이 확인된 배치다. 형식이 틀리면 InputError."""
    if state.get("node") not in (None, node.name):
        raise InputError(f"상태 파일의 노드 {state.get('node')} 가 토폴로지 노드 {node.name} 와 다르다")
    jobs = state.get("jobs") or {}
    if not isinstance(jobs, dict):
        raise InputError("상태 파일: jobs 가 작업 이름 → 객체 형식이 아니다")
    out = []
    for name, j in sorted(jobs.items()):
        if not isinstance(j, dict):
            raise InputError(f"상태 파일: {name} 이 객체가 아니다")
        cpu_text, refs, mem = j.get("cpus") or "", j.get("gpus") or [], j.get("mem") or {}
        if not isinstance(cpu_text, str):
            raise InputError(f"상태 파일: {name} 의 cpus 가 CPU 목록 문자열이 아니다")
        if not isinstance(refs, list):
            raise InputError(f"상태 파일: {name} 의 gpus 가 목록이 아니다")
        if not isinstance(mem, dict):
            raise InputError(f"상태 파일: {name} 의 mem 이 객체가 아니다")
        cpus = parse_cpulist(cpu_text)
        if not cpus:
            raise InputError(f"상태 파일: {name} 의 cpus 가 없다")
        gpus = []
        for ref in refs:
            b = node.gpu_ref(ref)               # BDF 또는 이름(GPU0)
            if b is None:
                raise InputError(f"상태 파일: {name} 의 GPU {ref} 가 토폴로지에 없다")
            gpus.append(b)
        gpus = tuple(sorted(gpus))
        policy = mem.get("policy") or "default"
        if policy not in STATE_POLICIES:
            raise InputError(f"상태 파일: {name} 의 메모리 정책 {policy!r} 를 모른다({'·'.join(STATE_POLICIES)})")
        mem_numa = None
        if policy != "default" and mem.get("node") is not None:
            try:
                mem_numa = f"numa:{int(mem['node'])}"
            except (TypeError, ValueError) as e:
                raise InputError(f"상태 파일: {name} 의 메모리 노드 {mem['node']!r} 가 번호가 아니다") from e
        if mem_numa is not None and mem_numa not in node.numa:
            raise InputError(f"상태 파일: {name} 의 메모리 노드 {mem_numa} 가 토폴로지에 없다")
        cpu_numa = (node.numa_of_cpus(cpus) or [None])[0]
        out.append(Fixed(name, Choice(gpus, cpu_numa, "given", mem_numa, policy, frozenset(cpus))))
    return out


class Engine:
    """한 노드·한 프로파일 묶음에서 배치를 평가한다."""

    def __init__(self, topo, pred, cfg, jobs_cfg=None):
        self.node = node_from_topology(topo)
        self.pred = pred
        self.cfg = cfg
        self.jobs_cfg = jobs_cfg or {}
        for name, v in self.jobs_cfg.items():
            bad = sorted(set(v or {}) - set(JOB_KEYS))
            if bad:
                raise InputError(f"jobs: {name} 의 모르는 키 {', '.join(bad)}")
        self.ctx = context(self.node, pred)
        self.demands = {}

    def demand(self, name):
        if name not in self.demands:
            self.demands[name] = demand_of(self.pred, name, self.node, self.cfg)
        return self.demands[name]

    def score(self, fixed, names, choices, base=None):
        """→ dict(names, choices, masks, hard, use, unknown, vector, moved, key)."""
        all_names = [f.name for f in fixed] + list(names)
        all_choices = [f.choice for f in fixed] + list(choices)
        masks, reasons = resolve(self.node, list(names), list(choices), fixed)
        hard = reasons + violations(self.node, all_names, all_choices, masks, self.demands, self.cfg, set(names))
        use, unknown = utilization(self.ctx, all_names, all_choices, masks, self.demands)
        vec = vector(use)
        moved = changes(choices, base) if base else 0
        key = (vec, moved, "/".join(c.key() for c in choices))
        return {"names": all_names, "choices": dict(zip(all_names, all_choices)), "masks": masks, "hard": hard,
                "use": use, "unknown": unknown, "vector": vec, "moved": moved, "key": key}


def _greedy(engine, fixed, names, opts, base):
    """수요가 큰 작업부터 하나씩: 앞서 놓은 작업을 고정한 채 가장 좋은 선택."""
    order = sorted(range(len(names)), key=lambda i: -(engine.demands[names[i]].dram[1] + (engine.demands[names[i]].cores or 0)))
    placed_n, placed_c = [], []
    tried = 0
    for i in order:
        best = None
        for ch in opts[i]:
            tried += 1
            s = engine.score(fixed, placed_n + [names[i]], placed_c + [ch])
            if s["hard"]:
                continue
            if best is None or s["key"] < best[0]:
                best = (s["key"], ch)
        if best is None:
            return None, tried
        placed_n.append(names[i])
        placed_c.append(best[1])
    by = dict(zip(placed_n, placed_c))
    return [by[n] for n in names], tried


def plan(topo, pred, names=None, state=None, jobs_cfg=None, cfg=None, top=3, paths=None):
    from .config import DEFAULTS
    cfg = cfg or DEFAULTS
    eng = Engine(topo, pred, cfg, jobs_cfg)
    node = eng.node
    fixed = fixed_from_state(node, state) if state else []
    fixed_names = {f.name for f in fixed}
    all_jobs = job_names(pred)
    names = list(names) if names else [n for n in all_jobs if n not in fixed_names]
    for n in names:
        if n in fixed_names:
            raise InputError(f"{n} 는 이미 상태 파일에 있다(고정 작업)")
    if not names:
        raise InputError("놓을 작업이 없다")
    for n in list(names) + [f.name for f in fixed]:
        eng.demand(n)
    needs = {n: gpus_needed(eng.demands[n], eng.jobs_cfg) for n in names}
    notes = list(node.notes)
    for n in names:
        if (eng.jobs_cfg.get(n) or {}).get("gpus") is None:
            notes.append(f"{n}: GPU 수를 프로파일에서 씀({needs[n]}개) — jobs.json 의 gpus 로 정할 수 있음")
    if not any(node.numa[x].smt for x in node.numa):
        notes.append("토폴로지에 하이퍼스레드 짝 묶음(smt)이 없다 → 소켓 CPU 사용률의 분모를 CPU 수로 셈"
                     "(하이퍼스레드가 켜진 노드면 사용률이 절반쯤으로 나온다)")
    for n in list(names) + [f.name for f in fixed]:
        d = eng.demands[n]
        if d.cpu_load() is None:
            notes.append(f"{n}: 바쁜 코어를 모름 → 소켓 CPU 사용률에 넣지 않음")
        if d.rss_gib is None:
            notes.append(f"{n}: 상주 메모리를 모름 → 메모리 용량 제약에 넣지 않음")
    taken = [b for f in fixed for b in f.choice.gpus]
    opts = [options(node, eng.demands[n], needs[n], cfg, taken) for n in names]
    b1 = baseline_gpu_local(node, names, eng.demands, needs, cfg, taken)
    b2 = baseline_socket_split(node, names, eng.demands, needs, cfg, taken)
    total = 1
    for o in opts:
        total *= len(o)
    exhaustive = total <= cfg["max_candidates"]
    feasible, reasons, tried = [], Counter(), 0
    if exhaustive:
        for combo in itertools.product(*opts):
            tried += 1
            s = eng.score(fixed, names, combo, b1)
            if s["hard"]:
                reasons.update({h.split(":")[0] for h in s["hard"]})      # 후보마다 사유 종류 한 번
                continue
            feasible.append(s)
        feasible.sort(key=lambda s: s["key"])
    else:
        notes.append(f"후보 {total}개가 한도 {cfg['max_candidates']} 를 넘어 수요 큰 작업부터 하나씩 놓음(탐색 불완전)")
        combo, tried = _greedy(eng, fixed, names, opts, b1)
        if combo:
            feasible = [eng.score(fixed, names, combo, b1)]
    out = {
        "schema": SCHEMAS["plan"], "tool_version": VERSION, "created_ms": int(time.time() * 1000),
        "inputs": paths or {}, "node": node.name, "config": cfg,
        "jobs": {n: job_summary(eng.demands[n], needs.get(n), node) for n in names},
        "fixed": {f.name: job_summary(eng.demands[f.name], len(f.choice.gpus), node) for f in fixed},
        "search": {"candidates": total, "evaluated": tried, "feasible": len(feasible) if exhaustive else None,
                   "exhaustive": exhaustive, "infeasible": dict(reasons)},
        "result": "선택" if feasible else "배치 불가",
        "chosen": None, "runner_up": None, "diff": None, "alternatives": [],
        "baselines": {}, "target": None, "notes": notes,
    }
    if feasible:
        out["chosen"] = render(eng, feasible[0])
        if len(feasible) > 1:
            out["runner_up"] = render(eng, feasible[1])
            out["diff"] = diff(eng, feasible[0], feasible[1])
        out["alternatives"] = [render(eng, s, brief=True) for s in feasible[2:top + 1]]
        out["target"] = target(node, feasible[0])
    for label, base in (("B1", b1), ("B2", b2)):
        if base is None:
            out["baselines"][label] = {"result": "GPU 부족"}
            continue
        s = eng.score(fixed, names, base, b1)
        r = render(eng, s)
        r["hard"] = s["hard"]
        out["baselines"][label] = r
    return out


def job_summary(d, need, node=None):
    gpu = [{"bdf": b, "name": node.gpu_name(b) if node else f"GPU {b}", "sm_p50": round(g["sm"][0], 3), "in_p50_GBps": round(g["in"][0], 3),
            "out_p50_GBps": round(g["out"][0], 3)} for b, g in zip(d.gpus, d.gpu)]
    return {"gpus_needed": need, "profile_gpus": gpu, "dram_p50_GBps": round(d.dram[0], 3),
            "dram_p95_GBps": round(d.dram[1], 3), "cores_p50": d.cores, "cores_mean": d.cores_mean, "rss_gib": d.rss_gib,
            "nvme": {b: {k: round(v[0], 3) for k, v in dirs.items()} for b, dirs in d.nvme.items()},
            "nic": {nd: {k: round(v[0], 3) for k, v in dirs.items()} for nd, dirs in d.nic.items()},
            "ratios": {k: round(v, 3) for k, v in d.ratios.items()}, "main": d.main,
            "main_name": ROLE_NAMES.get(d.main), "denominators_GBps": d.spec,
            "progress": d.progress, "notes": d.notes}


def hints(node, ch, mask, demand):
    parts, notes = [], []
    if ch.gpus:
        idx = [node.gpus[b].index for b in ch.gpus]
        if all(i is not None for i in idx):
            parts.append(f"CUDA_DEVICE_ORDER=PCI_BUS_ID CUDA_VISIBLE_DEVICES={','.join(str(i) for i in idx)}")
        else:
            notes.append(f"GPU 번호를 모름: BDF {', '.join(ch.gpus)} 로 실행 환경에서 번호를 확인")
    hcas = []
    for nd in demand.nic:
        p = node.ports.get(nd)
        if p:
            hcas.append(f"{p.device}:{p.rdma.rpartition('/')[2]}")
    if hcas:
        parts.append(f"NCCL_IB_HCA={','.join(hcas)}")
        notes.append("NIC 는 프로파일의 포트 그대로(상대 노드 도달성은 확인 안 함)")
    if mask and ch.mem_numa:
        pol = "--membind" if ch.mem_policy == "bind" else "--preferred"
        parts.append(f"numactl --physcpubind={format_cpulist(mask)} {pol}={node.numa[ch.mem_numa].node}")
    return {"command": " ".join(parts + ["<명령>"]), "notes": notes}


def usage(eng, s, top=None):
    """예상 사용률이 큰 자원부터: 이름, 사용률, 합, 사양, 작업별 혼자 값."""
    out = []
    for key, u in ordered(s["use"])[:top]:
        if round(u["ratio"], 6) <= 0:
            break
        out.append({"resource": key, "name": resource_name(key, eng.node), "ratio": round(u["ratio"], 3),
                    "total": round(u["total"], 3), "spec": u["spec"], "spec_source": u["spec_source"],
                    "background": round(u["background"], 3), "unit": u["unit"],
                    "jobs": {n: round(v, 3) for n, v in sorted(u["jobs"].items(), key=lambda kv: (-kv[1], kv[0]))}})
    return out


def render(eng, s, brief=False):
    node = eng.node
    jobs = {}
    for name in s["names"]:
        ch = s["choices"][name]
        mask = s["masks"].get(name) or ch.cpus_given
        j = {"gpus": list(ch.gpus), "gpu_index": [node.gpus[b].index for b in ch.gpus],
             "gpu_names": [node.gpu_name(b) for b in ch.gpus], "cpu_numa": ch.cpu_numa,
             "cpu_mode": ch.cpu_mode, "cpus": format_cpulist(mask), "cpu_count": len(mask),
             "mem_numa": ch.mem_numa, "mem_policy": ch.mem_policy}
        if ch.cpu_mode != "given":
            j["hints"] = hints(node, ch, mask, eng.demands[name])
        jobs[name] = j
    u = usage(eng, s, 3 if brief else None)
    r = {"jobs": jobs, "busiest": u[0] if u else None, "vector": list(s["vector"]), "moved_from_B1": s["moved"]}
    if not brief:
        r["usage"] = u
        r["unknown_spec"] = [{"resource": k, "name": resource_name(k, node), "total": round(v["total"], 3),
                              "jobs": sorted(v["jobs"])} for k, v in sorted(s["unknown"].items())]
    return r


def diff(eng, a, b):
    """선택과 차선의 차이: 배정이 다른 작업, 처음 갈린 곳(벡터의 몇 번째 자원, 또는 B1 에서 바꾼 항목 수)."""
    moved = [n for n in a["choices"] if a["choices"][n] != b["choices"].get(n) or a["masks"].get(n) != b["masks"].get(n)]
    ua, ub = ordered(a["use"]), ordered(b["use"])
    va, vb = a["vector"], b["vector"]
    for i in range(max(len(va), len(vb))):
        x = va[i] if i < len(va) else 0.0
        y = vb[i] if i < len(vb) else 0.0
        if x != y:
            return {"jobs_differ": moved, "decided_by": "사용률", "position": i + 1,
                    "chosen": _at(eng, ua, i, x), "runner_up": _at(eng, ub, i, y)}
    if a["moved"] != b["moved"]:
        return {"jobs_differ": moved, "decided_by": "B1 에서 바꾼 항목 수", "chosen": a["moved"], "runner_up": b["moved"]}
    return {"jobs_differ": moved, "decided_by": "배정 문자열(점수 같음)"}


def _at(eng, us, i, v):
    if not v:
        return {"resource": None, "name": None, "ratio": 0.0}
    return {"resource": us[i][0], "name": resource_name(us[i][0], eng.node), "ratio": round(v, 3)}


def target(node, s):
    jobs = {}
    for name in s["names"]:
        ch = s["choices"][name]
        mask = s["masks"].get(name) or ch.cpus_given
        jobs[name] = {"gpus": list(ch.gpus), "cpus": format_cpulist(mask),
                      "mem": {"node": node.numa[ch.mem_numa].node if ch.mem_numa else None, "policy": ch.mem_policy}}
    return {"schema": SCHEMAS["state"], "node": node.name, "taken_ms": None, "jobs": jobs,
            "notes": ["목표 배치다. 적용을 확인한 뒤 taken_ms 를 채워 상태 파일로 쓴다"]}


def table(p):
    """사람이 읽는 표(한국어)."""
    L = []
    s = p["search"]
    L.append(f"③ 배치 — 노드 {p['node']}, 새 작업 {len(p['jobs'])}개, 고정 {len(p['fixed'])}개, "
             f"후보 {s['candidates']}개({'전수' if s['exhaustive'] else '탐욕, 탐색 불완전'}), "
             f"가능 {s['feasible'] if s['feasible'] is not None else '?'}개")
    if s["infeasible"]:
        L.append("  불가 사유: " + ", ".join(f"{k} {v}" for k, v in sorted(s["infeasible"].items())))
    L.append("작업 요약(혼자 프로파일, 비율 = 사양 대비 p50):")
    for n, j in p["jobs"].items():
        g = "; ".join(f"{x.get('name') or 'GPU ' + x['bdf']} SM {x['sm_p50']:.2f}, 링크 in {x['in_p50_GBps']:.1f}/out {x['out_p50_GBps']:.1f} GB/s"
                      for x in j["profile_gpus"]) or "GPU 안 씀"
        rat = ", ".join(f"{ROLE_NAMES[k]} {v:.2f}" for k, v in sorted(j["ratios"].items(), key=lambda kv: -kv[1]))
        rss = "?" if j["rss_gib"] is None else f"{j['rss_gib']:.0f} GiB"
        L.append(f"  {n}: GPU {j['gpus_needed']}개 | {g} | 메모리 {j['dram_p50_GBps']:.1f} GB/s | "
                 f"코어 {j['cores_p50'] if j['cores_p50'] is not None else '?'} | 상주 "
                 f"{rss} | 주 사용: {j['main_name'] or '-'} ({rat})")

    def block(title, r):
        if r is None:
            return
        b = r.get("busiest")
        L.append(f"{title}: 가장 붐비는 자원 " + (f"{b['name']} {b['ratio']:.2f}" if b else "없음")
                 + f" | B1 에서 바꾼 항목 {r['moved_from_B1']}"
                 + (f", 불가: {'; '.join(r['hard'])}" if r.get("hard") else ""))
        for n, j in r["jobs"].items():
            L.append(f"  {n}: {','.join(j.get('gpu_names') or []) or 'GPU -'} | CPU {j['cpu_numa']} {j['cpu_mode']}"
                     f"({j['cpu_count']}개) | 메모리 {j['mem_numa']} {j['mem_policy']}")
            if j.get("hints"):
                L.append(f"     → {j['hints']['command']}")
        for u in r.get("usage") or []:
            unit = "코어" if u["unit"] == "바쁜 코어" else "GB/s"
            L.append(f"    {u['name']} {u['ratio']:.2f} = {u['total']:.1f} / {u['spec']:.1f} {unit} — "
                     + ", ".join(f"{n} {v:.1f}" for n, v in u["jobs"].items())
                     + (f", 배경 {u['background']:.1f}" if u["background"] else ""))
        for u in r.get("unknown_spec") or []:
            L.append(f"    {u['name']} 사양 모름(점수에서 뺌) — 합 {u['total']:.1f} GB/s, {', '.join(u['jobs'])}")

    def where(x):
        return f"{x['name']} {x['ratio']:.2f}" if x["name"] else "없음"

    if p["result"] == "배치 불가":
        L.append("결과: 배치 불가(제약을 통과한 후보 없음)")
    block("선택", p["chosen"])
    block("차선", p["runner_up"])
    if p["diff"]:
        d = p["diff"]
        why = (f"{d['position']}번째로 붐비는 자원 — 선택 {where(d['chosen'])}, 차선 {where(d['runner_up'])}"
               if d["decided_by"] == "사용률" else
               f"B1 에서 바꾼 항목 수 — 선택 {d['chosen']}, 차선 {d['runner_up']}" if "chosen" in d else d["decided_by"])
        L.append(f"  선택과 차선: 배정이 다른 작업 {', '.join(d['jobs_differ']) or '-'}; 갈린 곳: {why}")
    for label, r in p["baselines"].items():
        if "jobs" in r:
            block(f"기준선 {label}", r)
    for n in p["notes"]:
        L.append(f"※ {n}")
    return "\n".join(L) + "\n"
