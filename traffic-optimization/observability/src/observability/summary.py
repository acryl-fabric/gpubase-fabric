# Copyright 2026 ACRYL Inc. and the JONATHAN GPUBASE Fabric contributors
# SPDX-License-Identifier: MPL-2.0
#
# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""구간 요약: summary.json (gpubase-fabric.observation-summary/v1alpha1).

python -m observability summarize DIR [--from T] [--to T] [--marks marks.csv] [--out FILE]

구간은 [from, to) UTC ms. 기본 구간은 실행 전체(run)와, 명령을 감쌌으면 작업 구간(task: 시작 ~ 끝).
marks.csv(name,start,end; ms 또는 ISO UTC)를 주면 그 구간들도.

값마다 그 열의 실제 창(win.<묶음>.start_ms ~ end_ms)으로 구간과의 겹침을 계산한다.
- rate·ratio: 겹친 시간만큼 가중한 평균, 최대, p50·p95(구간에 완전히 들어간 창 값의 선형 보간 분위수).
- increment: 창이 구간에 완전히 들어간 것만 합한 합계와 초당 값(합계 / 그 창들의 길이 합).
- state: 창 끝이 구간 안인 값의 처음·마지막과 바뀐 횟수.
- 공통: n(유효 창 수), missing(skip 이 아니면서 값이 빈 행), partial_windows(구간 경계에 걸친 창),
  degraded_windows(window_ok=0), observed_fraction(유효 값의 창이 덮은 시간 / 구간 길이). 유효값이 없으면 null.
- quality 열(GPU 샘플 수 등)은 요약하지 않는다.

