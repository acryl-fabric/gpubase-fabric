# Copyright 2026 ACRYL Inc. and the JONATHAN GPUBASE Fabric contributors
# SPDX-License-Identifier: MPL-2.0
#
# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""경합 자원 목록(predict): 작업마다 혼자 돌린 프로파일 → 작업·단계별 자원 사용과 공유 자원의 수요 합.

python -m observability predict RUN [RUN ...] [--name A,B] [--spec FILE] [--config FILE] [--out FILE|-]

- 작업과 단계: 실행 폴더의 표시(PROF_MARK, `작업/단계`)로 나눈다. 표시가 없으면 작업 구간(collect -- 명령)을
  단계 "" 하나로 쓴다. 작업 이름은 표시의 첫 마디, 표시가 없으면 `--name`, 그것도 없으면 폴더 이름. 실행 하나에
  작업이 여럿이면 모두 읽는다. 같은 작업 이름이 둘 이상의 실행에 있으면 거부한다.
- 단계 창: 앞 trim_start_ms·끝 trim_end_ms 를 뺀다(단계 길이의 1/4·1/10 을 넘지 않게).
- 배경: 첫 구간(없으면 작업) 시작 전 기준 구간(최대 baseline_max_ms)의 칸 중앙값. 배경이 있는 자원(소켓 메모리)만
  빼고, 기준 칸이 3개 미만이면 미상(0 으로 두지 않는다).
- 자원 사용(단계마다): 1초 칸 값(배경 뺌, 0 아래는 0)의 p50·p95·max·평균, 위치 신호의 기준값(칸 중앙값).
  CPU 는 작업 배치에서 실제로 일한 CPU 집합(CPU 시간의 5% 이상)과 작업 코어 수 p50.
- "쓴다"의 기준은 그 노드의 유휴 잡음이다(사양 비율이 아니다). 잡음 = 유휴 칸의 p99 − 중앙값(카운터 해상도
  noise_min_GBps 아래로는 내리지 않음). 잡음은 `--idle` 로 준 그 노드의 유휴 상시 실행에서(앞뒤 idle_trim_ms 뺌,
  같은 노드에 여럿이면 실행마다 잰 중앙값·잡음의 중앙값), 없으면 그 실행의 작업 전 기준 구간에서 잰다. 문턱 = 유휴 중앙값(배경을 뺀 자원은 0) + noise_mult × 잡음.
  단계 p95 가 문턱을 넘으면 그 자원을 쓴다. 활동 시간 = 문턱을 넘은 칸 비율.
- 경합 자원 목록: 같은 노드의 같은 자원을 둘 이상의 작업이 쓰면(위 기준) 작업마다
  가장 큰 단계의 p50·p95 를 더하고 배경을 한 번 더해 사양과 비교한다(단계 정렬을 모르므로 동시 최악치). 표기는
  "단독 분위수의 합"이지 겹친 부하의 분위수가 아니다. 등급: candidate(합 p50 / 기준 ≥ candidate, 기준은 정격이
  있으면 정격, 없으면 물리 상한), below_threshold, spec_unknown. CPU·GPU 연산은 더하지 않고 not_additive 로
  누가 함께 쓸 수 있는지만(CPU 는 일한 집합의 겹침 = 배치상 공유 가능성).
