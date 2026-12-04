# Copyright 2026 ACRYL Inc. and the JONATHAN GPUBASE Fabric contributors
# SPDX-License-Identifier: MPL-2.0
#
# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""경합 분석(predict·rank)이 읽는 실행 폴더.

collect 의 실행 폴더(run.json·topology.json·series.csv·marks.csv)를 읽어, 시각을 시계열 기준으로 맞춘 구간과
진행량을 준다. 수집 중인 폴더도 읽는다(덜 쓴 마지막 줄은 버린다).

시각: series.csv 의 시각은 시작 때 잡은 UTC + 단조 경과다. marks.csv 의 시각은 작업이 적은 벽시계다. 실행 중에
NTP 가 벽시계를 옮겼으면 둘이 어긋나므로, run.json 의 clock.wall_minus_series_ms(벽시계 − 행 시각)를 빼서 표시
시각을 행 시각으로 옮긴다. 값이 없으면 0 으로 보고 skew_known=False 로 둔다.

구간(marks.segments 와 같은 짝 규칙): 같은 이름의 start·end 가 짝이다. 이미 열린 이름의 start 와 짝 없는 end 는
버린다. 끝까지 닫히지 않은 구간은 작업 끝(없으면 실행 끝, 그것도 없으면 마지막 표시)에서 닫고 open=True 로 둔다.
marks.segments 는 반복 이름에 " (2)" 를 붙이지만, 여기서는 원래 이름과 반복 번호(instance, 1부터)를 따로 둔다.
이름은 `작업/단계` 로 읽는다(빗금이 없으면 단계는 빈 문자열). 행이 남은 범위 밖으로 나간 부분은 잘라 내고
truncated=True 로 둔다.

