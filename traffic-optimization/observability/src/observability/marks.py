# Copyright 2026 ACRYL Inc. and the JONATHAN GPUBASE Fabric contributors
# SPDX-License-Identifier: MPL-2.0
#
# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""작업이 스스로 남기는 구간 표시와 진행량(PROF_MARK).

실행 폴더의 `marks.csv`(계약): 머리줄 `t_ms,kind,name,value,unit`, 한 줄에 표시 하나. 앞 세 칸만 있는 줄
(예전 형식 `t_ms,kind,name`)도 받는다.
- t_ms: UTC epoch 밀리초(정수). kind: start | end | mark | progress. name: 이름(쉼표·따옴표·줄바꿈 없이).
- value·unit(선택): 수 하나와 단위(예: `1200,steps`). progress 는 value 가 꼭 있어야 하고, 그 이름의 **누적**
  진행량이다(스텝·샘플·바이트를 지금까지 얼마나 했나). 두 progress 줄의 차이 / 시간이 처리 속도다.
- 이름 규칙(권장): 작업이 여럿이면 `작업/단계`(예 `A/train`), 분산 작업은 `작업.r<rank>/단계`.
- start 와 end 는 같은 이름끼리 짝이 된다. 같은 이름이 이미 열려 있는데 다시 start 하면 그 start 는 버린다.
  짝 없는 end 도 버린다. 끝날 때까지 닫히지 않은 구간은 작업 끝(없으면 마지막 줄)에서 닫고 open=True 로 둔다.
  같은 이름의 구간이 여러 번 나오면 두 번째부터 `이름 (2)` 처럼 번호를 붙인다.
- mark 는 한 시점(점선)이다.

collect 는 실행 폴더에 이 파일(머리줄만)을 만든다.
- 명령을 감싸면(작업 프로파일) 작업에 환경 변수 PROF_MARK=<절대 경로> 를 넘기고, 첫 start 부터 표시한 구간만
  저장한다(store.py).
- 감싸지 않으면(상시) 저장 방식은 그대로다. 같이 도는 작업들이 PROF_MARK 를 그 파일로 두고 표시를 남기면
  나중에 구간·진행량을 읽는다(② 확인). 상시 실행의 이 파일은 자르지 않으므로 progress 는 초당 한 줄 이하로 쓴다.

작업과 그 자식은 줄 하나를 한 번의 write 로 덧붙인다(같은 호스트의 로컬 파일에 O_APPEND 라 줄이 섞이지
않는다. 공유 파일시스템에는 쓰지 않는다). 예:

    import os, time
    def mark(kind, name, value=None, unit=""):
        p = os.environ.get("PROF_MARK")
        if p:
            tail = "" if value is None else f",{value},{unit}"
            with open(p, "a") as f:
                f.write(f"{time.time_ns() // 1_000_000},{kind},{name}{tail}\\n")

