# Copyright 2026 ACRYL Inc. and the JONATHAN GPUBASE Fabric contributors
# SPDX-License-Identifier: MPL-2.0
#
# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""채널 계약.

채널은 읽기 묶음(group) 단위로 읽는다. 한 묶음의 필드는 한 번의 읽기로 같은 스냅샷 시각을 쓴다.
필드 하나가 series.csv 의 값 열 하나이고, 열 사전에 대상·지표·단위·값 종류·범위·방향·차원·출처·검증
상태를 남긴다. 값은 공통 규칙으로 계산한다.

- 누적 카운터(calc=rate|increment): 양 끝 스냅샷에 원본 키가 모두 있을 때만 차분한다. 원본마다 감소
  (리셋)를 검사하고, 여러 원본을 합하는 필드는 하나라도 빠지거나 리셋되면 빈 값이다.
- 상태값(calc=state): 이번 스냅샷의 값.
- 0 은 "셌는데 0"일 때만 나온다. 못 읽은 값은 None(CSV 빈 칸).

가용성(시작 때, 대상·필드별): ok | disabled | unsupported | denied | timeout | error.
행의 묶음 상태: ok | skip | partial | timeout | error | reset.
"""
import math
from dataclasses import dataclass, field

AVAILABILITY = ("ok", "disabled", "unsupported", "denied", "timeout", "error")
ROW_STATUS = ("ok", "skip", "partial", "timeout", "error", "reset")
CALC = ("rate", "increment", "state")
KIND = ("rate", "increment", "state", "ratio", "gauge")
VERIFIED = ("measured", "documented", "unverified")


@dataclass
class Field:
    channel: str
    group: str
    target: str               # 대상 id (topology.py 의 id 형식)
    metric: str               # 차원을 포함한 지표 이름 (예: to_host, rx_prio3_pause)
    unit: str                 # GBps, per_s, count, pct, ratio, gts, lanes …
    kind: str                 # rate | increment | state | ratio | gauge(온도·전력처럼 창 안 평균을 내는 수준값)
    keys: tuple               # 스냅샷에서 이 필드를 만드는 원본 키들
    calc: str = "rate"        # rate | increment | state
    scale: float = 1.0        # (차분 합 × scale) / 경과초, 또는 차분 합 × scale, 또는 값 × scale
    scope: str | None = None  # 측정 범위 코드(§4.2)
    direction: str | None = None
    dims: dict = field(default_factory=dict)
    source: str = ""
    verified: str = "documented"
    topo_ref: str | None = None
    role: str = "value"       # value | quality(값 열을 해석하는 보조 열, 예: GPU 샘플 수)
    quality_of: str | None = None   # quality 열이 설명하는 값 열의 지표 이름(같은 대상)
    col: str | None = None    # 열 이름(ColumnSet 이 정한다)

    def __post_init__(self):
        assert self.kind in KIND and self.calc in CALC and self.verified in VERIFIED, self


@dataclass
class Availability:
    """시작 때 대상 하나(또는 필드 하나)를 쓸 수 있는지."""
    channel: str
    target: str
    status: str
    reason: str = ""
    metric: str | None = None

    def as_dict(self):
        d = {"channel": self.channel, "target": self.target, "status": self.status}
        if self.metric:
            d["metric"] = self.metric
        if self.reason:
            d["reason"] = self.reason
        return d


@dataclass
class Snapshot:
    """한 묶음을 한 번 읽은 결과. 시각은 단조 시계(초)."""
    t0: float
    t1: float
    values: dict              # 원본 키 → 숫자
    fail: dict = field(default_factory=dict)    # 대상 id → 코드(timeout, error, denied …)

    @property
    def t(self):
        return (self.t0 + self.t1) / 2


def _finite(v):
    return isinstance(v, (int, float)) and not isinstance(v, bool) and math.isfinite(v)


def compute(fields, prev, cur):
    """묶음의 필드 값 → ({열: 값 또는 None}, {대상: 코드}, 리셋이 있었나)."""
    out, fail, reset = {}, dict(cur.fail), False
    elapsed = cur.t - prev.t if prev is not None else None
    for f in fields:
        if f.calc == "state":
            vals = [cur.values.get(k) for k in f.keys]
            out[f.col] = sum(vals) * f.scale if vals and all(_finite(v) for v in vals) else None
            continue
        if prev is None or not elapsed or elapsed <= 0:
            out[f.col] = None
            continue
        total, ok = 0, True
        for k in f.keys:
            a, b = prev.values.get(k), cur.values.get(k)
            if not (_finite(a) and _finite(b)):
                ok = False
                break
            if b < a:
                ok, reset = False, True
                fail.setdefault(f.target, "reset")
                break
            total += b - a
        if not ok:
            out[f.col] = None
            continue
        out[f.col] = total * f.scale / elapsed if f.calc == "rate" else total * f.scale
    return out, fail, reset


def group_status(values, fail, reset, read_status="ok"):
    """묶음의 행 상태."""
    if read_status != "ok":
        return read_status
    if reset:
        return "reset"
    if not values:
        return "ok" if not fail else "error"
    filled = sum(v is not None for v in values.values())
    if filled == len(values):
        return "ok"
    return "partial" if filled else ("timeout" if "timeout" in fail.values() else "error")


class Channel:
    """채널 구현의 틀. 하위 클래스가 groups·probe·read 를 채운다."""
    name = ""

    def groups(self, mode):
        """{묶음 이름: 최소 주기(ms)} — 이 모드에서 켜는 묶음."""
        raise NotImplementedError

    def probe(self, env, topo, mode):
        """→ (필드 목록, 가용성 목록). 실제로 한 번 읽어 보고 정한다."""
        raise NotImplementedError

    def read(self, env, group, clock):
        """→ Snapshot."""
        raise NotImplementedError

    def start(self, env, clock):
        """수집을 시작할 때(스트림을 띄우는 채널만)."""

    def stop(self):
        """수집을 끝낼 때. 띄운 프로세스와 스레드를 회수한다."""
