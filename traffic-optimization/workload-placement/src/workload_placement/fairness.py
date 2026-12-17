# Copyright 2026 ACRYL Inc. and the JONATHAN GPUBASE Fabric contributors
# SPDX-License-Identifier: MPL-2.0
#
# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""fairness: 함께 돈 데이터 이동 응용들의 대역 유지 공정성 WMMR = min_i(r_i) / max_i(r_i), r_i = B_i / A_i.

B_i 는 응용 i 가 자기 주 경로에서 함께 구간에 얻은 평균 대역, A_i 는 혼자 구간(또는 사람이 적은 값)의 같은 대역이다.
가중치 w_i 를 혼자 대역으로 둔 가중 WMMR 이다. 주 경로는 apps.json 에 응용마다 하나 적는다.

  gpu:<BDF>        GPU PCIe 링크(양방향 합, 헤더 포함)
  port:<netdev>    포트(양방향 합). priority 를 주면 그 우선순위의 바이트만(응용이 트래픽 클래스를 달 때)
  nvme:<BDF>       NVMe 읽기+쓰기
  progress:<이름>  응용이 marks.csv 에 적은 누적 진행량(예: 메모리 대역 작업이 옮긴 GB)

관측 실행 폴더(series.csv, run.json 의 열 사전, marks.csv)만 읽고 관측 툴 코드를 import 하지 않는다. 관측 툴 보고서와
같이 구간 안에 온전히 든 읽기 창만 쓰고 창 길이로 가중한다(창 열이 없으면 격자점이 구간 안인 줄을 같은 무게로).
구간 표시는 벽시계라 run.json 의 clock.wall_minus_series_ms 를 빼서 행 시각으로 옮긴다. start·end 는 관측 툴과 같이
같은 이름끼리 짝짓고(열린 이름의 start, 짝 없는 end 는 버림), 같은 이름의 구간이 여럿이면 두 번째부터 `이름 (2)`
처럼 번호를 붙인다. 닫히지 않은 구간은 쓰지 않는다. 진행량은 구간 안 점들의 증가 합 / 시간(줄어든 곳은 리셋으로
보고 뺀다).