진행량(progress): 이름마다 누적값의 점들. 같은 시각의 점은 마지막 것만 쓴다. 누적값이 줄면 리셋으로 보고
그 앞뒤를 잇지 않는다. 단위가 섞이면 속도를 내지 않는다.
"""
import json
import os
from typing import NamedTuple, Optional

from . import marks as mk
from .page import tail_rows

INPUT_FILES = ("run.json", "topology.json", "series.csv", "marks.csv", "events.jsonl", "summary.json")


class Segment(NamedTuple):
    name: str               # 원래 이름(작업/단계)
    job: str
    phase: str
    instance: int           # 같은 이름의 몇 번째 구간(1부터)
    start_ms: int           # 행 시각 기준
    end_ms: int
    open: bool
    truncated: bool


def split_name(name):
    job, _, phase = name.partition("/")
    return job, phase


class RunIn:
    """실행 폴더 하나. 값 열(role=value)과 줄, 구간, 진행량."""

    def __init__(self, path):
        self.path = os.fspath(path)
        if not os.path.exists(os.path.join(self.path, "run.json")):
            raise FileNotFoundError(f"{self.path}: run.json 이 없다(collect 의 실행 폴더가 아니다)")
        with open(os.path.join(self.path, "run.json"), encoding="utf-8") as f:
            self.run = json.load(f)
        tp = os.path.join(self.path, "topology.json")
        self.topo = {}
        if os.path.exists(tp):
            with open(tp, encoding="utf-8") as f:
                self.topo = json.load(f)
        self.rows = tail_rows(os.path.join(self.path, "series.csv"))
        self.live = os.path.exists(os.path.join(self.path, ".lock"))
        self.node = self.run.get("node") or ""
        self.run_id = self.run.get("run_id")
        self.interval_ms = int(self.run.get("interval_ms") or 1000)
        self.columns = [c for c in self.run.get("columns") or [] if c.get("role") == "value"]
        skew = (self.run.get("clock") or {}).get("wall_minus_series_ms")
        self.skew_known = isinstance(skew, (int, float))
        self.skew_ms = int(skew) if self.skew_known else 0
        entries, self.bad_marks = mk.read(os.path.join(self.path, mk.FILE))
        self.marks = [e._replace(t_ms=e.t_ms - self.skew_ms) for e in entries]
        self.data_from, self.data_to = self._data_range()
        self.segments = self._segments()
        self.progress = self._progress()

    # ------------------------------------------------------------------ 범위·열
    def _data_range(self):
        """행이 덮는 시각 [첫 창 시작, 마지막 틱]. 줄이 없으면 (None, None)."""
        if not self.rows:
            return None, None
        starts = []
        for k, v in self.rows[0].items():
            if k.startswith("win.") and k.endswith(".start_ms") and v:
                starts.append(int(v))
        first_tick = int(self.rows[0]["tick_ms"])
        return min(starts + [first_tick - self.interval_ms]), int(self.rows[-1]["tick_ms"])

    def find(self, metric, target=None, channel=None, scope=None):
        """조건에 맞는 값 열 사전 목록."""
        return [c for c in self.columns if c.get("metric") == metric
                and (target is None or c.get("target") == target)
                and (channel is None or c.get("channel") == channel)
                and (scope is None or c.get("scope") == scope)]

    # ------------------------------------------------------------------ 구간
    def _end_of_run(self):
        task = self.run.get("task") or {}
        for t in (task.get("end_ms"), self.run.get("ended_ms")):
            if isinstance(t, (int, float)):
                return int(t)
        return max([e.t_ms for e in self.marks], default=None)

    def _segments(self):
        opened, out, count = {}, [], {}
        for e in self.marks:
            if e.kind == "start":
                opened.setdefault(e.name, e.t_ms)
            elif e.kind == "end" and e.name in opened:
                out.append((e.name, opened.pop(e.name), e.t_ms, False))
        last = self._end_of_run()
        for name, t in opened.items():
            out.append((name, t, max(t, last if last is not None else t), True))
        out.sort(key=lambda s: (s[1], s[0]))
        segs = []
        for name, a, b, is_open in out:
            count[name] = count.get(name, 0) + 1
            trunc = False
            if self.data_from is not None:
                if a < self.data_from:
                    a, trunc = self.data_from, True
                if b > self.data_to:
                    b, trunc = self.data_to, True
                if b < a:
                    b = a
            job, phase = split_name(name)
            segs.append(Segment(name, job, phase, count[name], a, b, is_open, trunc))
        return segs

    def segments_of(self, job=None, name=None):
        return [s for s in self.segments if (job is None or s.job == job) and (name is None or s.name == name)]

    def jobs(self):
        out = []
        for s in self.segments:
            if s.job not in out:
                out.append(s.job)
        for n in self.progress:
            j = split_name(n)[0]
            if j not in out:
                out.append(j)
        return out

    # ------------------------------------------------------------------ 진행량
    def _progress(self):
        out = {}
        for e in self.marks:
            if e.kind == "progress":
                out.setdefault(e.name, []).append((e.t_ms, e.value, e.unit or ""))
        for name, pts in out.items():
            pts.sort(key=lambda p: p[0])
            dedup = []
            for p in pts:
                if dedup and dedup[-1][0] == p[0]:
                    dedup[-1] = p                       # 같은 시각은 마지막 것
                else:
                    dedup.append(p)
            out[name] = dedup
        return out

    def progress_rate(self, name, a, b):
        """[a, b] 안의 진행 점들로 평균 속도 → (속도/초, 단위, 쓴 점 수, 주석 목록). 못 내면 속도 None."""
        pts = [p for p in self.progress.get(name, []) if a <= p[0] <= b]
        notes = []
        units = {p[2] for p in pts}
        if len(units) > 1:
            return None, None, len(pts), ["단위가 섞였다: " + ", ".join(sorted(units))]
        unit = units.pop() if units else None
        inc, dur = 0.0, 0.0
        for (t0, v0, _), (t1, v1, _) in zip(pts, pts[1:]):
            if v1 < v0:
                notes.append("리셋")
                continue
            inc += v1 - v0
            dur += (t1 - t0) / 1000
        if dur <= 0:
            return None, unit, len(pts), notes + ["진행 점이 둘 미만"]
        return inc / dur, unit, len(pts), notes

    def progress_bins(self, name, a, b, step_ms=1000):
        """[a, b) 를 step 칸으로 나눠 칸마다 진행 속도(선형 보간, 리셋 구간은 None)."""
        pts = self.progress.get(name, [])
        if len(pts) < 2:
            return None
        n = (b - a) // step_ms

        def cum(t):
            for (t0, v0, _), (t1, v1, _) in zip(pts, pts[1:]):
                if t0 <= t <= t1:
                    if v1 < v0:
                        return None
                    return v0 + (v1 - v0) * (t - t0) / (t1 - t0) if t1 > t0 else v1
            return None
        out = []
        for k in range(n):
            x0, x1 = cum(a + k * step_ms), cum(a + (k + 1) * step_ms)
            out.append(None if x0 is None or x1 is None or x1 < x0 else (x1 - x0) * 1000 / step_ms)
        return out


def protected_paths(run_dirs, extra=()):
    """출력이 덮으면 안 되는 입력 파일(실제 경로)."""
    out = set()
    for d in run_dirs:
        for f in INPUT_FILES:
            out.add(os.path.realpath(os.path.join(d, f)))
        out.add(os.path.realpath(d))
    for p in extra:
        out.add(os.path.realpath(p))
    return out


def check_output(out, protected):
    """출력 경로가 입력과 같거나(별칭 포함) 입력 폴더 자체면 이유를, 괜찮으면 None."""
    if out in (None, "-"):
        return None
    if os.path.realpath(out) in protected:
        return f"{out}: 입력 파일(또는 폴더)과 같은 경로라 쓰지 않는다"
    return None


def num(v) -> Optional[float]:
    try:
        x = float(v)
    except (TypeError, ValueError):
        return None
    return x if x == x and x not in (float("inf"), float("-inf")) else None
