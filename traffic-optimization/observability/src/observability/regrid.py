# Copyright 2026 ACRYL Inc. and the JONATHAN GPUBASE Fabric contributors
# SPDX-License-Identifier: MPL-2.0
#
# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""실행 폴더의 값 열을 공통 시간 칸(기본 1초)으로 다시 묶는다(경합 분석용).

값은 그 값을 만든 창(win.<묶음>.start_ms ~ end_ms)의 것이다. 칸 [s, s+step) 마다:
- rate·ratio·gauge: 창이 칸과 겹친 시간으로 가중한 평균. 칸보다 긴 창(느린 묶음)의 값을 여러 칸에 펼친
  경우 spread=True 로 둔다(그 칸 안의 변화는 모른다).
- increment: 창 동안 늘어난 양 / 창 길이 → 초당 값으로 바꾼 뒤 rate 와 같이(as_rate=True).
- state: 창 끝 시각의 수준값이다. 창 끝이 든 칸에만 둔다(펼치지 않는다). 칸에 여럿이면 마지막 값.
칸의 값은 유효한 창이 칸을 min_cover(기본 절반) 이상 덮을 때만 낸다. 아니면 None(관측 없음). 0 은 "셌는데 0" 이다.

버리는 것: 값 칸이 비었거나 수가 아닌 줄, 창 열이 없는 줄(그 묶음을 이번에 읽지 않음, status=skip), 같은 열에서
이미 본 창과 같은 창(중복). 묶음 상태가 partial·reset 이어도 값이 있는 열은 쓴다(그 줄의 다른 대상이 실패했을
뿐이다). window_ok=0(읽기가 늦은 줄)은 쓰되 degraded 로 센다.
"""
import bisect
from typing import NamedTuple, Optional

from .runin import num
from .summary import quantile

STEP_MS = 1000
MIN_COVER = 0.5


class Cell(NamedTuple):
    value: Optional[float]
    cover_ms: int           # 유효한 창이 칸을 덮은 시간
    spread: bool            # 칸보다 긴 창의 값을 펼침
    degraded: bool          # window_ok=0 인 줄이 섞임


class Index:
    """한 실행의 줄을 틱 순으로 찾기 쉽게."""

    def __init__(self, run):
        self.run = run
        self.ticks = [int(r["tick_ms"]) for r in run.rows]
        self.max_period = max([int((g or {}).get("period_ms") or 0) for g in (run.run.get("groups") or {}).values()]
                              + [run.interval_ms])

    def rows_between(self, a, b):
        """창이 [a, b) 와 겹칠 수 있는 줄(틱이 a 이후 b + 가장 긴 주기 이전)."""
        i = bisect.bisect_right(self.ticks, a)
        j = bisect.bisect_right(self.ticks, b + self.max_period)
        return self.run.rows[i:j]


def _windows(idx, col, a, b):
    """열 하나의 유효한 (start, end, value, degraded) 목록(중복 창 제거)."""
    g = col.get("window") or col.get("group")
    ks, ke, kv = f"win.{g}.start_ms", f"win.{g}.end_ms", col["col"]
    seen, out = set(), []
    for r in idx.rows_between(a, b):
        s, e, v = r.get(ks), r.get(ke), num(r.get(kv))
        if not s or not e or v is None:
            continue
        s, e = int(s), int(e)
        if e <= s or (s, e) in seen:
            continue
        seen.add((s, e))
        out.append((s, e, v, r.get("window_ok") == "0"))
    return out


def regrid(idx, col, a, b, step=STEP_MS, min_cover=MIN_COVER):
    """열 하나 → [a, b) 의 칸 목록(Cell). 칸 수 = (b - a) // step."""
    n = max(0, (b - a) // step)
    kind = col.get("kind")
    acc = [[0, 0.0, False, False] for _ in range(n)]        # [덮은 ms, 값×ms, spread, degraded]
    last_state = [None] * n
    for s, e, v, bad in _windows(idx, col, a, b):
        if kind == "state":
            if a <= e - 1 < a + n * step:
                k = (e - 1 - a) // step
                last_state[k] = (e, v, bad)
            continue
        val = v / ((e - s) / 1000) if kind == "increment" else v
        lo_k = max(0, (s - a) // step)
        hi_k = min(n - 1, (e - 1 - a) // step)
        for k in range(lo_k, hi_k + 1):
            c0, c1 = a + k * step, a + (k + 1) * step
            ov = min(e, c1) - max(s, c0)
            if ov <= 0:
                continue
            cell = acc[k]
            cell[0] += ov
            cell[1] += val * ov
            cell[2] = cell[2] or (e - s) > 1.5 * step
            cell[3] = cell[3] or bad
    out = []
    for k in range(n):
        if kind == "state":
            st = last_state[k]
            out.append(Cell(st[1], step, False, st[2]) if st else Cell(None, 0, False, False))
            continue
        cov, sx, spread, bad = acc[k]
        cov = min(cov, step)
        if cov >= min_cover * step and acc[k][0] > 0:
            out.append(Cell(sx / acc[k][0], cov, spread, bad))
        else:
            out.append(Cell(None, cov, spread, bad))
    return out


def values(cells):
    return [c.value for c in cells]


def regrid_sum(idx, cols, a, b, step=STEP_MS, min_cover=MIN_COVER):
    """여러 열의 칸별 합(하나라도 None 이면 None). 열이 없으면 None."""
    if not cols:
        return None
    parts = [regrid(idx, c, a, b, step, min_cover) for c in cols]
    out = []
    for cells in zip(*parts):
        if any(c.value is None for c in cells):
            out.append(Cell(None, min(c.cover_ms for c in cells), any(c.spread for c in cells),
                            any(c.degraded for c in cells)))
        else:
            out.append(Cell(sum(c.value for c in cells), min(c.cover_ms for c in cells), any(c.spread for c in cells),
                            any(c.degraded for c in cells)))
    return out


def integral(idx, col, a, b):
    """rate 열의 [a, b) 적분(값 × 겹친 초). 재집계가 양을 보존하는지 보는 기준."""
    tot = 0.0
    for s, e, v, _ in _windows(idx, col, a, b):
        ov = min(e, b) - max(s, a)
        if ov > 0:
            tot += v * ov / 1000
    return tot


def stats(xs):
    """칸 값(None 제외) → {n, p50, p95, max, mean}. summary 와 같은 선형 보간 분위수."""
    v = sorted(x for x in xs if x is not None)
    if not v:
        return {"n": 0, "p50": None, "p95": None, "max": None, "mean": None}
    return {"n": len(v), "p50": quantile(v, 0.5), "p95": quantile(v, 0.95), "max": v[-1], "mean": sum(v) / len(v)}