WMMR 은 모두 똑같이 느려져도 1 이다. 그래서 가장 낮은 유지율을 함께 낸다.
"""
import csv
import json
import math
import os
import time

from . import VERSION
from .inputs import InputError

SCHEMA = "gpubase-fabric.fairness/v1alpha1"
APPS_SCHEMA = "gpubase-fabric.fairness-apps/v1alpha1"
KINDS = ("gpu", "port", "nvme", "progress")
SCOPE = {"gpu": ("gpu", "pcie_tlp_with_headers"), "port": ("link", "phy_port_frames"),
         "nvme": ("link", "block_payload")}
FAST = 1.1                   # 함께 유지율이 이보다 크면 혼자 구간이 대표적이지 않을 수 있다고 적는다


def read_apps(doc):
    """apps.json → {응용: {"kind", "target", "priority", "alone"}}. alone 은 구간 이름(문자열) 또는 혼자 대역(수)."""
    if not isinstance(doc, dict):
        raise InputError("apps: 객체가 아니다")
    if doc.get("schema") not in (None, APPS_SCHEMA):
        raise InputError(f"apps: 형식이 다르다({doc.get('schema')})")
    apps = doc.get("apps")
    if not isinstance(apps, dict) or len(apps) < 2:
        raise InputError("apps: 응용이 둘 이상 있어야 한다")
    out, seen = {}, {}
    for name in sorted(apps):
        a = apps[name]
        if not isinstance(a, dict):
            raise InputError(f"apps: {name} 이 객체가 아니다")
        kind, sep, target = str(a.get("path") or "").partition(":")
        if not sep or kind not in KINDS or not target:
            raise InputError(f"apps: {name} 의 path 는 {', '.join(k + ':…' for k in KINDS)} 중 하나(받음 {a.get('path')!r})")
        p = a.get("priority")
        if p is not None and (kind != "port" or isinstance(p, bool) or not isinstance(p, int) or not 0 <= p <= 7):
            raise InputError(f"apps: {name} 의 priority 는 port 경로에만, 0~7 정수(받음 {p!r})")
        alone = a.get("alone")
        if isinstance(alone, bool) or not (isinstance(alone, str) and alone or isinstance(alone, (int, float))
                                           and math.isfinite(alone) and alone > 0):
            raise InputError(f"apps: {name} 의 alone 은 혼자 구간 이름 또는 0 보다 큰 혼자 대역(받음 {alone!r})")
        if kind == "port" and not target.startswith("netdev:"):
            target = f"netdev:{target}"
        key = (kind, target, p)
        if key in seen:
            raise InputError(f"apps: {seen[key]} 와 {name} 의 경로가 같다(응용별로 나뉘지 않는다"
                             + (", 포트면 priority 로 나눈다)" if kind == "port" else ")"))
        seen[key] = name
        out[name] = {"kind": kind, "target": target, "priority": p, "alone": alone}
    return out


class Run:
    """관측 실행 폴더에서 이 명령이 쓰는 것만 읽는다: 열 사전, series.csv, marks.csv."""

    def __init__(self, path):
        self.path = path
        try:
            with open(os.path.join(path, "run.json"), encoding="utf-8") as f:
                self.meta = json.load(f)
        except (OSError, json.JSONDecodeError) as e:
            raise InputError(f"실행 폴더 {path}: run.json 을 못 읽는다({e})") from e
        self.columns = [c for c in self.meta.get("columns") or [] if isinstance(c, dict)]
        skew = (self.meta.get("clock") or {}).get("wall_minus_series_ms")
        self.skew_known = isinstance(skew, (int, float)) and not isinstance(skew, bool)
        self.skew_ms = int(skew) if self.skew_known else 0
        self.rows = self._series()
        self.marks, self.progress = self._marks()

    def _series(self):
        try:
            with open(os.path.join(self.path, "series.csv"), encoding="utf-8", newline="") as f:
                text = f.read()
        except OSError as e:
            raise InputError(f"실행 폴더 {self.path}: series.csv 를 못 읽는다({e})") from e
        lines = text.split("\n")
        if not text.endswith("\n"):
            lines = lines[:-1]                      # 쓰는 중인 마지막 조각은 버린다
        rd = csv.reader([ln for ln in lines if ln])
        head = next(rd, None)
        if not head or "tick_ms" not in head:
            raise InputError(f"실행 폴더 {self.path}: series.csv 머리줄에 tick_ms 가 없다")
        return [dict(zip(head, r)) for r in rd if len(r) == len(head)]

    def _marks(self):
        edges, prog = [], {}
        try:
            with open(os.path.join(self.path, "marks.csv"), encoding="utf-8") as f:
                for row in csv.reader(f):
                    if len(row) < 3 or row[1] not in ("start", "end", "progress"):
                        continue
                    try:
                        t = int(row[0]) - self.skew_ms
                        if row[1] == "progress":
                            prog.setdefault(row[2], []).append((t, float(row[3]), row[4] if len(row) > 4 else ""))
                        else:
                            edges.append((t, row[1], row[2]))
                    except (ValueError, IndexError):
                        continue
        except OSError:
            pass
        for pts in prog.values():
            pts.sort(key=lambda p: p[0])
        opened, segs = {}, []
        for t, kind, name in sorted(edges, key=lambda e: e[0]):
            if kind == "start":
                opened.setdefault(name, t)
            elif name in opened:
                segs.append((opened.pop(name), t, name))
        marks, count = {}, {}
        for a, b, name in sorted(segs):
            count[name] = count.get(name, 0) + 1
            marks[name if count[name] == 1 else f"{name} ({count[name]})"] = {"start": a, "end": b}
        return marks, prog

    def window(self, mark, skip_start_s, skip_end_s):
        m = self.marks.get(mark)
        if not m or "start" not in m or "end" not in m:
            raise InputError(f"실행 폴더 {self.path}: 구간 {mark!r} 의 start·end 가 없다")
        a, b = m["start"] + int(skip_start_s * 1000), m["end"] - int(skip_end_s * 1000)
        if b <= a:
            raise InputError(f"구간 {mark!r} 이 앞 {skip_start_s:g}초·뒤 {skip_end_s:g}초를 빼면 남지 않는다")
        return a, b

    def device_id(self, target):
        """gpu·nvme 경로의 대상: 열에 있는 BDF 는 그대로, 아니면 실행 폴더 topology.json 의 장치 이름(GPU0, nvme0,
        대소문자 무관) → BDF. 이름이 없는 옛 토폴로지의 GPU 는 GPU<nvidia-smi 번호>. 못 찾으면 그대로(열 없음 오류)."""
        if any(c.get("target") == target for c in self.columns):
            return target
        try:
            with open(os.path.join(self.path, "topology.json"), encoding="utf-8") as f:
                devices = json.load(f).get("devices") or []
        except (OSError, json.JSONDecodeError, AttributeError):
            return target
        for d in devices:
            idx = (d.get("gpu") or {}).get("index") if d.get("kind") == "gpu" else None
            label = d.get("label") or (f"GPU{idx}" if idx is not None else "")
            if label and label.lower() == str(target).lower():
                return d["id"]
        return target

    def path_cols(self, kind, target, priority=None):
        """경로 → 값 열 이름들(방향별). gpu·nvme 대상은 장치 이름(GPU0)으로도 받는다."""
        channel, scope = SCOPE[kind]
        if kind in ("gpu", "nvme"):
            target = self.device_id(target)
        if priority is not None:
            scope = "phy_port_priority"
        out = []
        for c in self.columns:
            if (c.get("role") == "value" and c.get("channel") == channel and c.get("target") == target
                    and c.get("scope") == scope and c.get("unit") == "GBps"):
                if priority is not None and str((c.get("dims") or {}).get("priority")) != str(priority):
                    continue
                out.append(c["col"])
        return out

    def _window_cols(self, col):
        w = next((c.get("window") for c in self.columns if c.get("col") == col), None)
        names = {c.get("col") for c in self.columns}
        ws, we = f"win.{w}.start_ms", f"win.{w}.end_ms"
        return (ws, we) if w and ws in names and we in names else None

    def mean(self, col, a, b):
        """구간 [a, b] 안에 온전히 든 창의 창 길이 가중 평균(빈 칸 뺌) → (평균 또는 None, 쓴 줄 수)."""
        win = self._window_cols(col)
        s = w = n = 0
        for r in self.rows:
            v = r.get(col, "")
            if v in ("", None):
                continue
            if win:
                try:
                    ws, we = int(float(r[win[0]])), int(float(r[win[1]]))
                except (KeyError, ValueError):
                    continue
                if not (a <= ws and we <= b and we > ws):
                    continue
                k = we - ws
            elif a <= int(float(r["tick_ms"])) <= b:
                k = 1
            else:
                continue
            s, w, n = s + float(v) * k, w + k, n + 1
        return (s / w if w > 0 else None), n

    def progress_rate(self, name, a, b):
        """[a, b] 안의 진행 점들 → (속도/초 또는 None, 단위, 점 수)."""
        pts = [p for p in self.progress.get(name, []) if a <= p[0] <= b]
        units = {p[2] for p in pts}
        if len(units) > 1:
            raise InputError(f"진행량 {name!r}: 단위가 섞였다({', '.join(sorted(units))})")
        inc = dur = 0.0
        for (t0, v0, _), (t1, v1, _) in zip(pts, pts[1:]):
            if v1 >= v0:
                inc, dur = inc + v1 - v0, dur + (t1 - t0) / 1000
        return (inc / dur if dur > 0 else None), (units.pop() if units else ""), len(pts)


def rate(run, app, a, b):
    """응용의 주 경로 평균 대역 → (값 또는 None, 단위, 쓴 줄·점 수)."""
    if app["kind"] == "progress":
        v, unit, n = run.progress_rate(app["target"], a, b)
        return v, (unit + "/s" if unit else "/s"), n
    cols = run.path_cols(app["kind"], app["target"], app["priority"])
    if not cols:
        what = f"{app['kind']}:{app['target']}" + ("" if app["priority"] is None else f" 우선순위 {app['priority']}")
        raise InputError(f"{run.path}: {what} 의 대역 열이 없다(관측 툴이 그 장치를 모으는지, 이름이 맞는지 확인)")
    means = [run.mean(c, a, b) for c in cols]
    vals = [m for m, _ in means if m is not None]
    return (sum(vals) if vals else None), "GB/s", min(n for _, n in means)


def wmmr(ret):
    top = max(ret.values())
    return None if top <= 0 else min(ret.values()) / top


def fairness(run_path, apps_doc, mark=None, from_ms=None, to_ms=None, skip_start_s=5.0, skip_end_s=2.0, paths=None):
    apps = read_apps(apps_doc)
    run = Run(run_path)
    notes = []
    if mark is not None:
        a, b = run.window(mark, skip_start_s, skip_end_s)
    elif from_ms is not None and to_ms is not None and to_ms > from_ms:
        a, b = int(from_ms), int(to_ms)
    else:
        raise InputError("구간이 없다: --mark 또는 --from·--to(ms)")
    if not run.skew_known and (mark is not None or any(isinstance(x["alone"], str) for x in apps.values())):
        notes.append("run.json 에 벽시계 − 행 시각(clock.wall_minus_series_ms)이 없어 구간 표시를 그대로 썼다")
    out_apps, ret = {}, {}
    for n, app in apps.items():
        v, unit, k = rate(run, app, a, b)
        if v is None:
            raise InputError(f"{run_path}: {n} 의 구간 [{a}, {b}] 안에 값이 없다")
        if k < 3:
            notes.append(f"{n}: 구간 안 줄·점이 {k}개뿐이다(짧은 구간)")
        if isinstance(app["alone"], str):
            al, _, _ = rate(run, app, *run.window(app["alone"], skip_start_s, skip_end_s))
            if not al:
                raise InputError(f"{run_path}: {n} 의 혼자 구간 {app['alone']!r} 에 값이 없다")
        else:
            al = float(app["alone"])
        ret[n] = v / al
        if ret[n] > FAST:
            notes.append(f"{n}: 함께 대역이 혼자의 {ret[n]:.2f}배다(혼자 구간이 대표적이지 않을 수 있다)")
        path = f"{app['kind']}:{app['target']}" + ("" if app["priority"] is None else f"/prio{app['priority']}")
        out_apps[n] = {"path": path, "unit": unit, "together": round(v, 4), "alone": round(al, 4),
                       "alone_from": app["alone"] if isinstance(app["alone"], str) else "given",
                       "retention": round(ret[n], 4)}
    value = wmmr(ret)
    top = max(ret.values())
    for n in out_apps:
        out_apps[n]["relative"] = round(ret[n] / top, 4) if top > 0 else None
    worst = min(ret, key=ret.get)
    return {
        "schema": SCHEMA, "tool_version": VERSION, "created_ms": int(time.time() * 1000),
        "inputs": dict(paths or {}, run=run_path, mark=mark),
        "window": {"from_ms": a, "to_ms": b},
        "wmmr": None if value is None else round(value, 4),
        "min_retention": round(ret[worst], 4), "worst_app": worst,
        "apps": out_apps, "notes": notes,
    }


def table(doc):
    w = doc["wmmr"]
    head = (f"구간 {doc['window']['from_ms']}~{doc['window']['to_ms']} — WMMR {'-' if w is None else f'{w:.3f}'}, "
            f"가장 낮은 유지율 {doc['min_retention']:.3f} ({doc['worst_app']})")
    lines = [head, "| 응용 | 경로 | 함께 | 혼자 | 단위 | 유지율 | 최대 대비 |", "|---|---|---|---|---|---|---|"]
    for n, x in doc["apps"].items():
        rel = "-" if x["relative"] is None else f"{x['relative']:.3f}"
        lines.append(f"| {n} | {x['path']} | {x['together']:.3f} | {x['alone']:.3f} | {x['unit']} | "
                     f"{x['retention']:.3f} | {rel} |")
    lines += [f"- {n}" for n in doc["notes"]]
    return "\n".join(lines) + "\n"
