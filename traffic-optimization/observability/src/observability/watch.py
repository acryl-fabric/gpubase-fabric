# Copyright 2026 ACRYL Inc. and the JONATHAN GPUBASE Fabric contributors
# SPDX-License-Identifier: MPL-2.0
#
# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""터미널 실시간 화면. collect 와 같은 수집 루프를 파일 없이 돌리고, 줄마다 장치별 최근 값을 다시 그린다.

현장 진단용이다(SSH 로 들어가 "지금 어느 링크가 바쁜가"). 화면 지우기는 ANSI 이스케이프로 한다(셸 호출 없음).
"""
import sys
import time

from .collect import CHANNELS, Collector
from .timeline import strips

CLEAR = "\033[H\033[2J"


def _fmt(v, unit):
    if v is None:
        return "  -  "
    if unit == "GB/s":
        return f"{v:6.2f}"
    return f"{v:6.3g}"


def render(collector, row):
    """한 줄의 값 → 화면 글자."""
    cols = {c["col"]: c for c in collector.columns.dictionary()}
    when = time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(row["tick_ms"] / 1000))
    lines = [f"{collector.node or '노드'}  {when}(현지)  모드 {collector.mode}  간격 {collector.interval_ms} ms"
             f"  읽기 {row.get('read_ms', 0):.1f} ms", ""]
    for title, sub, kind, charts in strips(collector.topo, collector.columns.dictionary()):
        parts = []
        for name, ymax, unit, series in charts:
            vals = []
            for sname, col, _ in series:
                if isinstance(col, tuple):          # ("div", 분자, 분모, 배율): NVMe 평균 지연
                    a, b = row.get(col[1]), row.get(col[2])
                    vals.append((sname, a / b * col[3] if a is not None and b else None))
                    continue
                group_cols = col if isinstance(col, list) else [col]     # pause 는 방향별 합
                vs = [row.get(c) for c in group_cols]
                v = sum(vs) if all(x is not None for x in vs) else None
                if v is not None and cols[group_cols[0]].get("kind") == "increment":
                    g = cols[group_cols[0]]["group"]
                    a, b = row.get(f"win.{g}.start_ms"), row.get(f"win.{g}.end_ms")
                    v = v / ((b - a) / 1000) if a is not None and b and b > a else None
                vals.append((sname, v))
            if all(v is None for _, v in vals):
                continue
            txt = " ".join(f"{n} {_fmt(v, unit)}" for n, v in vals)
            peak = max((v for _, v in vals if v is not None), default=None)
            cap = ymax if isinstance(ymax, (int, float)) else None          # "shared:…" 는 용량이 아니다
            pct = f" ({100 * peak / cap:3.0f}%)" if cap and unit == "GB/s" and peak is not None else ""
            parts.append(f"{name.split(' (')[0]}: {txt} {unit}{pct}")
        lines.append(f"{title:<16} {sub[:22]:<22} " + ("  |  ".join(parts) if parts else "(이번 줄에 값 없음)"))
    skipped = [g for g in collector.groups if row.get(f"status.{g}") not in ("ok", "skip", None)]
    if skipped:
        lines += ["", "묶음 상태: " + ", ".join(f"{g}={row.get(f'status.{g}')}" for g in skipped)]
    return "\n".join(lines) + "\n"


def cmd_watch(args, env=None):
    from .hostenv import HostEnv
    env = env or HostEnv()
    names = args.channels.split(",") if args.channels else None
    for n in names or []:
        if n not in CHANNELS:
            print(f"알 수 없는 채널: {n} (가능: {', '.join(CHANNELS)})", file=sys.stderr)
            return 2
    out = sys.stdout
    holder = {}

    def on_row(row):
        text = render(holder["c"], row)
        out.write(text if args.once else CLEAR + text)
        out.flush()
    c = Collector(env, None, mode=args.mode, interval_ms=round(args.interval * 1000) if args.interval else None,
                  channels=names, tools=not args.no_tools, node=args.node, on_row=on_row,
                  max_rows=1 if args.once else None, sleep=time.sleep)
    holder["c"] = c
    c.run()
    return 0
