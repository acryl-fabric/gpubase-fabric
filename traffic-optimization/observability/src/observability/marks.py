# Copyright 2026 ACRYL Inc. and the JONATHAN GPUBASE Fabric contributors
# SPDX-License-Identifier: MPL-2.0
#
# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""작업이 스스로 남기는 구간 표시(PROF_MARK).

실행 폴더의 `marks.csv`(계약): 머리줄 `t_ms,kind,name`, 한 줄에 표시 하나.
- t_ms: UTC epoch 밀리초(정수). kind: start | end | mark. name: 이름(쉼표·따옴표·줄바꿈 없이).
- start 와 end 는 같은 이름끼리 짝이 된다. 같은 이름이 이미 열려 있는데 다시 start 하면 그 start 는 버린다.
  짝 없는 end 도 버린다. 끝날 때까지 닫히지 않은 구간은 작업 끝(없으면 마지막 줄)에서 닫고 open=True 로 둔다.
  같은 이름의 구간이 여러 번 나오면 두 번째부터 `이름 (2)` 처럼 번호를 붙인다.
- mark 는 한 시점(점선)이다.

collect -- 명령 은 작업을 띄우기 전에 이 파일(머리줄만)을 만들고 작업에 환경 변수 PROF_MARK=<절대 경로> 를
넘긴다. 작업과 그 자식은 줄 하나를 한 번의 append 로 덧붙인다(O_APPEND 라 줄이 섞이지 않는다). 예:

    import os, time
    def mark(kind, name):
        p = os.environ.get("PROF_MARK")
        if p:
            with open(p, "a") as f:
                f.write(f"{time.time_ns() // 1_000_000},{kind},{name}\\n")

셸에서는 `python -m observability mark start train`(PROF_MARK 를 읽는다). 감싸지 않고 돌리면 PROF_MARK 가
없어 아무것도 하지 않는다. 형식에 맞지 않는 줄은 버리고 센다.
"""
import os
import re
import sys
import time

ENV = "PROF_MARK"
FILE = "marks.csv"
HEADER = "t_ms,kind,name\n"
KINDS = ("start", "end", "mark")
NAME = re.compile(r'^[^,"\r\n]{1,200}$')


def parse_line(line):
    """→ (t_ms, kind, name) 또는 None(머리줄·빈 줄·깨진 줄)."""
    p = line.rstrip("\r\n").split(",")
    if len(p) != 3 or not p[0].isdigit() or p[1] not in KINDS or not NAME.match(p[2].strip()):
        return None
    return int(p[0]), p[1], p[2].strip()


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
            elif text.strip() and text.strip() != HEADER.strip():
                self.bad += 1
        return out


def read(path):
    """→ ([(t_ms, kind, name)] 시각 순, 버린 줄 수). 파일이 없으면 ([], 0)."""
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
    for t, kind, name in entries:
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


def write(path, kind, name, t_ms=None):
    """한 줄 덧붙이기(한 번의 write)."""
    if kind not in KINDS or not NAME.match(name):
        raise ValueError(f"표시가 잘못됐다: {kind} {name!r} (kind 는 start·end·mark, 이름에 쉼표·따옴표 없이)")
    line = f"{int(time.time() * 1000) if t_ms is None else int(t_ms)},{kind},{name}\n"
    fd = os.open(path, os.O_WRONLY | os.O_APPEND | os.O_CREAT, 0o644)
    try:
        os.write(fd, line.encode())
    finally:
        os.close(fd)


def cmd_mark(args):
    path = args.file or os.environ.get(ENV)
    if not path:
        return 0                      # 감싸지 않고 돌릴 때: 조용히 아무것도 하지 않는다
    try:
        write(path, args.kind, args.name)
    except (ValueError, OSError) as e:
        print(e, file=sys.stderr)
        return 2
    return 0