사용률(utilization): 결과마다 분자 열·분모 링크·방향을 함께 적는다.
- gpu_pcie_share: GPU 가 센 PCIe 바이트(헤더 포함) / 그 GPU 링크 용량. 링크 전체가 아니라 GPU 가 관측한 몫이다.
- util_est: 링크를 기능 하나가 쓰는 장치(NVMe 등)의 장치 쪽 바이트 / 링크 용량. 헤더·명령이 빠져 추정이다.
- link_util_pct(링크 전체 사용률)는 장치 쪽 카운터로 직접 보지 못해 늘 null 이다.
작업(task): 작업 채널이 있으면 IPC(명령어/사이클), CPU 초, LLC 미스 메모리 요청 총 GB.
"""
import csv
import datetime as dt
import json
import os
import sys

from .page import tail_rows
from . import marks as mk
from .run import dumps, prepare_out_file, target_key, write_atomic
from .topology import device_names

SCHEMA = "gpubase-fabric.observation-summary/v1alpha1"
NO_LINK_UTIL = "장치 쪽 카운터로는 링크 전체 사용량을 직접 관측하지 못한다"


def _num(v):
    try:
        x = float(v)
    except (TypeError, ValueError):
        return None
    return x if x == x and x not in (float("inf"), float("-inf")) else None


def _r(x):
    return None if x is None else float(f"{x:.6g}")


def quantile(sorted_vals, q):
    """선형 보간 분위수(numpy 기본과 같다)."""
    if not sorted_vals:
        return None
    pos = (len(sorted_vals) - 1) * q
    lo = int(pos)
    hi = min(lo + 1, len(sorted_vals) - 1)
    return sorted_vals[lo] + (sorted_vals[hi] - sorted_vals[lo]) * (pos - lo)


def column_stats(rows, c, a, b):
    """열 하나, 구간 [a, b) → 통계 dict."""
    g, kind = c["group"], c["kind"]
    ws, we, stc = f"win.{g}.start_ms", f"win.{g}.end_ms", f"status.{g}"
    vals, missing, partial, degraded = [], 0, 0, 0
    for r in rows:
        if r.get(stc) == "skip":
            continue
        s, e, v = _num(r.get(ws)), _num(r.get(we)), _num(r.get(c["col"]))
        if s is None or e is None or e <= s:          # 창이 빈 실패 행: tick_ms 로 귀속
            t = _num(r.get("tick_ms"))
            if t is not None and a <= t < b and v is None:
                missing += 1
            continue
        if e <= a or s >= b:
            continue
        if v is None:
            missing += 1
            continue
        full = a <= s and e <= b
        partial += not full
        degraded += r.get("window_ok") == "0"
        vals.append((s, e, v, full))
    span = (b - a) / 1000
    out = {"n": len(vals), "missing": missing, "partial_windows": partial, "degraded_windows": degraded}
    cover = sum(min(e, b) - max(s, a) for s, e, _, _ in vals) / 1000
    out["observed_fraction"] = _r(cover / span) if span > 0 else None
    if not vals:
        out.update(dict.fromkeys(("mean", "max", "p50", "p95") if kind in ("rate", "ratio", "gauge") else
                                 ("sum", "per_s") if kind == "increment" else ("first", "last", "changes")))
        return out
    if kind in ("rate", "ratio", "gauge"):
        w = sum((min(e, b) - max(s, a)) for s, e, _, _ in vals)
        full = sorted(v for _, _, v, f in vals if f) or sorted(v for _, _, v, _ in vals)
        out.update(mean=_r(sum(v * (min(e, b) - max(s, a)) for s, e, v, _ in vals) / w) if w else None,
                   max=_r(max(v for _, _, v, _ in vals)), p50=_r(quantile(full, 0.5)), p95=_r(quantile(full, 0.95)))
    elif kind == "increment":
        full = [(s, e, v) for s, e, v, f in vals if f]
        total, secs = sum(v for _, _, v in full), sum(e - s for s, e, _ in full) / 1000
        out.update(sum=_r(total), per_s=_r(total / secs) if secs else None)
    else:
        seq = [v for _, e, v, _ in sorted(vals, key=lambda x: x[1]) if a <= e < b] or [vals[-1][2]]
        out.update(first=_r(seq[0]), last=_r(seq[-1]), changes=sum(x != y for x, y in zip(seq, seq[1:])))
    return out


def _device_of(topo, target):
    for d in topo.get("devices") or []:
        if target == d["id"] or target in (d.get("netdevs") or []) or target in (d.get("rdma_ports") or []):
            return d
    return None


def utilization(topo, columns, stats):
    """→ [사용률 항목]. stats: {열: 통계}."""
    links = {l["id"]: l for l in topo.get("links") or []}
    users = {}
    for d in topo.get("devices") or []:
        if d.get("link"):
            users.setdefault(d["link"], []).append(d)
    out = []
    for c in columns:
        st = stats.get(c["col"])
        if not st or c.get("unit") != "GBps" or c.get("role") != "value":
            continue
        if c["channel"] == "gpu" and c["metric"] in ("pcie_to_host", "pcie_from_host"):
            kind = "gpu_pcie_share"
        elif c["channel"] in ("link", "rnic") and c["metric"] in ("read", "write", "rx", "tx", "rx_phy", "tx_phy"):
            kind = "util_est"
        else:
            continue
        dev = _device_of(topo, c["target"])
        link = links.get(dev.get("link")) if dev else None
        pcie = (link or {}).get("cap_GBps")
        line = line_GBps(topo, c["target"]) if kind == "util_est" else None
        shared = kind == "util_est" and dev is not None and (len(users.get(dev["link"], [])) > 1 or dev.get("physfn"))
        # NIC 포트 바이트의 상한 = 이더넷 회선과 PCIe 링크 중 작은 쪽. 포트 회선은 그 포트 혼자 쓰므로 PCIe 를
        # 여러 기능이 나눠 써도 회선 기준 사용률은 낸다.
        if line is not None and (shared or pcie is None or line <= pcie):
            cap, basis = line, "ethernet"
        else:
            cap, basis = pcie, "pcie"
        item = {"kind": kind, "column": c["col"], "target": c["target"], "device": dev["id"] if dev else None,
                "link": dev.get("link") if dev else None, "direction": c.get("direction") or c["metric"],
                "cap_GBps": cap, "basis": basis, "pcie_GBps": pcie, "line_GBps": line}
        reason = None
        if dev is None:
            reason = "장치를 찾지 못했다(unmapped)"
        elif cap is None:
            reason = "링크 용량을 모른다"
        elif shared and basis == "pcie":
            reason = "링크를 여러 기능이 나눠 쓴다(장치 하나의 몫만 안다)"
        if reason:
            item.update(mean_pct=None, p95_pct=None, max_pct=None, reason=reason)
        else:
            pct = lambda v: _r(100 * v / cap) if v is not None else None
            item.update(mean_pct=pct(st.get("mean")), p95_pct=pct(st.get("p95")), max_pct=pct(st.get("max")))
        out.append(item)
    return out


def line_GBps(topo, target):
    """netdev 또는 RDMA 포트 대상의 이더넷 회선 속도(GB/s). RDMA 포트는 토폴로지가 적은 그 포트의 netdev 로
    찾는다(None 이면 모른다). 포트의 netdev 를 적지 않은 옛 토폴로지는 같은 PCI 기능의 netdev 가 하나뿐일 때만."""
    nets = {n["id"]: n for n in topo.get("netdevs") or []}
    if target in nets:
        return nets[target].get("line_GBps")
    port = next((r for r in topo.get("rdma_ports") or [] if r.get("id") == target), None)
    if not port:
        return None
    if "netdev" in port:
        return (nets.get(port["netdev"]) or {}).get("line_GBps")
    same = [n for n in nets.values() if n.get("function") == port.get("function")]
    return same[0].get("line_GBps") if len(same) == 1 else None


def task_derived(stats, span_s):
    g = lambda m, k="mean": (stats.get(f"task__task__{m}") or {}).get(k)
    cores, ins, cyc, llc = g("cpu_cores_cores"), g("instructions_G_per_s"), g("cycles_G_per_s"), g("llc_miss_mem_GBps")
    of = g("cpu_cores_cores", "observed_fraction") or 0
    secs = span_s * of
    return {"cpu_seconds": _r(cores * secs) if cores is not None else None,
            "ipc": _r(ins / cyc) if ins is not None and cyc else None,
            "llc_miss_mem_GB": _r(llc * secs) if llc is not None else None,
            "note": "IPC = 평균 명령어/평균 사이클. 메모리 요청은 작업 코어의 LLC 미스 × 64 B 추정(장치 DMA 제외)"}


def nvme_derived(cols, stats):
    """NVMe 평균 지연(ms) = 평균 큐 깊이 / 평균 초당 요청 × 1000. 두 열이 같은 창을 쓰므로 구간의 요청 가중 평균
    (Σ처리 시간 / Σ요청)과 같다. 요청이 없으면 None."""
    by = {}
    for c in cols:
        if c["channel"] == "link" and c["metric"] in ("read_iops", "write_iops", "read_qdepth", "write_qdepth"):
            by.setdefault(c["target"], {})[c["metric"]] = (stats.get(c["col"]) or {}).get("mean")
    out = {}
    for target, m in by.items():
        out[target] = {f"{op}_await_ms": (_r(m[f"{op}_qdepth"] / m[f"{op}_iops"] * 1000)
                                          if m.get(f"{op}_qdepth") is not None and m.get(f"{op}_iops") else None)
                       for op in ("read", "write")}
    return out


def build(run, topo, rows, intervals, segments=None, points=None):
    """run: run.json 문서, rows: series.csv 줄, intervals: [(이름, from_ms, to_ms)] → summary 문서.
    segments·points: 작업이 남긴 구간 표시(marks_of). 있으면 문서에 그대로 남긴다(페이지가 구간별로 그린다)."""
    cols = [c for c in run.get("columns") or [] if c.get("role") == "value" and c.get("group")]
    out = {"schema": SCHEMA, "run_id": run.get("run_id"), "node": run.get("node"), "mode": run.get("mode"),
           "interval_ms": run.get("interval_ms"), "run_status": run.get("status"), "rows": len(rows),
           "task": run.get("task"), "link_util_pct": None, "link_util_reason": NO_LINK_UTIL, "intervals": []}
    if segments or points:
        out["segments"], out["points"] = segments or [], [{"name": n, "t_ms": t} for n, t in points or []]
    for name, a, b in intervals:
        stats = {c["col"]: column_stats(rows, c, a, b) for c in cols}
        item = {"name": name, "from_ms": a, "to_ms": b, "duration_s": _r((b - a) / 1000), "columns": stats,
                "utilization": utilization(topo, cols, stats)}
        if any(c["channel"] == "task" for c in cols):
            item["task"] = task_derived(stats, (b - a) / 1000)
        nv = nvme_derived(cols, stats)
        if nv:
            item["nvme"] = nv
        out["intervals"].append(item)
    return out


def default_intervals(run, rows):
    """실행 전체(첫 행의 가장 이른 창 시작 ~ 마지막 틱)와 작업 구간."""
    if not rows:
        return []
    starts = [_num(v) for k, v in rows[0].items() if k.startswith("win.") and k.endswith(".start_ms")]
    a = int(min([s for s in starts if s is not None] + [_num(rows[0]["tick_ms"])]))
    b = int(_num(rows[-1]["tick_ms"])) + 1
    out = [("run", a, b)]
    t = run.get("task") or {}
    if t.get("start_ms") and t.get("end_ms"):
        out.append(("task", int(t["start_ms"]), int(t["end_ms"])))
    return out


RESERVED = ("run", "task", "range")


def marks_of(run, d):
    """실행 폴더의 marks.csv → (구간, 점). 닫히지 않은 구간은 작업 끝(없으면 실행 끝)에서 닫는다."""
    entries, _ = mk.read(os.path.join(d, mk.FILE))
    end = (run.get("task") or {}).get("end_ms") or run.get("ended_ms")
    return mk.segments(entries, end)


def intervals_for(run, rows, segments):
    """구간 표시가 있으면 실행 전체 + 구간마다 하나(작업 구간은 저장하지 않은 시간이 섞이므로 뺀다).
    없으면 실행 전체 + 작업 구간(default_intervals)."""
    base = default_intervals(run, rows)
    if not segments:
        return base
    named = [(s["name"] + " (구간)" if s["name"] in RESERVED else s["name"], s["start_ms"],
              max(s["end_ms"], s["start_ms"] + 1)) for s in segments]
    return [i for i in base if i[0] == "run"] + named


def parse_time(text):
    """UTC epoch ms(정수) 또는 ISO 8601(끝에 Z 또는 시간대) → ms."""
    text = str(text).strip()
    if text.isdigit():
        return int(text)
    t = dt.datetime.fromisoformat(text.replace("Z", "+00:00"))
    if t.tzinfo is None:
        raise ValueError(f"{text}: 시간대가 없다(UTC 면 끝에 Z)")
    return int(t.timestamp() * 1000)


def read_marks(path):
    with open(path, newline="", encoding="utf-8") as f:
        return [(r["name"], parse_time(r["start"]), parse_time(r["end"])) for r in csv.DictReader(f)]


def brief(summary, topo):
    """사람이 읽는 몇 줄: 작업 구간, 구간 표시가 있으면 표시한 구간마다(앞의 5개), 둘 다 없으면 실행 전체."""
    ivs = summary["intervals"]
    picked = ([i for i in ivs if i["name"] == "task"] or [i for i in ivs if i["name"] not in RESERVED][:5]
              or ivs[:1])
    if not picked:
        return "요약할 줄이 없다\n"
    names = device_names(topo or {})
    names.update({target_key(b): n for b, n in list(names.items())})     # 열 이름 속 대상(0000_31_00_0)도
    return "".join(_brief_one(summary, iv, names) for iv in picked)


def _brief_one(summary, iv, names):
    cs = iv["columns"]
    lines = [f"[{iv['name']}] {iv['duration_s']}초"]
    t = summary.get("task")
    if t:
        lines.append(f"작업: {' '.join(t['argv'])} → {t['status']}"
                     + (f", 종료 코드 {t['exit_code']}" if t.get("exit_code") is not None else "")
                     + (f", 신호 {t['signal']}" if t.get("signal") else ""))
    td = iv.get("task")
    if td:
        cores = (cs.get("task__task__cpu_cores_cores") or {}).get("mean")
        llc = (cs.get("task__task__llc_miss_mem_GBps") or {}).get("mean")
        lines.append(f"작업 CPU: 평균 {cores:.2f} 코어" if cores is not None else "작업 CPU: -")
        if td.get("ipc") is not None:
            lines[-1] += f", IPC {td['ipc']:.2f}"
        if llc is not None:
            lines[-1] += f", 메모리 요청(LLC 미스) 평균 {llc:.2f} GB/s"
    for col, st in cs.items():
        name = col.split("__")
        if st.get("mean") is None or len(name) < 3:
            continue
        ch, metric = name[0], name[2]
        if ch == "gpu" and metric.split("_")[0] in ("sm", "gr", "pcie"):
            lines.append(f"gpu {names.get(name[1], name[1])} {metric}: 평균 {st['mean']:.3g} · p95 {st['p95']:.3g}")
        elif ch in ("memory", "mbm") or (ch == "link" and st["mean"] > 0.001):
            lines.append(f"{ch} {names.get(name[1], name[1])} {metric}: 평균 {st['mean']:.3g} · p95 {st['p95']:.3g}")
    for u in iv["utilization"]:
        if u.get("mean_pct") is not None and u["mean_pct"] >= 0.1:
            lines.append(f"사용률 {u['kind']} {names.get(u['device'], u['device'])} {u['direction']}: 평균 {u['mean_pct']:.1f}% · p95 {u['p95_pct']:.1f}%")
    return "\n".join(lines) + "\n"


def load_run(path):
    with open(os.path.join(path, "run.json"), encoding="utf-8") as f:
        run = json.load(f)
    with open(os.path.join(path, "topology.json"), encoding="utf-8") as f:
        topo = json.load(f)
    return run, topo, tail_rows(os.path.join(path, "series.csv"))


def cmd_summarize(args):
    d = args.run
    if not os.path.exists(os.path.join(d, "run.json")):
        print(f"{d}: run.json 이 없다(시작 중이거나 collect 의 실행 폴더가 아니다)", file=sys.stderr)
        return 2
    locked = os.path.exists(os.path.join(d, ".lock"))
    out = args.out or (None if locked else os.path.join(d, "summary.json"))
    if out is None:
        print(f"{d}: 수집 중인 폴더다. 그 시점까지 요약하려면 --out 을 준다", file=sys.stderr)
        return 2
    why = prepare_out_file(out)
    if why:
        print(why, file=sys.stderr)
        return 2
    run, topo, rows = load_run(d)
    if locked:
        print(f"{d}: 수집 중(.lock): 덜 쓴 마지막 줄은 버리고 그 시점까지 요약한다", file=sys.stderr)
    try:
        segs, points = marks_of(run, d)
        intervals = intervals_for(run, rows, segs)
        if args.marks:
            intervals += read_marks(args.marks)
        if args.from_ is not None or args.to is not None:
            a = parse_time(args.from_) if args.from_ is not None else intervals[0][1]
            b = parse_time(args.to) if args.to is not None else intervals[0][2]
            intervals.append(("range", a, b))
    except (ValueError, KeyError, IndexError) as e:
        print(f"구간을 읽지 못했다: {e}", file=sys.stderr)
        return 2
    if any(b <= a for _, a, b in intervals):
        print("구간의 끝이 시작보다 앞이다", file=sys.stderr)
        return 2
    s = build(run, topo, rows, intervals, segs, points)
    if out == "-":
        sys.stdout.write(dumps(s))
    else:
        write_atomic(out, dumps(s))
        sys.stdout.write(brief(s, topo))
    return 0
