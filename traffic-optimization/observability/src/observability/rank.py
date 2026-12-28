# Copyright 2026 ACRYL Inc. and the JONATHAN GPUBASE Fabric contributors
# SPDX-License-Identifier: MPL-2.0
#
# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""먼저 볼 자원(rank): 같이 돌린 상시 실행에서 피해 작업마다 먼저 볼 자원 묶음과 근거.

python -m observability rank PREDICTION CORUN --victim NAME [--from T --to T] [--config FILE] [--out FILE|-]

원인을 판정하지 않는다. 근본 원인 분석은 사람이 한다. 도구는 "경합인 자원이 있으면 무엇인가"와 근거를 보인다.

창: 같이 돈 실행에서 피해 작업 구간을, 아는 동시 작업(prediction.json 에 혼자 프로파일이 있는 작업)의 구간이
바뀌는 경계에서 나눈다(창마다 활동 조합이 하나). 앞 corun_trim_start_ms·끝 corun_trim_end_ms 를 뺀다.
같은 조합의 창은 칸을 모아 "합친 결과"도 낸다. --from/--to 를 주면 그 구간 하나이고 동시 작업은 모른다(U).

자원 행마다(1초 칸):
- 피해 사용: 혼자 같은 단계의 p95 가 그 노드의 유휴 잡음 문턱을 넘음(contention.uses: 유휴 중앙값 + noise_mult ×
  잡음). 사양 비율로 거르지 않는다. 쓰는 자원은 모두 후보다. CPU 는 작업 코어 p50 > noise_mult × cpu_noise_cores.
- 공유 근거: K = 창에서 함께 도는 아는 작업이 혼자 같은 단계에서 그 자원을 씀(같은 기준; CPU 는 일한 집합 겹침 =
  배치상, GPU 연산은 같은 GPU 를 씀). 잔차(GB/s) = 관측 p50 − 배경 − 피해 혼자 p50 × 보정비 가 다른 쪽 문턱(유휴
  잡음의 noise_mult 배와 피해 자신의 흔들림 p95 − p50 가운데 큰 쪽)을 넘음("미설명 잔차 추정"). 보정비 = 같이 돈 진행 속도 / 혼자 진행 속도(같은 단위일 때만, 없으면
  1 과 "보정 안 함"). 보정 전·후를 함께 남기고 판단이 갈리면 표시. 압박 단서(PSI, GPU 프로세스 수)는 공유 근거가 아니다.
- 칸 상태(세 값): 조건 = 사용률 ≥ busy 이고 그 칸의 다른 쪽 몫이 다른 쪽 문턱을 넘음 / 위치 신호가 문턱을 넘음 /
  (K, 더할 수 있는 자원, 혼자 수요 합 ≥ squeeze_min × 사양) 관측 < squeeze × 수요 합. 하나라도 충족이면 충족, 적용
  조건이 모두 확인되고 모두 아니면 미충족, 나머지는 미상.