셸에서는 `python -m observability mark start train`, `... mark progress A/train 1200 --unit steps`
(PROF_MARK 를 읽는다). PROF_MARK 가 없으면 아무것도 하지 않는다. 형식에 맞지 않는 줄은 버리고 센다.
"""
import math
import os
import re
import sys
import time
from typing import NamedTuple, Optional

ENV = "PROF_MARK"
FILE = "marks.csv"
HEADER = "t_ms,kind,name,value,unit\n"
HEADERS = (HEADER.strip(), "t_ms,kind,name")
KINDS = ("start", "end", "mark", "progress")
NAME = re.compile(r'^[^,"\r\n]{1,200}$')
UNIT = re.compile(r'^[^,"\r\n]{0,20}$')


class Mark(NamedTuple):
    t_ms: int
    kind: str
    name: str
    value: Optional[float] = None
    unit: str = ""


def _value(text):
    try:
        v = float(text)
    except ValueError:
        return None
    return v if math.isfinite(v) else None


def _fmt(value):
    """누적 바이트처럼 큰 수도 자릿수를 잃지 않게: 정수면 정수로, 아니면 repr."""
    v = float(value)
    return str(int(v)) if v.is_integer() and abs(v) < 1e18 else repr(v)


def parse_line(line):
    """→ Mark 또는 None(머리줄·빈 줄·깨진 줄)."""
    p = line.rstrip("\r\n").split(",")
    if len(p) not in (3, 5) or not p[0].isdigit() or p[1] not in KINDS or not NAME.match(p[2].strip()):
        return None
    value, unit = None, ""
    if len(p) == 5:
        value, unit = _value(p[3].strip()), p[4].strip()
        if value is None or not UNIT.match(unit):
            return None
    if p[1] == "progress" and value is None:
        return None
    return Mark(int(p[0]), p[1], p[2].strip(), value, unit)


class Reader:
    """marks.csv 를 덧붙는 만큼 읽는다(수집 중 틱마다). 끝에 줄바꿈이 없는 조각은 다음에 읽는다."""

    def __init__(self, path):
        self.path, self.pos, self.rest, self.bad = path, 0, b"", 0

    def new(self):
        try:
            with open(self.path, "rb") as f:
                f.seek(self.pos)
                data = f.read()
        except OSError:
            return []
        self.pos += len(data)
        data = self.rest + data
        *lines, self.rest = data.split(b"\n")
        out = []
        for raw in lines:
            text = raw.decode("utf-8", "replace")
            e = parse_line(text)
            if e:
                out.append(e)
            elif text.strip() and text.strip() not in HEADERS:
                self.bad += 1
        return out


def read(path):
    """→ ([Mark] 시각 순, 버린 줄 수). 파일이 없으면 ([], 0)."""
    if not os.path.exists(path):
        return [], 0
    r = Reader(path)
    entries = r.new()
    if r.rest.strip():
        e = parse_line(r.rest.decode("utf-8", "replace"))
        if e:
            entries.append(e)
        else:
            r.bad += 1
    return sorted(entries, key=lambda e: e[0]), r.bad


def segments(entries, end_ms=None):
    """표시 → (구간 [{name, start_ms, end_ms, open}], 점 [(name, t_ms)]). entries 는 시각 순."""
    opened, segs, points, count = {}, [], [], {}
    for t, kind, name, *_ in entries:
        if kind == "mark":
            points.append((name, t))
        elif kind == "start":
            opened.setdefault(name, t)
        elif kind == "end" and name in opened:
            segs.append({"name": name, "start_ms": opened.pop(name), "end_ms": t, "open": False})
    last = end_ms if end_ms is not None else max([e[0] for e in entries], default=None)
    for name, t in opened.items():
        segs.append({"name": name, "start_ms": t, "end_ms": max(t, last or t), "open": True})
    segs.sort(key=lambda s: s["start_ms"])
    for s in segs:
        count[s["name"]] = count.get(s["name"], 0) + 1
        if count[s["name"]] > 1:
            s["name"] = f"{s['name']} ({count[s['name']]})"
    return segs, points


def progress(entries):
    """progress 줄 → {이름: {"unit": 단위, "points": [(t_ms, 누적값)]}} (시각 순)."""
    out = {}
    for e in entries:
        if e[1] == "progress":
            item = out.setdefault(e[2], {"unit": e[4] if len(e) > 4 else "", "points": []})
            item["points"].append((e[0], e[3]))
    return out


def write(path, kind, name, t_ms=None, value=None, unit=""):
    """한 줄 덧붙이기(한 번의 write). 줄이 잘려 쓰이면 OSError."""
    bad_value = value is not None and _value(str(value)) is None
    if kind not in KINDS or not NAME.match(name) or not UNIT.match(unit or "") or bad_value \
            or (kind == "progress" and value is None):
        raise ValueError(f"표시가 잘못됐다: {kind} {name!r} {value!r} {unit!r} (kind 는 start·end·mark·progress, "
                         "이름·단위에 쉼표·따옴표 없이, progress 는 수가 있어야 한다)")
    tail = "" if value is None else f",{_fmt(value)},{unit or ''}"
    line = f"{int(time.time() * 1000) if t_ms is None else int(t_ms)},{kind},{name}{tail}\n".encode()
    fd = os.open(path, os.O_WRONLY | os.O_APPEND | os.O_CREAT, 0o644)
    try:
        n = os.write(fd, line)
    finally:
        os.close(fd)
    if n != len(line):
        raise OSError(f"표시 줄이 잘려 쓰였다({n}/{len(line)} 바이트): {path}")


def cmd_mark(args):
    path = args.file or os.environ.get(ENV)
    if not path:
        return 0                      # 감싸지 않고 돌릴 때: 조용히 아무것도 하지 않는다
    try:
        write(path, args.kind, args.name, value=args.value, unit=args.unit or "")
    except (ValueError, OSError) as e:
        print(e, file=sys.stderr)
        return 2
    return 0
