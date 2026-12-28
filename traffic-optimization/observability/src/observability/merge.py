# Copyright 2026 ACRYL Inc. and the JONATHAN GPUBASE Fabric contributors
# SPDX-License-Identifier: MPL-2.0
#
# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""merge: 여러 실행 폴더(보통 노드마다 하나)의 series.csv 를 tick_ms 로 맞대어 한 표로 붙인다.

- 키는 각 줄의 tick_ms(수집기가 적은 격자점) 그대로다. 재집계·보간은 하지 않는다(외부 조인: 어느 한 실행에만
  있는 격자점은 다른 실행 칸이 빈다). 간격(interval_ms)이 다른 실행은 거부한다.
- 출력 열: tick_ms, t_end, 그리고 실행마다 `<노드>/<원본 열>`. 노드 이름(run.json 의 node)이 겹치면 거부한다.
  노드 이름은 이름표일 뿐이고, 실제로 다른 물리 노드인지는 보지 않는다.
- OUT 과 함께 OUT.merge.json: 입력마다 run_id·노드·폴더·상태·행 수·시간 품질(window_ok=0 행, 건너뛴 틱), 출력
  열마다 (입력 run_id, 원본 열, 원본 열 사전 항목). **격자점이 같아도 노드 사이 시계 동기는 보장하지 않는다.**
- run.json 이 없는 폴더(시작 중이거나 실행 폴더가 아님)는 거부한다. 아직 수집 중인 폴더는 경고하고 읽는다
  (덜 쓴 마지막 줄은 버린다).
"""
import csv
import json
import os
import sys

from .clock import iso_utc
from .page import tail_rows
from .run import dumps, prepare_out_file, write_atomic

SCHEMA = "gpubase-fabric.merge/v1alpha1"
NOTE = "격자점(tick_ms)이 같아도 노드 사이 시계 동기는 보장하지 않는다. 노드 이름은 이름표다."


class MergeError(ValueError):
    pass


def load(d):
    rp = os.path.join(d, "run.json")
    if not os.path.exists(rp):
        raise MergeError(f"{d}: run.json 이 없다(시작 중이거나 실행 폴더가 아니다)")
    with open(rp, encoding="utf-8") as f:
        run = json.load(f)
    warn = None
    if run.get("status") == "running" or os.path.exists(os.path.join(d, ".lock")):
        warn = f"{d}: 아직 수집 중이다. 지금까지 쓴 줄만 붙인다"
    sp = os.path.join(d, "series.csv")
    rows = tail_rows(sp) if os.path.exists(sp) else []
    return run, rows, warn


def merge(dirs, out):
    """→ (merge.json 문서, 경고 목록). out 에 CSV 를, out + '.merge.json' 에 계보를 쓴다."""
    if len(dirs) < 2:
        raise MergeError("실행 폴더를 둘 이상 준다")
    outs = {os.path.realpath(out), os.path.realpath(out + ".merge.json")}
    loaded, warns = [], []
    for d in dirs:
        for name in os.listdir(d) if os.path.isdir(d) else []:
            if os.path.realpath(os.path.join(d, name)) in outs:
                raise MergeError(f"{out}: 입력 실행 폴더 {d} 안의 파일({name})이다")
        run, rows, warn = load(d)
        if warn:
            warns.append(warn)
        loaded.append((d, run, rows))
    ivs = sorted({r.get("interval_ms") for _, r, _ in loaded})
    if len(ivs) > 1:
        raise MergeError(f"간격이 다른 실행은 붙이지 않는다: {', '.join(f'{x} ms' for x in ivs)}")
    nodes = [r.get("node") for _, r, _ in loaded]
    dup = sorted({n for n in nodes if nodes.count(n) > 1})
    if dup:
        raise MergeError(f"노드 이름이 겹친다: {', '.join(map(str, dup))} (collect --node 로 이름을 달리 준다)")

    header, mapping, index = ["tick_ms", "t_end"], {}, []
    for d, run, rows in loaded:
        cols = [c for c in run.get("columns") or [] if c["col"] not in ("tick_ms", "t_end")]
        for c in cols:
            name = f"{run['node']}/{c['col']}"
            header.append(name)
            mapping[name] = {"run_id": run.get("run_id"), "col": c["col"], "column": c}
        by_tick = {}
        for r in rows:
            try:
                by_tick[int(r["tick_ms"])] = r
            except (KeyError, TypeError, ValueError):
                continue
        index.append((run, [c["col"] for c in cols], by_tick))
    ticks = sorted(set().union(*(set(b) for _, _, b in index)))

    tmp = out + ".tmp"
    with open(tmp, "w", newline="", encoding="utf-8") as f:
        w = csv.writer(f, lineterminator="\n")
        w.writerow(header)
        for t in ticks:
            line = [t, iso_utc(t)]
            for _, cols, by_tick in index:
                r = by_tick.get(t)
                line += [r.get(c, "") if r else "" for c in cols]
            w.writerow(line)
    os.replace(tmp, out)

    doc = {"schema": SCHEMA, "csv": os.path.basename(out), "interval_ms": ivs[0], "rows": len(ticks), "note": NOTE,
           "inputs": [{"folder": os.path.abspath(d), "run_id": run.get("run_id"), "node": run.get("node"),
                       "status": run.get("status"), "rows": len(rows),
                       "first_tick_ms": int(rows[0]["tick_ms"]) if rows else None,
                       "last_tick_ms": int(rows[-1]["tick_ms"]) if rows else None,
                       "window_not_ok_rows": sum(1 for r in rows if r.get("window_ok") == "0"),
                       "skipped_ticks": sum(int(r.get("skipped_ticks") or 0) for r in rows)}
                      for d, run, rows in loaded],
           "columns": mapping}
    write_atomic(out + ".merge.json", dumps(doc))
    return doc, warns


def cmd_merge(args, env=None):
    why = prepare_out_file(args.out)
    if why:
        print(why, file=sys.stderr)
        return 2
    try:
        doc, warns = merge(args.runs, args.out)
    except (MergeError, OSError, json.JSONDecodeError) as e:
        print(e, file=sys.stderr)
        return 2
    for w in warns:
        print(w, file=sys.stderr)
    print(f"{args.out}: {doc['rows']}줄, 열 {len(doc['columns']) + 2}개 ({', '.join(i['node'] for i in doc['inputs'])}). "
          f"계보: {args.out}.merge.json")
    return 0