이것은 같이 돌리기 전의 주의 목록이다. 판정이 아니다.
"""
import json
import math
import os
import sys
import time

from . import VERSION
from .regrid import Index, stats
from .resources import LOCATIONS, SET_SIG, build, cpuset_busy, load_spec, numerator, signal_values
from .run import prepare_out_file, write_atomic
from .runin import RunIn, check_output, protected_paths
from .topology_enrich import parse_cpulist

SCHEMA = "gpubase-fabric.contention-prediction/v1alpha1"
DEFAULTS = {
    "trim_start_ms": 3000, "trim_end_ms": 1000, "baseline_max_ms": 10_000,
    "noise_mult": 2.0, "noise_min_GBps": 0.001, "cpu_noise_cores": 0.01, "idle_trim_ms": 5000, "candidate": 0.8,
    "busy": 0.7, "squeeze": 0.85, "squeeze_min": 0.5, "co_margin": 0.25, "top_min": 0.10, "min_bins": 10,
    "under_cap": 0.9, "downstream_util": 0.5, "cpuset_rel": 3.0, "cpuset_busy_pct": 20.0, "cpuset_share_pct": 10.0,
    "gpu_drop_min": 0.2, "gpu_drop_ratio": 0.7, "mem_capacity_share": 0.9, "signal_top": 0.5, "assoc_min_bins": 5, "hint_util": 0.5, "flag_exposure": 0.5,
    "corun_trim_start_ms": 5000, "corun_trim_end_ms": 1000, "min_recovery_den": 0.02,
    "nic_stall_pct": 10.0, "pause_time_pct": 1.0, "nvme_latency_rel": 1.5, "psi_cpu_pct": 5.0, "psi_cpu_rel": 3.0,
}
ACTIVE_SHARE = 0.05


def load_config(path, base=None):
    """기본값(또는 base) 위에 설정 파일(JSON 객체)을 덮는다. 모르는 키나 수가 아닌 값은 ValueError."""
    cfg = dict(base or DEFAULTS)
    if not path:
        return cfg
    with open(path, encoding="utf-8") as f:
        user = json.load(f)
    if not isinstance(user, dict):
        raise ValueError(f"{path}: 설정은 JSON 객체여야 한다")
    for k, v in user.items():
        if k not in DEFAULTS:
            raise ValueError(f"{path}: 모르는 설정 {k}")
        if not isinstance(v, (int, float)) or isinstance(v, bool) or not math.isfinite(v):
            raise ValueError(f"{path}: {k} 는 수여야 한다")
        cfg[k] = v
    return cfg


def clean(x):
    """JSON 으로 쓰기 전에 유한하지 않은 수를 None 으로, 큰 자릿수를 줄인다."""
    if isinstance(x, float):
        return float(f"{x:.6g}") if math.isfinite(x) else None
    if isinstance(x, dict):
        return {k: clean(v) for k, v in x.items()}
    if isinstance(x, (list, tuple)):
        return [clean(v) for v in x]
    return x


def dumps(obj):
    return json.dumps(clean(obj), ensure_ascii=False, indent=1, allow_nan=False) + "\n"


def trim(a, b, start_ms, end_ms):
    d = b - a
    return a + min(start_ms, d // 4), b - min(end_ms, d // 10)


def cpu_sets(run):
    """작업 배치 → (일한 집합 [{"cpus", "cores"}], 주석)."""
    pl = (run.run.get("task") or {}).get("placement") or {}
    sets = pl.get("affinity_sets") or []
    total = sum(x.get("cpu_s") or 0 for x in sets)
    act = [{"cpus": x["cpus"], "cores": x.get("cores")} for x in sets
           if total and (x.get("cpu_s") or 0) >= ACTIVE_SHARE * total]
    notes = []
    if not pl:
        notes.append("작업 배치 기록 없음")
    if pl.get("changed"):
        notes.append("실행 중 배치가 바뀜")
    if (pl.get("samples") or 0) < 3 and pl:
        notes.append("배치 표본이 적음")
    cg = pl.get("cgroup") or {}
    if cg.get("cpu_max") and not str(cg["cpu_max"]).startswith("max"):
        notes.append(f"cgroup CPU 제한 {cg['cpu_max']}")
    for x in act:
        if len(parse_cpulist(x["cpus"])) > 64:
            notes.append(f"넓은 마스크 {x['cpus']}")
    return act, notes


def _phases(run, fallback_name):
    """→ [(작업, 단계, 인스턴스, a, b, 열림, 잘림, 진행 이름)]. 표시가 없으면 작업 구간 하나."""
    out = []
    for s in run.segments:
        out.append((s.job, s.phase, s.instance, s.start_ms, s.end_ms, s.open, s.truncated, s.name))
    if out:
        return out
    task = run.run.get("task") or {}
    a, b = task.get("start_ms"), task.get("end_ms")
    if a is None:
        a, b = run.data_from, run.data_to
    if a is None:
        return []
    b = b if b is not None else run.data_to
    return [(fallback_name, "", 1, int(a), int(b), False, False, None)]


def _q(vals, p):
    from .summary import quantile
    return quantile(sorted(vals), p) if vals else None


def noise_of(run, resources, a, b, cfg):
    """[a, b) 의 칸으로 자원마다 (중앙값, 잡음 = p99 − 중앙값). 칸이 3개 미만이면 없음."""
    idx = Index(run)
    out = {}
    for r in resources:
        if not (r.cols and r.additive) or b - a < 3000:
            continue
        vals = [c.value for c in numerator(idx, r, a, b) or [] if c.value is not None]
        if len(vals) >= 3:
            med = _q(vals, 0.5)
            out[r.id] = (med, max(0.0, _q(vals, 0.99) - med))
    return out


def idle_noise(path, cfg):
    """유휴 상시 실행 → (노드, {자원 id: (중앙값, 잡음)})."""
    run = RunIn(path)
    resources, _ = build(run, {}, cfg)
    if run.data_from is None:
        return run.node, {}
    a, b = run.data_from + cfg["idle_trim_ms"], run.data_to - cfg["idle_trim_ms"]
    return run.node, noise_of(run, resources, a, b, cfg)


def job_usage(run, resources, cfg, fallback_name, idle=None):
    """실행 하나 → {작업: [단계 dict]}."""
    idx = Index(run)
    phases = _phases(run, fallback_name)
    if not phases:
        return {}
    first = min(p[3] for p in phases)
    task = (run.run.get("task") or {}).get("start_ms")
    base_end = min(first, task) if task else first
    base_a = max(run.data_from if run.data_from is not None else base_end, base_end - cfg["baseline_max_ms"])
    bg = {}
    for r in resources:
        if r.background and r.cols:
            cells = numerator(idx, r, base_a, base_end) if base_end - base_a >= 1000 else []
            vals = sorted(c.value for c in cells or [] if c.value is not None)
            bg[r.id] = (vals[len(vals) // 2] if len(vals) % 2 else (vals[len(vals) // 2 - 1] + vals[len(vals) // 2]) / 2) \
                if len(vals) >= 3 else None
    pre = noise_of(run, resources, base_a, base_end - 1000, cfg)     # 시작 직전 1초는 빼기(작업 첫 순간이 섞일 수 있다)
    sets, cpu_notes = cpu_sets(run)
    out = {}
    for job, phase, inst, a0, b0, is_open, trunc, pname in phases:
        a, b = trim(a0, b0, cfg["trim_start_ms"], cfg["trim_end_ms"])
        ph = {"phase": phase, "instance": inst, "start_ms": a0, "end_ms": b0, "window": [a, b], "open": is_open,
              "truncated": trunc, "duration_s": (b0 - a0) / 1000, "progress": None, "resources": {}}
        prog_name = next((n for n in (pname, f"{job}/{phase}" if phase else job) if n and n in run.progress), None)
        if prog_name is None:
            prog_name = next((n for n in run.progress if n.split("/")[0] == job), None)
        if prog_name:
            rate, unit, n, notes = run.progress_rate(prog_name, a0, b0)
            ph["progress"] = {"name": prog_name, "rate_per_s": rate, "unit": unit, "points": n, "notes": notes}
        for r in resources:
            item = {"name": r.name, "kind": r.kind, "location": r.location, "direction": r.direction,
                    "spec_GBps": r.spec_GBps, "rated_GBps": r.rated_GBps, "scope": r.scope,
                    "columns": [c["col"] for c in r.cols], "background": None, "background_known": True,
                    "signal_base": {}}
            if r.cols and r.additive:
                b_ = bg.get(r.id, 0.0) if r.background else 0.0
                item["background"] = b_
                item["background_known"] = b_ is not None
                cells = numerator(idx, r, a, b) or []
                raw = [c.value for c in cells]
                vals = [max(0.0, x - (b_ or 0.0)) for x in raw if x is not None]
                st = stats(vals)
                if idle and r.id in idle:
                    (med, nz), src = idle[r.id], "idle_run"
                elif r.id in pre:
                    (med, nz), src = pre[r.id], "pre_window"
                else:
                    (med, nz), src = (0.0, 0.0), "none"
                nz = max(nz, cfg["noise_min_GBps"])
                thr = (0.0 if r.background else med) + cfg["noise_mult"] * nz
                item.update(p50=st["p50"], p95=st["p95"], max=st["max"], mean=st["mean"], n_bins=st["n"],
                            bins=len(raw), active=(sum(1 for x in vals if x > thr) / len(vals)) if vals else None,
                            spread=any(c.spread for c in cells), idle_median=med, noise_GBps=nz, noise_source=src,
                            use_threshold_GBps=thr)
            if r.cols and not r.additive:                    # 더할 수 없는 행(GPU 연산 나눔의 SM 활동)은 값만
                vals = [c.value for c in numerator(idx, r, a, b) or [] if c.value is not None]
                st = stats(vals)
                item.update(p50=st["p50"], p95=st["p95"], n_bins=st["n"])
            for sg in r.signals:
                xs = sorted(x for x in signal_values(idx, sg, a, b) if x is not None)
                item["signal_base"][sg.name] = xs[len(xs) // 2] if xs else None
            if r.kind == "cpu" and sets:                      # 작업이 일한 CPU 집합의 사용률(혼자 기준)
                mine = set().union(*[parse_cpulist(x["cpus"]) for x in sets])
                xs = sorted(x for x in (cpuset_busy(idx, run, mine, a, b) or []) if x is not None)
                item["signal_base"][SET_SIG] = xs[len(xs) // 2] if xs else None
            ph["resources"][r.id] = item
        if sets:
            cores = [c.value for c in (_task_cores(run, idx, a, b) or []) if c.value is not None]
            cs = sorted(cores)
            ph["memory"] = {k: ((run.run.get("task") or {}).get("placement") or {}).get(k)
                            for k in ("rss_gib_max", "rss_anon_gib_max", "rss_shmem_gib_max")}
            ph["cpu"] = {"sets": sets, "cores_p50": cs[len(cs) // 2] if cs else None,
                         "set_size": len(set().union(*[parse_cpulist(x["cpus"]) for x in sets])), "notes": cpu_notes}
        out.setdefault(job, []).append(ph)
    return out


def _task_cores(run, idx, a, b):
    from .regrid import regrid
    cols = run.find("cpu_cores", target="task")
    return regrid(idx, cols[0], a, b) if cols else None


def uses(item, cfg):
    """단계의 자원 사용 여부: p95 가 그 노드의 유휴 잡음 문턱을 넘는가. 모르면 None."""
    if not item or item.get("p95") is None:
        return None
    thr = item.get("use_threshold_GBps")
    if thr is None:
        thr = cfg["noise_mult"] * cfg["noise_min_GBps"]
    return item["p95"] > thr


def excess_threshold(item, cfg):
    """다른 쪽 몫(관측 − 배경 − 피해 몫)이 '쓴다'로 보일 문턱(GB/s): 유휴 잡음의 noise_mult 배와 피해 자신의
    흔들림(혼자 p95 − p50) 가운데 큰 쪽."""
    nz = (item or {}).get("noise_GBps") or cfg["noise_min_GBps"]
    own = max(0.0, ((item or {}).get("p95") or 0.0) - ((item or {}).get("p50") or 0.0))
    return max(cfg["noise_mult"] * nz, own)


def contention_list(jobs, res_meta, cfg):
    """작업들 → (공유 자원 목록, 더할 수 없는 공유 목록)."""
    out, nonadd = [], []
    for rid, meta in res_meta.items():
        per = {}
        for job, phases in jobs.items():
            items = [p["resources"][rid] for p in phases if rid in p["resources"]]
            if not items:
                continue
            if meta["additive"]:
                spec = meta["spec_GBps"]
                users = [i for i in items if uses(i, cfg)]
                if users:
                    best = max(users, key=lambda i: i.get("p50") or 0)
                    per[job] = {"p50": best.get("p50"), "p95": best.get("p95")}
        if meta["additive"] and len(per) >= 2:
            bg = meta.get("background") or 0.0
            s50 = bg + sum(v["p50"] or 0 for v in per.values())
            s95 = bg + sum(v["p95"] or 0 for v in per.values())
            base = meta.get("rated_GBps") or meta.get("spec_GBps")
            grade = "spec_unknown" if not base else ("candidate" if s50 / base >= cfg["candidate"] else "below_threshold")
            out.append({"resource": rid, "name": meta["name"], "location": LOCATIONS[meta["location"]], "jobs": per,
                        "background": bg, "sum_p50": s50, "sum_p95": s95, "spec_GBps": meta.get("spec_GBps"),
                        "rated_GBps": meta.get("rated_GBps"),
                        "ratio_p50": s50 / base if base else None, "ratio_p95": s95 / base if base else None,
                        "basis": "rated" if meta.get("rated_GBps") else ("physical_upper_bound" if base else None),
                        "grade": grade, "note": "단독 분위수의 합(동시 최악치)이지 겹친 부하의 분위수가 아니다"})
    # CPU: 일한 집합 겹침
    cpu_jobs = {job: [parse_cpulist(s["cpus"]) for p in phases if p.get("cpu") for s in p["cpu"]["sets"]]
                for job, phases in jobs.items()}
    names = [j for j, s in cpu_jobs.items() if s]
    for i, x in enumerate(names):
        for y in names[i + 1:]:
            ov = set().union(*cpu_jobs[x]) & set().union(*cpu_jobs[y])
            if ov:
                nonadd.append({"resource": "cpu", "name": "CPU 집합", "jobs": [x, y], "overlap_cpus": len(ov),
                               "note": "일한 CPU 집합이 겹친다(배치상 공유 가능성, 수요 합 없음)"})
    out.sort(key=lambda c: -(c["ratio_p50"] or 0))
    return out, nonadd


def node_memory(run):
    """실행의 NUMA 노드 → (CPU 집합, 메모리 GiB(numamem 의 limit = MemTotal))."""
    out = {}
    lim = {c["target"]: (c.get("dims") or {}).get("limit") for c in run.columns if c.get("metric") == "mem_free"}
    for n in (run.topo or {}).get("numa") or []:
        out[n["id"]] = (parse_cpulist(n.get("cpus") or ""), lim.get(n["id"]))
    return out


def capacity_list(jobs, nodes, cfg):
    """작업마다 일한 CPU 의 NUMA 노드(과반)에 상주 메모리 최댓값을 놓고, 노드마다 합 / 노드 메모리.
    같은 노드에 묶이면(numactl --membind) 합이 노드 메모리를 넘을 때 한쪽이 메모리 부족으로 죽을 수 있다.
    메모리가 실제로 어느 노드에 놓이는지는 모른다(CPU 의 노드로 본다)."""
    per = {}
    for job, phases in jobs.items():
        best = None
        for ph in phases:
            rss = (ph.get("memory") or {}).get("rss_gib_max")
            mine = set().union(*[parse_cpulist(x["cpus"]) for x in (ph.get("cpu") or {}).get("sets") or []]) \
                if ph.get("cpu") else set()
            if rss is None or not mine:
                continue
            node = max(nodes, key=lambda n: len(mine & nodes[n][0]), default=None)
            if node is not None and mine & nodes[node][0]:
                best = (node, max(rss, best[1] if best else 0))
        if best:
            per.setdefault(best[0], {})[job] = best[1]
    out = []
    for node, js in per.items():
        total = nodes[node][1]
        s = sum(js.values())
        out.append({"node": node, "jobs": js, "rss_sum_gib": s, "node_gib": total,
                    "ratio": s / total if total else None,
                    "grade": "capacity" if total and s > cfg["mem_capacity_share"] * total else "ok",
                    "note": "작업마다 상주 메모리 최댓값(익명 + 고정)의 합. CPU 의 NUMA 노드에 놓인다고 본다. 넘으면 그 노드에 "
                            "묶인 작업은 메모리 부족으로 종료될 수 있고, 묶지 않으면 다른 노드로 넘친다"})
    return out


def predict(paths, names=None, spec_path=None, cfg=None, idle_paths=()):
    cfg = cfg or dict(DEFAULTS)
    jobs, runs, res_meta, unobserved, spec_notes = {}, [], {}, [], []
    nodes = {}
    names = list(names or [])
    idles, idle_runs = {}, []
    for ip in idle_paths or ():
        node, nz = idle_noise(ip, cfg)
        for rid, v in nz.items():
            idles.setdefault(node, {}).setdefault(rid, []).append(v)
        idle_runs.append({"path": os.path.abspath(ip), "node": node, "resources": len(nz),
                          "noise": {rid: {"median": m, "noise": n} for rid, (m, n) in nz.items()}})
    # 같은 노드의 유휴 실행이 여럿이면 자원마다 중앙값과 잡음을 각각 실행들의 중앙값으로(한 번의 우연한 활동에 덜 흔들리게)
    idles = {node: {rid: (_q([m for m, _ in v], 0.5), _q([n for _, n in v], 0.5)) for rid, v in per.items()}
             for node, per in idles.items()}
    for k, p in enumerate(paths):
        run = RunIn(p)
        spec, note = load_spec(spec_path, run.node) if spec_path else ({}, None)
        if note:
            spec_notes.append(note)
        resources, unobs = build(run, spec, cfg)
        for nid, v in node_memory(run).items():
            if v[1] is not None or nid not in nodes:
                nodes[nid] = v
        unobserved += [{"node": run.node, "resource": a, "reason": b} for a, b in unobs]
        fallback = names[k] if k < len(names) else os.path.basename(os.path.normpath(p))
        got = job_usage(run, resources, cfg, fallback, idles.get(run.node))
        if k < len(names) and names[k] and set(got) != {names[k]}:
            if len(got) != 1:
                raise ValueError(f"{p}: 작업이 여럿({', '.join(got)})이라 --name {names[k]} 로 바꿀 수 없다")
            got = {names[k]: next(iter(got.values()))}         # 표시의 작업 이름을 --name 으로 바꾼다
        for job, phases in got.items():
            if job in jobs:
                raise ValueError(f"작업 이름 {job} 가 두 실행에 있다(--name 으로 이름을 정한다)")
            jobs[job] = phases
        for r in resources:
            if r.id not in res_meta:
                bgv = [ph["resources"][r.id].get("background") for phs in got.values() for ph in phs
                       if r.id in ph["resources"] and ph["resources"][r.id].get("background") is not None]
                res_meta[r.id] = {"name": r.name, "kind": r.kind, "location": r.location, "direction": r.direction,
                                  "additive": r.additive, "pressure": r.pressure, "spec_GBps": r.spec_GBps,
                                  "spec_source": r.spec_source, "spec_kind": r.spec_kind, "rated_GBps": r.rated_GBps,
                                  "scope": r.scope, "neighbors": list(r.neighbors), "borrow": list(r.borrow),
                                  "notes": list(r.notes), "background": min(bgv) if bgv else None,
                                  "signals": [s.name for s in r.signals]}
        runs.append({"path": os.path.abspath(p), "run_id": run.run_id, "node": run.node, "mode": run.run.get("mode"),
                     "interval_ms": run.interval_ms, "skew_known": run.skew_known, "live": run.live,
                     "bad_marks": run.bad_marks, "jobs": list(got)})
    cont, nonadd = contention_list(jobs, res_meta, cfg)
    cap = capacity_list(jobs, nodes, cfg)
    return {"schema": SCHEMA, "tool_version": VERSION, "created_ms": int(time.time() * 1000), "config": cfg,
            "spec": {"file": os.path.abspath(spec_path) if spec_path else None, "notes": spec_notes},
            "runs": runs, "idle": idle_runs, "resources": res_meta, "jobs": jobs, "contention": cont, "not_additive": nonadd, "capacity": cap,
            "unobserved": unobserved}


def table(pred):
    lines = []
    for job, phases in pred["jobs"].items():
        for ph in phases:
            pr = ph.get("progress") or {}
            rate = f", 진행 {pr['rate_per_s']:.3g} {pr['unit']}/s" if pr.get("rate_per_s") is not None else ""
            lines.append(f"{job}/{ph['phase'] or '-'} #{ph['instance']} {ph['duration_s']:.0f}s{rate}")
            used = sorted(((rid, it) for rid, it in ph["resources"].items() if it.get("p95")),
                          key=lambda kv: -((kv[1].get("p50") or 0) / (kv[1].get("spec_GBps") or 1e9)))
            for rid, it in used[:6]:
                sp = f" / {it['spec_GBps']:.3g}" if it.get("spec_GBps") else " / 사양 미상"
                lines.append(f"  {it['name']}: p50 {it['p50']:.3g} · p95 {it['p95']:.3g} GB/s{sp}")
    if pred["contention"]:
        lines.append("경합 자원 목록(단독 분위수의 합 / 기준):")
        for c in pred["contention"]:
            r = f"{c['ratio_p50']:.2f}" if c["ratio_p50"] is not None else "사양 미상"
            lines.append(f"  [{c['grade']}] {c['name']}: {r} ({', '.join(c['jobs'])})")
    else:
        lines.append("경합 자원 목록: 둘 이상의 작업이 함께 쓰는 자원 없음")
    for c in pred["not_additive"]:
        lines.append(f"  [not_additive] {c['name']}: {', '.join(c['jobs'])} ({c['note']})")
    for c in pred.get("capacity") or []:
        if c["node_gib"]:
            lines.append(f"  [{c['grade']}] {c['node']} 메모리: 상주 합 {c['rss_sum_gib']:.0f} / {c['node_gib']:.0f} GiB "
                         f"({', '.join(f'{j} {v:.0f}' for j, v in c['jobs'].items())})")
    return "\n".join(lines) + "\n"


def cmd_predict(args):
    try:
        cfg = load_config(args.config)
    except (OSError, ValueError) as e:
        print(f"설정: {e}", file=sys.stderr)
        return 2
    extra = [p for p in (args.spec, args.config) if p]
    out = args.out or "prediction.json"
    why = check_output(out, protected_paths(list(args.runs) + list(args.idle or []), extra)) or prepare_out_file(out)
    if why:
        print(why, file=sys.stderr)
        return 2
    names = [n.strip() for n in args.name.split(",")] if args.name else None
    try:
        pred = predict(args.runs, names, args.spec, cfg, args.idle or ())
    except (OSError, ValueError) as e:
        print(f"predict: {e}", file=sys.stderr)
        return 2
    text = dumps(pred)
    if out == "-":
        sys.stdout.write(text)
        return 0
    write_atomic(out, text)
    sys.stdout.write(table(pred))
    print(f"→ {out}")
    return 0