- 노출도 = 충족 / (충족 + 미충족), 판독률 = (충족 + 미충족) / 전체 칸. 근거별 충족 초를 함께.
- 연관 근거: 칸별 피해 진행이 있으면 충족 칸 / 미충족 칸의 평균 진행 속도 비(각 assoc_min_bins 칸 이상).
적격 행 = 피해 사용 + 공유 근거 + 판독 min_bins 칸 이상. 노출도·묶음별 요약·경합 표시는 적격 행에만.
먼저 볼 묶음 = 적격 행 중 노출도 ≥ max(top_min, 최대 − co_margin) 또는 신호 노출 ≥ signal_top. 다만 근거가 수요 미달뿐이고
사용률이 downstream_util 아래인 행은, 위치 신호·사용률 근거가 있는 행이 묶음에 있으면 빼고 "앞단 영향 가능"으로 적는다. 그리고 묶음 안
행이 상한 아래에서 수요 미달이면(압축 ≤ squeeze, 사용률 < under_cap) 같은 경로 이웃. 판독률 50% 미만인 행이 들면 단독으로
두지 않는다. 묶음이 비면 참고 줄(공유 근거 없이 위치 신호만 signal_top 이상인 행, 붐빔 없이 사용률 ≥ hint_util 인
공유 행 중 가장 높은 것). 마지막 줄 "관측 자원으로 설명 안 됨"은 늘 둔다.
작업별 표(jobs): 창마다 피해와 함께 돈 아는 작업의 혼자 프로파일 자원 사용(쓰는 자원과 사양 비율, 바쁜 코어, 상주
메모리), 이 창의 진행 변화(작업이 진행량을 남겼을 때), 먼저 볼 자원에서의 혼자 몫. 관리자가 옮길 작업을 정할 때 본다.
상시 수집에서 작업별로 쪼갠 값이 아니다.
"""
import json
import os
import statistics as stt
import sys
import time

from . import VERSION
from .contention import DEFAULTS, clean, dumps, excess_threshold, load_config, uses
from .regrid import Index
from .resources import LOCATIONS, SET_SIG, Signal, build, cpuset_busy, numerator, signal_values
from .run import prepare_out_file, write_atomic
from .runin import RunIn, check_output, protected_paths, split_name
from .summary import parse_time
from .topology_enrich import parse_cpulist

SCHEMA = "gpubase-fabric.contention-rank/v1alpha1"
TIERS = ("사용·공유", "관측 부족", "공유 근거 없음", "사용 미상", "피해가 거의 안 씀")
UNEXPLAINED = "관측 자원으로 설명 안 됨"


# ------------------------------------------------------------------ 입력 맞추기

def spec_from_prediction(pred):
    """prediction.json 의 사양을 resources.build 의 spec 모양으로(두 명령이 같은 사양을 쓰게)."""
    spec = {}
    for rid, m in (pred.get("resources") or {}).items():
        phys = rid.split("/", 1)[1] if "/" in rid else rid
        if m.get("kind") == "dram" and m.get("spec_GBps"):
            spec[f"{phys.split(':', 1)[1]}/dram"] = {"GBps": m["spec_GBps"], "kind": m.get("spec_kind")}
        if m.get("kind") == "nvme" and m.get("rated_GBps"):
            bdf = phys.split(":", 1)[1].rsplit("/", 1)[0]
            spec[f"nvme:{bdf}/{m['direction']}"] = {"GBps": m["rated_GBps"], "kind": "rated"}
    return spec


def alone_phase(pred, job, phase):
    """혼자 프로파일의 단계(같은 이름 첫 인스턴스, 단계가 하나뿐이면 그것). 없으면 None."""
    phases = (pred.get("jobs") or {}).get(job) or []
    same = [p for p in phases if p["phase"] == phase]
    if same:
        return same[0]
    return phases[0] if len(phases) == 1 else None


def windows(co, victim, known, cfg, frm=None, to=None):
    """→ [창 dict]. 창 = 피해 구간을 아는 작업 구간의 경계로 나눈 조각."""
    out = []
    if frm is not None:
        a, b = frm, to
        vs = [x for x in co.segments if x.job == victim and min(b, x.end_ms) > max(a, x.start_ms)]
        best = max(vs, key=lambda x: min(b, x.end_ms) - max(a, x.start_ms)) if vs else None   # 가장 많이 겹친 피해 단계
        segs = [(best, a, b, False, False)]
    else:
        segs = [(s, s.start_ms, s.end_ms, s.open, s.truncated) for s in co.segments if s.job == victim]
    others = [s for s in co.segments if s.job in known and s.job != victim]
    for s, a, b, is_open, trunc in segs:
        cuts = sorted({a, b} | {t for o in others for t in (o.start_ms, o.end_ms) if a < t < b})
        for x, y in zip(cuts, cuts[1:]):
            active = sorted({(o.job, o.phase) for o in others if o.start_ms <= x and o.end_ms >= y}) if frm is None else []
            wa, wb = x + min(cfg["corun_trim_start_ms"], (y - x) // 4), y - min(cfg["corun_trim_end_ms"], (y - x) // 10)
            out.append({"victim_phase": s.phase if s else None, "victim_instance": s.instance if s else None,
                        "start_ms": x, "end_ms": y, "window": [wa, wb], "active": active,
                        "open": is_open, "truncated": trunc, "mode": "U" if not active else "K"})
    return out


# ------------------------------------------------------------------ 측정

class Meas:
    """자원 하나·창 하나의 칸별 값."""

    def __init__(self, obs, sigs, flags, kinds, other, vbins, scale, sig_defs=()):
        self.obs, self.sigs, self.flags, self.kinds, self.other, self.vbins, self.scale = \
            obs, sigs, flags, kinds, other, vbins, scale
        self.sig_defs = list(sig_defs)

    @staticmethod
    def merge(ms):
        if len(ms) == 1:
            return ms[0]
        kinds = {}
        for m in ms:
            for k, v in m.kinds.items():
                kinds[k] = kinds.get(k, 0) + v
        n = [len(m.flags) for m in ms]
        sc = [m.scale for m in ms if m.scale is not None]
        scale = sum(s * k for s, k in zip(sc, n)) / sum(n[:len(sc)]) if sc and len(sc) == len(ms) else None
        return Meas(sum((m.obs for m in ms), []), [sum((m.sigs[i] for m in ms), []) for i in range(len(ms[0].sigs))],
                    sum((m.flags for m in ms), []), kinds, sum((m.other for m in ms), []),
                    sum((m.vbins or [None] * len(m.flags) for m in ms), []), scale, ms[0].sig_defs)


def _median(xs):
    v = sorted(x for x in xs if x is not None)
    if not v:
        return None
    return stt.median(v)


def measure(idx, res, w, v_item, k_items, v_scale, vbins, cfg, extra=()):
    """한 자원·한 창 → Meas. v_item = 피해 혼자 단계 자원 항목, k_items = 아는 동시 작업들의 항목.
    extra = [(Signal, 칸별 값)]: 피해에 따라 정해지는 신호(CPU 집합 사용률)."""
    a, b = w["window"]
    nb = max(0, (b - a) // 1000)
    obs = [c.value for c in numerator(idx, res, a, b)] if res.cols else [None] * nb
    sig_defs = list(res.signals) + [d for d, _ in extra]
    sigs = [signal_values(idx, s, a, b) for s in res.signals] + [v for _, v in extra]
    v_p50 = (v_item or {}).get("p50")
    bg = (v_item or {}).get("background") if res.background else 0.0
    bg_ok = (v_item or {}).get("background_known", True) and bg is not None
    spec = res.spec_GBps
    exp_sum = None
    if res.additive and w["mode"] == "K" and v_p50 is not None and bg_ok and any(uses(it, cfg) for it in k_items):
        exp_sum = (bg or 0.0) + v_p50 + sum((it or {}).get("p50") or 0.0 for it in k_items)   # 아는 작업이 쓸 때만
    flags, kinds, other = [], {}, []
    for i in range(nb):
        x = obs[i] if i < len(obs) else None
        conds = []
        oth = None
        if res.cols and spec and res.additive:
            if x is None or v_p50 is None or not bg_ok:
                conds.append(("util", None))
            else:
                oth = x - (bg or 0.0) - v_p50 * (v_scale if v_scale is not None else 1.0)
                conds.append(("util", x / spec >= cfg["busy"] and oth > excess_threshold(v_item, cfg)))
        other.append(oth)
        for s, vals in zip(sig_defs, sigs):
            val = vals[i] if i < len(vals) else None
            base = ((v_item or {}).get("signal_base") or {}).get(s.name)
            if val is None:
                conds.append(("signal", None))
            elif s.rule == "abs":
                conds.append(("signal", val >= s.threshold))
            elif s.rule == "rel":
                if base is not None and base > 0:
                    conds.append(("signal", val >= s.threshold * base and val >= s.minimum))
                else:                                           # 혼자 기준이 0·없음: 배수를 쓸 수 없다
                    conds.append(("signal", val >= s.minimum if s.minimum > 0 else None))
            elif s.rule == "gt_base":
                conds.append(("signal", None if base is None else val > base))
        if exp_sum and (exp_sum >= cfg["squeeze_min"] * spec if spec               # 사양 없이도 수요 합과 비교
                        else exp_sum - (bg or 0.0) > 2 * excess_threshold(v_item, cfg)):
            conds.append(("squeeze", None if x is None else x < cfg["squeeze"] * exp_sum))
        vals = [c for _, c in conds]
        if any(c is True for c in vals):
            flags.append(True)
            for k, c in conds:
                if c is True:
                    kinds[k] = kinds.get(k, 0) + 1
        elif vals and all(c is False for c in vals):
            flags.append(False)
        else:
            flags.append(None)
    return Meas(obs, sigs, flags, kinds, other, vbins, v_scale, sig_defs)


# ------------------------------------------------------------------ 결정

def _uses_row(res, v_item, v_cpu, cfg):
    if res.kind == "cpu":
        if not v_cpu or not v_cpu.get("set_size") or v_cpu.get("cores_p50") is None:
            return None
        return v_cpu["cores_p50"] > cfg["noise_mult"] * cfg["cpu_noise_cores"]
    if res.kind == "gpu_compute":
        if not v_item:
            return None
        base = next(iter((v_item.get("signal_base") or {}).values()), None)
        return None if base is None else base >= 1
    if res.kind == "nic_pcie":
        return None                                             # 회선 행에서 빌린다
    return uses(v_item, cfg) if v_item else None


def _shared_known(res, k_items, k_cpus, v_cpu, cfg):
    if res.kind == "cpu":
        vs = set().union(*[parse_cpulist(s["cpus"]) for s in (v_cpu or {}).get("sets") or []]) if v_cpu else set()
        hit = [c for c in k_cpus if c and vs & set().union(*[parse_cpulist(s["cpus"]) for s in c.get("sets") or []])]
        return "CPU 집합 겹침(배치상)" if hit else ""
    if res.kind == "gpu_compute":
        hit = [it for it in k_items if it and (next(iter((it.get("signal_base") or {}).values()), 0) or 0) >= 1]
        return "동시 작업이 같은 GPU 에서 연산" if hit else ""
    if not res.cols or not res.additive:
        return ""
    hit = [it for it in k_items if uses(it, cfg)]
    return "동시 작업이 씀(혼자 프로파일)" if hit else ""


def decide(resources, meas, v_items, k_items_of, v_cpu, k_cpus, cfg, mode):
    """자원 행들의 Meas → (행 목록, 먼저 볼 묶음 id, 참고 줄)."""
    rows, by = [], {}
    for res in resources:
        m = meas[res.id]
        v_item = v_items.get(res.id)
        k_items = k_items_of.get(res.id, [])
        obs = [x for x in m.obs if x is not None]
        o50 = _median(obs)
        row = {"resource": res.id, "name": res.name, "kind": res.kind, "location": res.location,
               "location_name": LOCATIONS[res.location], "direction": res.direction, "tier": None, "eligible": False,
               "exposure": None, "readable": None, "bins": len(m.flags), "met_s": dict(m.kinds), "uses": None,
               "victim": {k: (v_item or {}).get(k) for k in ("p50", "p95", "active")} if v_item else None,
               "shared": False, "share_reason": "", "residual": None, "residual_scaled": None, "scale": m.scale,
               "util": None, "util_p95": None, "compression": None, "signals": [], "association": None,
               "spec_GBps": res.spec_GBps, "spec_source": res.spec_source, "rated_GBps": res.rated_GBps,
               "scope": res.scope, "columns": [c["col"] for c in res.cols], "notes": list(res.notes), "why": []}
        row["uses"] = _uses_row(res, v_item, v_cpu, cfg)
        vp, bg = (v_item or {}).get("p50"), (v_item or {}).get("background") if res.background else 0.0
        bg_ok = bg is not None and (v_item or {}).get("background_known", True)
        if res.cols and o50 is not None and res.additive:
            sp = res.spec_GBps
            if sp:
                row["util"] = o50 / sp
                p95 = sorted(obs)[min(len(obs) - 1, int(round(0.95 * (len(obs) - 1))))]
                row["util_p95"] = p95 / sp
            else:
                row["notes"].append("사양 미상: 사용률 없이 잔차·수요 미달만")
            if vp is not None and bg_ok:
                row["residual_GBps"] = o50 - bg - vp
                row["residual_threshold_GBps"] = excess_threshold(v_item, cfg)
                if m.scale is not None:
                    row["residual_scaled_GBps"] = o50 - bg - vp * m.scale
                if sp:
                    row["residual"] = row["residual_GBps"] / sp
                    if m.scale is not None:
                        row["residual_scaled"] = row["residual_scaled_GBps"] / sp
            k_use = [it for it in k_items if uses(it, cfg)]
            if mode == "K" and vp is not None and bg_ok and k_use:      # 공유하는 자원에서만(아니면 피해 감속일 뿐)
                es = bg + vp + sum((it or {}).get("p50") or 0.0 for it in k_items)
                row["compression"] = o50 / es if es > 0 else None
        reason = _shared_known(res, k_items, k_cpus, v_cpu, cfg) if mode == "K" else ""
        r_raw, r_sc = row.get("residual_GBps"), row.get("residual_scaled_GBps")
        r_thr = row.get("residual_threshold_GBps")
        rr = r_sc if r_sc is not None else r_raw
        if rr is not None and rr > r_thr:
            reason = (reason + ", " if reason else "") + "미설명 잔차" + ("" if r_sc is not None else "(진행 보정 안 함)")
        if r_raw is not None and r_sc is not None and (r_raw > r_thr) != (r_sc > r_thr):
            row["notes"].append("진행 보정 전후의 공유 판단이 다르다")
        if res.kind == "cpu" and not reason:              # 모르는 동시 작업: 피해 CPU 집합이 혼자 때보다 바쁘면
            k = next((i for i, d in enumerate(m.sig_defs) if d.name == SET_SIG), None)
            base = ((v_item or {}).get("signal_base") or {}).get(SET_SIG)
            med = _median(m.sigs[k]) if k is not None else None
            if med is not None and base is not None and med - base >= cfg["cpuset_share_pct"]:
                reason = f"CPU 집합 잔차(혼자 {base:.0f}% → 같이 {med:.0f}%)"
        row["share_reason"], row["shared"] = reason, bool(reason)
        for s, vals in zip(m.sig_defs, m.sigs):
            xs = [x for x in vals if x is not None]
            row["signals"].append({"name": s.name, "rule": s.rule, "threshold": s.threshold,
                                   "base": ((v_item or {}).get("signal_base") or {}).get(s.name),
                                   "mean": sum(xs) / len(xs) if xs else None, "max": max(xs) if xs else None})
        n_met = sum(1 for f in m.flags if f is True)
        n_read = sum(1 for f in m.flags if f is not None)
        row["readable"] = n_read / len(m.flags) if m.flags else None
        row["exposure"] = n_met / n_read if n_read else None
        row["signal_exposure"] = m.kinds.get("signal", 0) / n_read if n_read else None
        if m.vbins:
            on = [v for f, v in zip(m.flags, m.vbins) if f is True and v is not None]
            off = [v for f, v in zip(m.flags, m.vbins) if f is False and v is not None]
            if len(on) >= cfg["assoc_min_bins"] and len(off) >= cfg["assoc_min_bins"] and sum(off) > 0:
                row["association"] = (sum(on) / len(on)) / (sum(off) / len(off))
        rows.append(row)
        by[res.id] = (res, row)
    for res, row in by.values():                               # NVMe: 동시 작업이 반대 방향을 쓰면 컨트롤러 안 공유 가능성
        if res.kind == "nvme" and mode == "K" and not row["shared"]:
            for nb in res.neighbors:
                if nb in by and any(uses(it, cfg) for it in k_items_of.get(nb, []) if it):
                    row["shared"] = True
                    row["share_reason"] = f"동시 작업이 반대 방향({by[nb][0].direction})을 씀(컨트롤러 안 공유 가능성)"
    for res, row in by.values():                               # NIC PCIe 는 회선 행에서 사용·공유를 빌린다
        if res.borrow:
            src = [by[b][1] for b in res.borrow if b in by]
            row["uses"] = any(r["uses"] for r in src) if src else None
            row["shared"] = any(r["shared"] for r in src)
            row["share_reason"] = next((r["share_reason"] for r in src if r["shared"]), "")
    for res, row in by.values():
        if row["uses"] is False:
            row["tier"] = TIERS[4]
        elif row["uses"] is None:
            row["tier"] = TIERS[3]
        elif not row["shared"]:
            row["tier"] = TIERS[2]
        elif row["readable"] is None or row["readable"] * row["bins"] < cfg["min_bins"]:
            row["tier"] = TIERS[1]
        else:
            row["tier"], row["eligible"] = TIERS[0], True
    rows.sort(key=lambda r: (TIERS.index(r["tier"]), -(r["exposure"] or 0) if r["eligible"] else 0, -(r["util"] or 0)))
    el = [r for r in rows if r["eligible"]]
    first, why = [], {}
    if el:
        top = max(el, key=lambda r: r["exposure"] or 0)
        mx = top["exposure"] or 0
        cut = max(cfg["top_min"], mx - cfg["co_margin"])
        if set(top["met_s"]) == {"util"}:
            cut = cfg["top_min"]        # 1위 근거가 사용률뿐이면(신호·수요 미달 없음) 간헐 병목을 밀어내지 않게 넓힌다
        for r in el:
            if (r["exposure"] or 0) >= cut:
                first.append(r["resource"])
                why[r["resource"]] = "노출도 상위"
            elif (r["signal_exposure"] or 0) >= cfg["signal_top"]:
                first.append(r["resource"])
                why[r["resource"]] = "위치 신호"
        for rid in list(first):
            res, r = by[rid]
            if r["compression"] is not None and r["compression"] <= cfg["squeeze"] and r["util"] is not None \
                    and r["util"] < cfg["under_cap"]:
                r["why"].append("상한 아래에서 수요 미달")
                for nb in res.neighbors:
                    if nb in by and nb not in first and by[nb][1]["uses"] is not False:   # 피해가 안 쓰는 이웃은 빼기
                        first.append(nb)
                        why[nb] = f"같은 경로({r['name']} 상한 아래 수요 미달)"
        # 앞단 영향: 근거가 수요 미달뿐이고 용량에서 먼 행은, 직접 근거(위치 신호·사용률)가 있는 행이 묶음에 있으면 묶음에서 뺀다.
        # 앞단 병목으로 작업들이 느려져 그 자원을 덜 쓴 결과일 수 있다(X-03: NVMe 경합 때 소켓 메모리, 대조로 확인).
        direct = [rid for rid in first if set(by[rid][1]["met_s"]) & {"signal", "util"}]
        if direct:
            for rid in list(first):
                r = by[rid][1]
                if r["met_s"] and set(r["met_s"]) <= {"squeeze"} and r["util"] is not None \
                        and r["util"] < cfg["downstream_util"]:
                    first.remove(rid)
                    why.pop(rid, None)
                    names = ", ".join(by[d][1]["name"] for d in direct)
                    r["why"].append(f"앞단 영향 가능: 근거가 수요 미달뿐이고 용량에서 멂(사용률 {100 * r['util']:.0f}%). "
                                    f"{names} 쪽 병목으로 덜 쓴 결과일 수 있다")
    for rid, w in why.items():
        by[rid][1]["why"].append(w)
    hints = []
    if not first:
        for r in rows:
            if r["uses"] and not r["shared"] and r["signals"] and r["bins"]:
                m = meas[r["resource"]]
                n_read = sum(1 for f in m.flags if f is not None)
                if n_read and m.kinds.get("signal", 0) / n_read >= cfg["signal_top"]:
                    hints.append({"resource": r["resource"], "name": r["name"], "kind": "압박 단서(공유 근거 미확인)"})
        hi = sorted([r for r in el if (r["util"] or 0) >= cfg["hint_util"]], key=lambda r: -(r["util"] or 0))
        hints += [{"resource": r["resource"], "name": r["name"], "kind": "붐빔 없음, 공유 자원 중 사용률 최고"} for r in hi[:1]]
    for res, r in by.values():                                # 증상: 피해 GPU 활동이 크게 줄었는데 GPU 쪽 공유 근거가 없다
        if res.kind != "gpu_compute" or not r["uses"] or r["resource"] in first:
            continue
        alone = (v_items.get(res.id) or {}).get("p50")
        now = _median(meas[res.id].obs)
        if alone is None or now is None or alone < cfg["gpu_drop_min"] or now >= cfg["gpu_drop_ratio"] * alone:
            continue
        gpu = res.id.split(":", 1)[1]
        if any(x["eligible"] and gpu in x["resource"] and x["resource"] in first for x in rows):
            continue
        hints.append({"resource": res.id, "name": r["name"], "symptom": True,
                      "kind": f"증상: 피해 GPU 활동 감소(SM 활동 혼자 {alone:.2f} → 같이 {now:.2f}). GPU 쪽 공유 근거가 없어 "
                              "호스트 쪽(CPU·메모리·클럭) 대기일 수 있다"})
    low_read = [rid for rid in first if (by[rid][1]["readable"] or 0) < 0.5]
    shape = "없음" if not first else ("단독" if len(first) == 1 and not low_read else "공동 우선")
    return rows, {"resources": first, "shape": shape}, hints


def location_summary(rows):
    out = {}
    for r in rows:
        if r["eligible"]:
            k = r["location_name"]
            out[k] = max(out.get(k, 0.0), r["exposure"] or 0.0)
    return out


def unexplained(first, slowdown):
    if first["resources"]:
        return {"name": UNEXPLAINED, "note": "묶음 밖·관측 밖 원인도 있을 수 있다"}
    note = "붐빈 공유 자원이 없다"
    if slowdown is not None and slowdown < 0:
        note += ". 관측 밖 원인 가능(캐시, 복사 엔진, 소프트웨어 잠금, 스위치 등)"
    return {"name": UNEXPLAINED, "note": note}


# ------------------------------------------------------------------ 작업별 표(혼자 프로파일 기준)

def _rate_in(run, job, phase, a, b):
    """실행에서 작업 단계의 [a, b] 진행 속도 (값, 단위). 진행 표시가 없으면 (None, None)."""
    pname = next((n for n in run.progress if split_name(n)[0] == job and
                  (phase is None or split_name(n)[1] == phase)), None)
    if not pname:
        return None, None
    r, u, _, _ = run.progress_rate(pname, a, b)
    return r, u


def _cpus(ph):
    sets = ((ph or {}).get("cpu") or {}).get("sets") or []
    return set().union(*[parse_cpulist(s["cpus"]) for s in sets]) if sets else set()


def _amount(res, ph):
    """혼자 단계가 자원 행에 놓는 양: CPU 는 바쁜 코어 p50, GPU 연산은 SM 활동 p50, 더할 수 있는 자원은 p50(GB/s).
    더할 수 없는 자원(NIC PCIe 정체 등)과 모르는 값은 None."""
    if not ph:
        return None
    if res.kind == "cpu":
        return (ph.get("cpu") or {}).get("cores_p50")
    item = (ph.get("resources") or {}).get(res.id)
    if not item or not (res.additive or res.kind == "gpu_compute"):
        return None
    return item.get("p50")


def _uses_list(resources, ph, cfg):
    """혼자 단계가 쓰는 자원 → [{resource, name, unit, p50, p95, spec_GBps, ratio_p50}], 사양 비율 큰 순.
    쓴다 = 유휴 잡음 문턱을 넘음(rank 와 같은 기준). GPU 연산은 연산 프로세스가 있으면 쓰고 값은 SM 활동(0~1)."""
    out = []
    for res in resources:
        item = ((ph or {}).get("resources") or {}).get(res.id)
        if not item or res.kind in ("cpu", "nic_pcie"):
            continue
        if res.kind == "gpu_compute":
            if (next(iter((item.get("signal_base") or {}).values()), 0) or 0) < 1:
                continue
            out.append({"resource": res.id, "name": res.name, "unit": "sm_active", "p50": item.get("p50"),
                        "p95": item.get("p95"), "spec_GBps": None, "ratio_p50": item.get("p50")})
        elif res.additive and uses(item, cfg):
            p50, spec = item.get("p50"), res.spec_GBps
            out.append({"resource": res.id, "name": res.name, "unit": "GBps", "p50": p50, "p95": item.get("p95"),
                        "spec_GBps": spec, "ratio_p50": p50 / spec if spec and p50 is not None else None})
    out.sort(key=lambda x: (x["ratio_p50"] is None, -(x["ratio_p50"] or 0.0), -(x["p50"] or 0.0)))
    return out


def job_table(pred, run, victim, vphase, active, spans, resources, first_ids, cfg):
    """피해와 함께 돈 아는 작업마다: 혼자 프로파일의 자원 사용, 이 창에서의 진행 변화, 먼저 볼 자원에서의 혼자 몫.
    spans = 분석 창 [a, b] 목록(합친 결과면 여럿, 진행 속도는 창 평균). 같이 돌 때의 작업별 사용을 상시 수집에서
    쪼갠 값이 아니다. 몫 = 그 작업의 혼자 양 / 창에 있는 작업들의 혼자 양 합. CPU 는 피해 CPU 집합과 겹치는 작업만 센다."""
    by_id = {r.id: r for r in resources}
    entries = [(victim, vphase, True)] + [(j, p, False) for j, p in active]
    phs = [alone_phase(pred, j, p) for j, p, _ in entries]
    vset = _cpus(phs[0])
    share = {}
    for rid in first_ids:
        res = by_id[rid]
        vals = []
        for (_, _, is_v), ph in zip(entries, phs):
            x = _amount(res, ph)
            if x is not None and res.kind == "cpu" and not is_v and not (vset & _cpus(ph)):
                x = 0.0                                         # 피해 CPU 집합 밖에서 일함
            vals.append(x)
        tot = sum(x for x in vals if x)
        share[rid] = [(x, x / tot if x is not None and tot > 0 else None) for x in vals]
    out = []
    for k, ((job, phase, is_v), ph) in enumerate(zip(entries, phs)):
        prog = (ph or {}).get("progress") or {}
        ar, au = prog.get("rate_per_s"), prog.get("unit")
        got = [_rate_in(run, job, phase, a, b) for a, b in spans]
        rs = [r for r, _ in got if r is not None]
        units = {u for r, u in got if r is not None}
        cr = sum(rs) / len(rs) if rs and len(units) == 1 else None
        cu = units.pop() if cr is not None else None
        cpu = (ph or {}).get("cpu") or {}
        sets = cpu.get("sets") or []
        means = [s.get("cores") for s in sets]
        out.append({"job": job, "phase": phase, "victim": is_v, "profile": ph is not None,
                    "alone": {"rate_per_s": ar, "unit": au, "cores_p50": cpu.get("cores_p50"),
                              "cores_mean": sum(means) if means and None not in means else None,
                              "cpus": ",".join(s["cpus"] for s in sets) or None,
                              "rss_gib_max": ((ph or {}).get("memory") or {}).get("rss_gib_max"),
                              "uses": _uses_list(resources, ph, cfg)},
                    "corun": {"rate_per_s": cr, "unit": cu,
                              "change": cr / ar - 1 if cr is not None and ar and cu == au else None},
                    "first_share": {rid: {"alone": share[rid][k][0], "share": share[rid][k][1]} for rid in first_ids}})
    return out


# ------------------------------------------------------------------ 전체

def rank(pred, co_path, victim, cfg=None, frm=None, to=None):
    cfg = cfg or dict(pred.get("config") or DEFAULTS)
    jobs = pred.get("jobs") or {}
    if victim not in jobs:
        raise ValueError(f"피해 작업 {victim} 이 prediction.json 에 없다(있는 작업: {', '.join(jobs) or '없음'})")
    co = RunIn(co_path)
    known = [j for j in jobs if j != victim]
    pnodes = {r["node"] for r in pred.get("runs") or []}
    notes = []
    if co.node not in pnodes:
        notes.append(f"같이 돈 실행의 노드({co.node})가 혼자 프로파일의 노드({', '.join(sorted(pnodes))})와 달라 "
                     "자원을 맞출 수 없다")
    resources, unobs = build(co, spec_from_prediction(pred), cfg)
    idx = Index(co)
    ws = windows(co, victim, known, cfg, frm, to)
    if not ws:
        raise ValueError(f"같이 돈 실행에 피해 작업 {victim} 의 구간이 없다(PROF_MARK 표시 또는 --from/--to)")
    out_ws, groups = [], {}
    for w in ws:
        a, b = w["window"]
        vph = alone_phase(pred, victim, w["victim_phase"]) if w["victim_phase"] is not None else \
            (jobs[victim][0] if len(jobs[victim]) == 1 else None)
        wnotes = []
        if vph is None:
            wnotes.append("피해 작업의 혼자 단계를 찾지 못했다")
        if b - a < cfg["min_bins"] * 1000:
            wnotes.append("창 짧음")
        kph = [(j, alone_phase(pred, j, p)) for j, p in w["active"]]
        v_items = (vph or {}).get("resources") or {}
        k_items_of = {res.id: [((p or {}).get("resources") or {}).get(res.id) for _, p in kph] for res in resources}
        v_cpu = (vph or {}).get("cpu")
        k_cpus = [(p or {}).get("cpu") for _, p in kph]
        # 진행 속도와 보정비
        pname = next((n for n in co.progress if split_name(n)[0] == victim and
                      (w["victim_phase"] is None or split_name(n)[1] == w["victim_phase"])), None)
        rate = unit = None
        vbins = None
        if pname:
            rate, unit, _, _ = co.progress_rate(pname, a, b)
            vbins = co.progress_bins(pname, a, b)
        arate = ((vph or {}).get("progress") or {}).get("rate_per_s")
        aunit = ((vph or {}).get("progress") or {}).get("unit")
        scale = rate / arate if rate is not None and arate and unit == aunit else None
        slowdown = (rate / arate - 1) if scale is not None else None
        extra = {}
        vset = set().union(*[parse_cpulist(x["cpus"]) for x in (v_cpu or {}).get("sets") or []]) if v_cpu else set()
        for res in resources:
            if res.kind == "cpu" and vset:
                series = cpuset_busy(idx, co, vset, a, b)
                if series is not None:
                    extra[res.id] = [(Signal(SET_SIG, (), "rel", cfg["cpuset_rel"], cfg["cpuset_busy_pct"]), series)]
        meas = {res.id: measure(idx, res, w, v_items.get(res.id), [x for x in k_items_of[res.id] if x], scale,
                                vbins, cfg, extra.get(res.id, ())) for res in resources}
        rows, first, hints = decide(resources, meas, v_items, k_items_of, v_cpu, k_cpus, cfg, w["mode"])
        item = dict(w, notes=wnotes, progress={"name": pname, "rate_per_s": rate, "unit": unit},
                    reference_slowdown=slowdown, first=first, hints=hints, rows=rows,
                    by_location=location_summary(rows), unexplained=unexplained(first, slowdown),
                    jobs=job_table(pred, co, victim, w["victim_phase"], w["active"], [(a, b)], resources,
                                   first["resources"], cfg))
        out_ws.append(item)
        key = (w["victim_phase"], tuple(w["active"]))
        groups.setdefault(key, []).append((w, meas, v_items, k_items_of, v_cpu, k_cpus, rate, arate, unit, aunit))
    merged = []
    for (vphase, active), lst in groups.items():
        if len(lst) < 2:
            continue
        w0 = lst[0][0]
        meas = {res.id: Meas.merge([x[1][res.id] for x in lst]) for res in resources}
        rows, first, hints = decide(resources, meas, lst[0][2], lst[0][3], lst[0][4], lst[0][5], cfg, w0["mode"])
        ok = [x for x in lst if x[6] is not None and x[7] and x[8] == x[9]]   # 진행 점 없는 조각 창은 뺀다
        sl = (sum(x[6] for x in ok) / len(ok) / ok[0][7] - 1) if ok else None
        merged.append({"victim_phase": vphase, "active": list(active), "mode": w0["mode"], "windows": len(lst),
                       "reference_slowdown": sl, "first": first, "hints": hints, "rows": rows,
                       "by_location": location_summary(rows), "unexplained": unexplained(first, sl),
                       "jobs": job_table(pred, co, victim, vphase, list(active), [x[0]["window"] for x in lst],
                                         resources, first["resources"], cfg)})
    return {"schema": SCHEMA, "tool_version": VERSION, "created_ms": int(time.time() * 1000), "victim": victim,
            "prediction": {"schema": pred.get("schema"), "runs": [r.get("run_id") for r in pred.get("runs") or []],
                           "config": pred.get("config")},
            "config": cfg, "corun": {"path": os.path.abspath(co_path), "run_id": co.run_id, "node": co.node,
                                     "skew_known": co.skew_known, "live": co.live},
            "notes": notes, "unobserved": [{"resource": x, "reason": y} for x, y in unobs],
            "windows": out_ws, "merged": merged}


# ------------------------------------------------------------------ 대조·상대 노드

def _latency_ms(run, victim, a, b):
    """피해가 남긴 지연 표시(mark `<피해>/latency`, 단위 ms)의 [a, b] 중앙값. 없으면 None."""
    xs = [e.value for e in run.marks if e.kind == "mark" and e.name == f"{victim}/latency" and e.value is not None
          and (e.unit or "") == "ms" and a <= e.t_ms <= b]
    return _median(xs)


def _combo_rates(run, victim, known, cfg):
    """실행의 창을 (피해 단계, 활동 조합)으로 모아 → {조합: (진행 속도 평균, 단위, 지연 ms)}."""
    out = {}
    for w in windows(run, victim, known, cfg):
        a, b = w["window"]
        pname = next((n for n in run.progress if split_name(n)[0] == victim and
                      (w["victim_phase"] is None or split_name(n)[1] == w["victim_phase"])), None)
        rate, unit = (run.progress_rate(pname, a, b)[:2]) if pname else (None, None)
        out.setdefault((w["victim_phase"], tuple(map(tuple, w["active"]))), []).append((rate, unit, _latency_ms(run, victim, a, b)))
    res = {}
    for k, lst in out.items():
        rates = [r for r, _, _ in lst if r is not None]
        units = {u for r, u, _ in lst if r is not None}
        lats = [x for _, _, x in lst if x is not None]
        res[k] = (sum(rates) / len(rates) if rates and len(units) == 1 else None, units.pop() if len(units) == 1 else None,
                  _median(lats))
    return res


def control_recovery(pred, co_path, control_path, changed, victim, cfg):
    """대조 실행(사람이 자원 하나만 떼고 다시 돌림) → 조합마다 처리량·지연 회복분."""
    jobs = pred.get("jobs") or {}
    known = [j for j in jobs if j != victim]
    co, ct = RunIn(co_path), RunIn(control_path)
    a_co, a_ct = _combo_rates(co, victim, known, cfg), _combo_rates(ct, victim, known, cfg)
    items = []
    for key, (r_co, u_co, l_co) in a_co.items():
        vphase, active = key
        if not active:
            continue
        r_ct, u_ct, l_ct = a_ct.get(key, (None, None, None))
        ph = alone_phase(pred, victim, vphase) or {}
        r_al = (ph.get("progress") or {}).get("rate_per_s")
        u_al = (ph.get("progress") or {}).get("unit")
        notes = []
        thr = share = None
        if key not in a_ct:
            notes.append("대조 실행에 같은 조합의 창이 없다")
        if r_co is not None and r_ct is not None and u_co == u_ct:
            thr = r_ct - r_co
            if r_al is not None and u_al == u_co:
                den = r_al - r_co
                if den >= cfg["min_recovery_den"] * r_al:
                    share = thr / den
                    if share < 0 or share > 1:
                        notes.append("0~1 밖: 다른 변화가 섞였을 수 있다")
                else:
                    notes.append("저하가 작아 비율을 내지 않는다(절대 회복만)")
            else:
                notes.append("혼자 진행 속도가 없거나 단위가 달라 비율을 내지 않는다")
        elif r_co is not None or r_ct is not None:
            notes.append("진행 속도가 한쪽에만 있거나 단위가 달라 처리량 회복을 내지 않는다")
        items.append({"victim_phase": vphase, "active": [list(x) for x in active], "unit": u_co,
                      "rate_alone": r_al, "rate_corun": r_co, "rate_control": r_ct, "throughput_recovery": thr,
                      "recovery_share": share, "latency_corun_ms": l_co, "latency_control_ms": l_ct,
                      "latency_recovery_ms": (l_co - l_ct) if l_co is not None and l_ct is not None else None,
                      "notes": notes})
    return {"control": os.path.abspath(control_path), "run_id": ct.run_id, "changed": changed,
            "note": "바뀐 경로 범위에 한정한다. 대조가 의도한 경로를 실제로 갈랐는지는 사람이 적는다",
            "per_combination": items}


PAUSE_TIME = ("tx", "rx")


def peer_evidence(doc, peer_path, port=None, aligned=False):
    """상대 노드 실행의 흐름 제어(멈춘 시간 %, pause 프레임/초)를 창마다 붙인다(순위 키에는 넣지 않음).
    상대의 tx = 상대가 우리를 멈춤(우리 TX 행의 단서), rx = 우리가 상대를 멈춤(우리 RX 행의 단서)."""
    peer = RunIn(peer_path)
    targets = sorted({c["target"] for c in peer.columns if c.get("channel") == "pause"
                      and (c.get("metric") or "").endswith(("_pause_time", "pause_frames", "_pause_frames_all"))})
    if port:
        port = port if port.startswith("netdev:") else f"netdev:{port}"
        if port not in targets:
            raise ValueError(f"상대 실행에 포트 {port} 의 흐름 제어 열이 없다(있는 포트: {', '.join(targets) or '없음'})")
    elif len(targets) == 1:
        port = targets[0]
    else:
        raise ValueError("상대 실행의 포트가 하나가 아니다: --peer-port 로 정한다 (" + ", ".join(targets) + ")")
    idx = Index(peer)
    cols = {d: {"time": [c for c in peer.columns if c.get("target") == port and c.get("channel") == "pause"
                         and (c.get("metric") or "").startswith(f"{d}_global") and c["metric"].endswith("_pause_time")],
                "frames": [c for c in peer.columns if c.get("target") == port and c.get("channel") == "pause"
                           and c.get("metric") in (f"{d}_pause_frames_all", f"{d}_global_pause_frames")]}
            for d in PAUSE_TIME}
    from .regrid import regrid

    def mean(col_list, a, b):
        if not col_list:
            return None
        xs = [c.value for c in regrid(idx, col_list[0], a, b) if c.value is not None]
        return sum(xs) / len(xs) if xs else None
    note = "두 노드 시계가 맞다고 사용자가 밝힘" if aligned else "노드 사이 시계 정렬 미확인: 시간 미정렬 참고값"
    for w in doc["windows"]:
        a, b = w["window"]
        w["peer"] = {"node": peer.node, "port": port, "aligned": aligned, "note": note,
                     "peer_paused_us_pct": mean(cols["tx"]["time"], a, b),
                     "we_paused_peer_pct": mean(cols["rx"]["time"], a, b),
                     "peer_sent_pause_per_s": mean(cols["tx"]["frames"], a, b),
                     "peer_received_pause_per_s": mean(cols["rx"]["frames"], a, b)}
    doc["peer"] = {"path": os.path.abspath(peer_path), "run_id": peer.run_id, "node": peer.node, "port": port,
                   "aligned": aligned, "note": note}
    return doc


# ------------------------------------------------------------------ 출력

def _fmt_row(r):
    p = []
    if r["eligible"]:
        p.append(f"노출 {100 * r['exposure']:.0f}%")
        if r["met_s"]:
            p.append("붐빈 근거 " + "/".join(f"{ {'util': '사용률', 'signal': '신호', 'squeeze': '수요 미달'}[k]} {v}s"
                                            for k, v in r["met_s"].items()))
    if r["util"] is not None:
        p.append(f"사용률 {100 * r['util']:.0f}%")
    if r["compression"] is not None:
        p.append(f"압축 {r['compression']:.2f}")
    for s in r["signals"]:
        if s["mean"] is not None:
            p.append(f"{s['name']} {s['mean']:.3g}")
    if r["association"] is not None:
        p.append(f"진행 붐빔/아님 {r['association']:.2f}")
    p += r["why"]
    return f"{r['name']} ({', '.join(p)})"


def _fmt_job(j, names):
    a, c = j["alone"], j["corun"]
    p = [f"같이 {100 * c['change']:+.1f}%" if c["change"] is not None else "같이 진행 모름"]
    if not j["profile"]:
        return f"{j['job']}{'(피해)' if j['victim'] else ''}: " + ", ".join(p + ["혼자 프로파일 없음"])
    if a["cores_p50"] is not None:
        p.append(f"코어 {a['cores_p50']:.1f}" + (f"(평균 {a['cores_mean']:.1f})" if a["cores_mean"] is not None else ""))
    if a["rss_gib_max"] is not None:
        p.append(f"상주 {a['rss_gib_max']:.1f} GiB")
    for u in a["uses"][:2]:
        if u["unit"] == "sm_active":
            p.append(f"{u['name']} SM {100 * (u['p50'] or 0):.0f}%")
        else:
            p.append(f"{u['name']} {u['p50']:.3g} GB/s" + (f"({100 * u['ratio_p50']:.0f}%)" if u["ratio_p50"] is not None
                                                          else ""))
    sh = [f"{names.get(rid, rid)} {100 * s['share']:.0f}%" for rid, s in j["first_share"].items() if s["share"] is not None]
    if sh:
        p.append("먼저 볼 자원 몫 " + ", ".join(sh))
    return f"{j['job']}{'(피해)' if j['victim'] else ''}: " + ", ".join(p)


def table(doc):
    lines = [f"피해 작업 {doc['victim']} — 먼저 볼 자원(판정 아님)"]
    for n in doc["notes"]:
        lines.append(f"주의: {n}")
    merged = {(m["victim_phase"], tuple(map(tuple, m["active"]))): m for m in doc["merged"]}
    shown, items = set(), []
    for w in doc["windows"]:
        key = (w["victim_phase"], tuple(map(tuple, w["active"])))
        if key in merged:
            if key not in shown:
                shown.add(key)
                items.append((f"같은 조합 창 {merged[key]['windows']}개 합침", merged[key]))
        else:
            items.append((f"창 {(w['window'][1] - w['window'][0]) // 1000}초", w))
    for label, w in items:
        act = ", ".join(f"{j}/{p}" if p else j for j, p in w["active"]) or "동시 작업 모름(U)"
        sl = w.get("reference_slowdown")
        lines.append(f"[{label}] 함께: {act}" + (f", 참고 변화(혼자 대비) {100 * sl:+.1f}%" if sl is not None else ""))
        rows = {r["resource"]: r for r in w["rows"]}
        if w["first"]["resources"]:
            lines.append(f"  먼저 볼 묶음({w['first']['shape']}):")
            for rid in w["first"]["resources"]:
                lines.append("    " + _fmt_row(rows[rid]))
        else:
            lines.append("  먼저 볼 묶음 없음")
            for h in w["hints"]:
                if not h.get("symptom"):
                    lines.append(f"    참고: {h['kind']} — {_fmt_row(rows[h['resource']])}")
        for h in w["hints"]:
            if h.get("symptom"):
                lines.append(f"  {h['kind']}")
        rest = [r for r in w["rows"] if r["resource"] not in w["first"]["resources"]][:4]
        for r in rest:
            lines.append(f"  [{r['tier']}] {_fmt_row(r)}")
        lines.append(f"  마지막 줄: {w['unexplained']['name']} — {w['unexplained']['note']}")
        if w.get("jobs"):
            names = {r["resource"]: r["name"] for r in w["rows"]}
            lines.append("  작업별(사용은 혼자 프로파일, 변화는 이 창):")
            for j in w["jobs"]:
                lines.append("    " + _fmt_job(j, names))
        pe = w.get("peer")
        if pe and pe.get("peer_paused_us_pct") is not None:
            lines.append(f"  상대 노드 {pe['node']}: 우리 TX 를 멈춘 시간 {pe['peer_paused_us_pct']:.2f}% ({pe['note']})")
    rec = doc.get("recovery")
    if rec:
        lines.append(f"대조 실험(바꾼 자원: {rec['changed']}):")
        for it in rec["per_combination"]:
            act = ", ".join(f"{j}/{p}" if p else j for j, p in it["active"])
            parts = []
            if it["throughput_recovery"] is not None:
                parts.append(f"처리량 회복 {it['throughput_recovery']:+.3g} {it['unit']}/s")
            if it["recovery_share"] is not None:
                parts.append(f"저하의 {100 * it['recovery_share']:.0f}%")
            if it["latency_recovery_ms"] is not None:
                parts.append(f"지연 회복 {it['latency_recovery_ms']:+.3g} ms")
            lines.append(f"  함께 {act}: " + (", ".join(parts) or "계산 못 함") + "".join(f" ({n})" for n in it["notes"]))
    return "\n".join(lines) + "\n"


def cmd_rank(args):
    try:
        with open(args.prediction, encoding="utf-8") as f:
            pred = json.load(f)
        cfg = load_config(args.config, base={**DEFAULTS, **(pred.get("config") or {})})
        frm = parse_time(args.from_) if args.from_ else None
        to = parse_time(args.to) if args.to else None
    except (OSError, ValueError) as e:
        print(f"rank: {e}", file=sys.stderr)
        return 2
    if (frm is None) != (to is None) or (frm is not None and to <= frm):
        print("rank: --from 과 --to 는 함께, to > from", file=sys.stderr)
        return 2
    out = args.out or "rank.json"
    prot = protected_paths([args.corun] + [r.get("path") for r in pred.get("runs") or [] if r.get("path")]
                           + [p for p in (args.control, args.peer) if p],
                           [args.prediction] + ([args.config] if args.config else []))
    why = check_output(out, prot) or prepare_out_file(out)
    if why:
        print(why, file=sys.stderr)
        return 2
    if (args.control is None) != (args.control_changed is None):
        print("rank: --control 과 --control-changed 는 함께 준다", file=sys.stderr)
        return 2
    try:
        doc = rank(pred, args.corun, args.victim, cfg, frm, to)
        if args.control:
            doc["recovery"] = control_recovery(pred, args.corun, args.control, args.control_changed, args.victim, cfg)
        if args.peer:
            peer_evidence(doc, args.peer, args.peer_port, args.peer_clock_ok)
    except (OSError, ValueError) as e:
        print(f"rank: {e}", file=sys.stderr)
        return 2
    text = dumps(doc)
    if out == "-":
        sys.stdout.write(text)
        return 0
    write_atomic(out, text)
    sys.stdout.write(table(doc))
    print(f"→ {out}")
    return 0


__all__ = ["rank", "cmd_rank", "decide", "measure", "windows", "clean"]
