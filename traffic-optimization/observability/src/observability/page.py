# Copyright 2026 ACRYL Inc. and the JONATHAN GPUBASE Fabric contributors
# SPDX-License-Identifier: MPL-2.0
#
# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""실행 폴더에서 페이지를 그린다: 위 토폴로지·용량, 아래 타임라인.

collect --html 은 수집 중에 이 모듈을 별도 프로세스로 띄워(`python -m observability page`) 페이지를 다시
쓴다. 같은 프로세스의 스레드로 그리면 그리는 동안 GIL 을 쥐어 수집 스레드의 파일 읽기가 매번 기다리고,
0.1초 간격에서 틱을 놓친다(*1 실측: 5분 실행에서 1.4%). 그래서 수집기와 메모리를 나누지 않고 디스크의
run.json·topology.json·series.csv 만 읽는다. 끝난 실행의 페이지(실행 전체 또는 마지막 구간)도 같은 명령으로
그린다.

series.csv 는 수집 중에도 읽는다. 줄은 한 번에 쓰고 flush 하지만, 읽는 순간 마지막 줄이 덜 써졌을 수 있어
줄바꿈으로 끝나지 않은 마지막 줄은 버린다. 수집기는 칸 안에 줄바꿈을 쓰지 않으므로 줄 = 행이다. 열 수가
맞지 않거나 tick_ms 가 정수가 아닌 행도 버린다. 구간을 주면 파일 끝에서부터 필요한 만큼만 읽는다.
"""
import csv
import io
import json
import os
import subprocess
import sys
import tempfile
import time

from . import timeline
from .topology import device_names, device_title
from .run import prepare_out_file, write_atomic

CHUNK = 1 << 20
RESERVED = (".lock", "run.json", "topology.json", "series.csv", "events.jsonl")    # 실행 폴더의 파일


def collides(out, html):
    """HTML 경로가 실행 폴더의 파일과 같으면 그 이름. 같은 파일을 덮어쓰지 않게 시작 전에 거른다."""
    target = os.path.realpath(html)
    for name in RESERVED:
        if target == os.path.realpath(os.path.join(out, name)):
            return name
    return None


def tail_rows(path, window_ms=None, chunk=CHUNK):
    """series.csv → [줄 dict]. window_ms 를 주면 마지막 완전한 줄의 tick_ms 에서 그만큼 전까지만."""
    with open(path, "rb") as f:
        header_line = f.readline()
        body0 = f.tell()
        size = f.seek(0, os.SEEK_END)
        if not header_line.endswith(b"\n"):
            return []
        header = next(csv.reader([header_line.decode("utf-8")]))
        pos, buf = size, b""
        while True:
            start = body0 if window_ms is None else max(body0, pos - chunk)
            f.seek(start)
            buf = f.read(pos - start) + buf
            pos = start
            lines = buf.split(b"\n")
            complete = lines[:-1]                    # 마지막 조각은 줄바꿈 전(덜 쓴 줄이거나 빈 문자열)
            if pos > body0 and complete:
                complete = complete[1:]              # 첫 조각은 줄 중간에서 시작했을 수 있다
            if window_ms is None or pos <= body0:
                break
            if complete:
                last, first = _tick(complete[-1]), _tick(complete[0])
                if last is not None and first is not None and first < last - window_ms:
                    break
    # 열 수가 헤더와 다르거나 tick_ms 가 정수가 아닌 줄(깨진 줄)은 버린다. 페이지 하나 때문에 그리기 전체가
    # 실패하지 않게 하려는 것이다. 버린 줄은 그래프에서 빈 구간으로 보인다.
    text = b"\n".join(complete).decode("utf-8", "replace")
    rows = [dict(zip(header, r)) for r in csv.reader(io.StringIO(text))
            if len(r) == len(header) and r[0].isdigit()]
    if window_ms is not None and rows:
        since = int(rows[-1]["tick_ms"]) - window_ms
        rows = [r for r in rows if int(r["tick_ms"]) >= since]
    return rows


def _tick(line):
    head = line.split(b",", 1)[0]
    return int(head) if head.isdigit() else None


def _span(s):
    return f"{s // 60:g}분" if s % 60 == 0 else f"{s:g}초"


UNIT = {"GBps": "GB/s", "G_per_s": "G/s", "per_s": "/s", "cores": "코어", "ratio": "비율", "pct": "%", "degC": "°C",
        "reqs": "개"}
NAMES = {"cpu_cores": "CPU 사용", "instructions": "명령어", "cycles": "사이클", "llc_miss_mem": "메모리 요청(LLC 미스, 추정)",
         "sm_active": "SM 활동", "sm_occupancy": "SM 점유", "tensor_active": "텐서", "dram_active": "GPU 메모리 활동",
         "gr_engine_active": "엔진 활동", "temperature": "온도", "power": "전력", "sm_clock": "SM 클럭",
         "mem_clock": "메모리 클럭", "mem_used": "GPU 메모리 사용량", "processes": "연산 프로세스 수",
         "rx_global_pause_time": "pause 받아 멈춘 시간", "tx_global_pause_time": "pause 보내 멈추게 한 시간","pcie_to_host": "PCIe 장치→호스트(헤더 포함)", "pcie_from_host": "PCIe 호스트→장치(헤더 포함)",
         "read": "읽기", "write": "쓰기", "rx": "수신", "tx": "송신", "rx_phy": "포트 수신", "tx_phy": "포트 송신",
         "dram_read": "DRAM 읽기", "dram_write": "DRAM 쓰기", "mbm_total": "코어 트래픽 전체(MBM)", "mbm_local": "코어 트래픽 로컬(MBM)",
         "psi_cpu_some": "PSI cpu", "psi_io_some": "PSI io", "psi_memory_some": "PSI memory",
         "context_switches": "문맥 전환", "cpu_migrations": "CPU 이동",
         "read_iops": "읽기 요청", "write_iops": "쓰기 요청", "read_qdepth": "읽기 큐 깊이", "write_qdepth": "쓰기 큐 깊이",
         "read_await_ms": "읽기 평균 지연", "write_await_ms": "쓰기 평균 지연",
         "cpu_busy": "CPU 사용(노드 전체)", "cpu_user": "CPU 사용자", "cpu_system": "CPU 커널", "cpu_irq": "CPU 인터럽트",
         "cpu_softirq": "CPU softirq", "cpu_iowait": "CPU I/O 대기",
         "pcie_stalled_rd": "NIC PCIe 읽기 정체", "pcie_stalled_wr": "NIC PCIe 쓰기 정체"}
ORDER = ["task", "gpu", "link", "rnic", "memory", "mbm", "kernel"]          # 표의 줄 순서
SHOWN = set(ORDER) - {"kernel"}


def _fmt(v):
    return "—" if v is None else f"{v:.3g}"


def summary_html(summary, run, names=None):
    """summary.json 의 작업 구간(없으면 실행 전체) → 요약 표. names: 장치 이름(device_names)."""
    iv = next((i for i in summary.get("intervals", []) if i["name"] == "task"), (summary.get("intervals") or [None])[0])
    if iv is None:
        return ""
    head = f"<h2>요약 — {'작업 구간' if iv['name'] == 'task' else '실행 전체'} ({iv['duration_s']}초)</h2>"
    return head + task_meta(summary, iv) + interval_table(iv, run, names) + NOTE


NOTE = ("<p class=sub>평균은 각 값의 실제 창과 구간의 겹침으로 가중했다. 사용률은 분자 열 / 링크 용량(평균 / p95). "
        "GPU 는 GPU 가 센 PCIe 몫(헤더 포함), NVMe·NIC 는 장치 쪽 바이트로 본 추정이다. 링크 전체 사용률은 직접 관측하지 못한다.</p>")


def task_meta(summary, iv, command=True):
    """작업 한 줄: 명령·상태·종료 코드(command)와 그 구간의 CPU 초·IPC·메모리 요청."""
    t = summary.get("task") or {}
    derived = (iv.get("task") or {}) if iv else {}
    if not t:
        return ""
    parts = []
    if command:
        parts.append(f"명령 <code>{timeline._e(' '.join(t.get('argv') or []))}</code> · 상태 <b>{timeline._e(t.get('status'))}</b>"
                     + (f" · 종료 코드 <b>{t['exit_code']}</b>" if t.get("exit_code") is not None else "")
                     + (f" · 신호 <b>{t['signal']}</b>" if t.get("signal") else ""))
    if derived.get("ipc") is not None:
        parts.append(f"CPU {_fmt(derived['cpu_seconds'])}초 · IPC {_fmt(derived['ipc'])} · 메모리 요청 "
                     f"{_fmt(derived['llc_miss_mem_GB'])} GB")
    return f"<p class=meta>{' · '.join(parts)}</p>" if parts else ""


def interval_table(iv, run, names=None):
    """구간 하나의 열별 평균·p95·최대·사용률 표. 대상 칸의 장치는 이름으로(GPU0 31:00.0)."""
    names = names or {}
    cols = {c["col"]: c for c in run.get("columns", [])}
    util = {u["column"]: u for u in iv.get("utilization", [])}
    rows = []
    first = ["cpu_cores", "instructions", "cycles", "llc_miss_mem", "context_switches", "cpu_migrations"]

    def order(col):
        c = cols.get(col) or {}
        ch, m = c.get("channel"), c.get("metric")
        return (ORDER.index(ch) if ch in ORDER else len(ORDER), first.index(m) if m in first else len(first), col)
    for col, st in sorted(iv["columns"].items(), key=lambda kv: order(kv[0])):
        c = cols.get(col) or {}
        metric = c.get("metric", "")
        keep = (c.get("channel") in SHOWN or (c.get("channel") == "kernel" and (metric in ("psi_cpu_some", "psi_io_some",
                                                                                        "psi_memory_some") or c.get("group") == "cpu"))
                or (c.get("channel") == "pause" and metric in ("pcie_stalled_rd", "pcie_stalled_wr")))
        if not keep or st.get("mean") is None or metric.endswith("_n") or not (st.get("max") or 0) > 0:
            continue
        if c.get("unit") == "GBps" and st["mean"] < 0.001 and (st.get("max") or 0) < 0.01:
            continue              # 거의 0(초당 1 MB 미만)인 바이트 줄은 표를 어지럽힌다(타임라인에는 남는다)
        if c.get("group") == "cpu" and (st.get("max") or 0) < 0.05:
            continue              # 소켓 CPU 의 0.05 코어 미만 줄도 같다
        u = util.get(col)
        ucell = (f"{u['mean_pct']:.1f}% / {u['p95_pct']:.1f}%" + (" (회선)" if u.get("basis") == "ethernet" else "")
                 if u and u.get("mean_pct") is not None
                 else ("—" if not u else _e_reason(u.get("reason"))))
        tgt = '작업' if c.get('target') == 'task' else device_title(names, c.get('target'))
        rows.append(f"<tr><td>{timeline._e(tgt)}</td><td>{timeline._e(NAMES.get(metric, metric))}</td>"
                    f"<td>{_fmt(st['mean'])}</td><td>{_fmt(st['p95'])}</td><td>{_fmt(st['max'])}</td>"
                    f"<td>{timeline._e(UNIT.get(c.get('unit'), c.get('unit')))}</td><td>{ucell}</td></tr>")
    for target, d in sorted((iv.get("nvme") or {}).items()):     # 요약이 계산한 NVMe 평균 지연(요청 가중)
        for k in ("read_await_ms", "write_await_ms"):
            if d.get(k) is not None:
                rows.append(f"<tr><td>{timeline._e(device_title(names, target))}</td><td>{timeline._e(NAMES[k])}</td><td>{_fmt(d[k])}</td>"
                            f"<td>—</td><td>—</td><td>ms</td><td>—</td></tr>")
    return ("<table class=sum><tr><th>대상</th><th>지표</th><th>평균</th><th>p95</th><th>최대</th><th>단위</th>"
            "<th>사용률 평균 / p95</th></tr>" + "".join(rows) + "</table>")


SEGMENTS_MAX = 20         # 구간마다 타임라인 하나. 그보다 많으면 앞의 것만 그리고 나머지는 목록에만


def _clock(ms):
    return time.strftime("%H:%M:%S", time.localtime(ms / 1000))


def segment_report(topo, run, rows, segs, points, summary):
    """표시한 구간마다: 제목, 요약 표, 그 구간(앞뒤 여유 포함)만의 타임라인. → (위 목록 HTML, 구간 HTML)."""
    from .summary import RESERVED
    pre, post = round((run.get("pre_s") or 0) * 1000), round((run.get("post_s") or 0) * 1000)
    step = run.get("interval_ms") or 0
    ivs = {i["name"]: i for i in (summary or {}).get("intervals", [])}
    head = (f"<h2>표시한 구간 ({len(segs)}개)</h2>" + task_meta(summary or {"task": run.get("task")}, None)
            + "<table class=sum><tr><th>구간</th><th>시작(현지)</th><th>길이(초)</th><th>비고</th></tr>"
            + "".join(f"<tr><td>{timeline._e(sg['name'])}</td><td>{_clock(sg['start_ms'])}</td>"
                      f"<td>{(sg['end_ms'] - sg['start_ms']) / 1000:.3g}</td><td>"
                      f"{'끝 표시 없음(작업 끝에서 닫음)' if sg['open'] else ''}"
                      f"{' · 타임라인 생략' if k >= SEGMENTS_MAX else ''}</td></tr>" for k, sg in enumerate(segs))
            + "</table>")
    body = []
    for sg in segs[:SEGMENTS_MAX]:
        a, b = sg["start_ms"] - pre, sg["end_ms"] + post
        part = [r for r in rows if a < int(r["tick_ms"]) <= b + step]
        lines = [(f"{sg['name']} 시작", sg["start_ms"])] + ([] if sg["open"] else [(f"{sg['name']} 끝", sg["end_ms"])])
        lines += [(n, t) for n, t in points if a <= t <= b]
        name = sg["name"] + " (구간)" if sg["name"] in RESERVED else sg["name"]
        iv = ivs.get(name)
        body.append(f"<h3>구간 {timeline._e(sg['name'])} — {(sg['end_ms'] - sg['start_ms']) / 1000:.3g}초 "
                    f"({_clock(sg['start_ms'])}~{_clock(sg['end_ms'])})</h3>"
                    + (task_meta(summary, iv, command=False) + interval_table(iv, run, device_names(topo)) if iv else "")
                    + f"<div class=wrap>{timeline.timeline_svg(topo, run.get('columns', []), part, a, b, lines)}</div>")
    return head + NOTE, "".join(body)


def _e_reason(text):
    return f"<span title='{timeline._e(text)}'>—</span>" if text else "—"


def render_run(out, window_s=None, refresh_s=None):
    """실행 폴더 → 페이지 HTML. refresh_s 를 주면 수집 중 페이지(스스로 새로고침).
    명령을 감싼 실행이면 제목이 '작업 프로파일', 타임라인에 작업 시작·끝 선, summary.json 이 있으면 요약 표."""
    with open(os.path.join(out, "topology.json"), encoding="utf-8") as f:
        topo = json.load(f)
    with open(os.path.join(out, "run.json"), encoding="utf-8") as f:
        run = json.load(f)
    rows = tail_rows(os.path.join(out, "series.csv"), None if window_s is None else int(window_s * 1000))
    if refresh_s:
        sub = f"수집 중 — 최근 {_span(window_s)}, {refresh_s:g}초마다 갱신" if window_s else f"수집 중 — {refresh_s:g}초마다 갱신"
    elif run.get("status") == "running":
        sub = "수집 중 — 이 시점까지"
    else:
        sub = f"수집 끝 — 마지막 {_span(window_s)}" if window_s else "실행 전체"
    t = run.get("task") or {}
    marks = [(n, t[k]) for n, k in (("작업 시작", "start_ms"), ("작업 끝", "end_ms")) if t.get(k)]
    extra, summ = "", None
    sp = os.path.join(out, "summary.json")
    if os.path.exists(sp) and not refresh_s:
        with open(sp, encoding="utf-8") as f:
            summ = json.load(f)
        extra = summary_html(summ, run, device_names(topo))
    title = f"{'작업 프로파일' if t else '노드 모니터링'} — {run.get('node')}"
    if t and not refresh_s:
        from .summary import marks_of
        segs, points = marks_of(run, out)
        if segs:                        # 표시한 구간마다 요약 표와 타임라인
            extra, body = segment_report(topo, run, rows, segs, points, summ)
            return timeline.page(topo, run, rows, title, f"{sub} — 표시한 구간만 저장", extra_html=extra, body_html=body)
    return timeline.page(topo, run, rows, title, sub, refresh_s=refresh_s, marks=marks, extra_html=extra)


def failed_page(out, error):
    """마지막 판을 그리지 못했을 때 쓰는 짧은 판(새로고침 없음). 수집 중 판이 그대로 남아 계속 새로고침하지 않게."""
    return (f"<!doctype html><html lang=ko><meta charset=utf-8><title>페이지를 그리지 못했다</title><body>"
            f"<h1>페이지를 그리지 못했다</h1><p>{timeline._e(error)}</p><p>실행 폴더: {timeline._e(out)}. "
            f"수집 결과는 그 폴더에 있다. <code>python -m observability page</code> 로 다시 그려 본다.</p></body></html>")


def spawn(out, html, window_s, refresh_s, nice=10):
    """수집 중 페이지를 별도 프로세스로 그린다. 돌려준 Popen 의 errfile 에 자식의 stderr 가 쌓인다.

    - 이 패키지와 같은 구현을 쓰게 패키지가 있는 폴더에서 띄우고(`python -m` 은 작업 폴더를 먼저 찾는다)
      PYTHONPATH 앞에도 둔다. 그래서 경로는 절대 경로로 넘기고, 실행 폴더는 `--` 뒤에 둔다('-'로 시작해도 된다).
    - stderr 는 파이프가 아니라 임시 파일로 받는다. 파이프는 아무도 읽지 않으면 차서 자식이 멈춘다.
    - 별도 세션: 터미널의 Ctrl-C 가 그리는 프로세스까지 가지 않는다(수집기가 끝낼 때 기다리거나 죽인다).
    """
    root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    env = dict(os.environ, PYTHONPATH=os.pathsep.join(p for p in (root, os.environ.get("PYTHONPATH")) if p))
    cmd = [sys.executable, "-m", "observability", "page", f"--html={os.path.abspath(html)}",
           f"--refresh={refresh_s:g}", f"--nice={nice}"]
    if window_s:
        cmd.append(f"--window={window_s:g}")
    cmd += ["--", os.path.abspath(out)]
    err = tempfile.TemporaryFile()
    try:
        p = subprocess.Popen(cmd, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=err, env=env,
                             cwd=root, start_new_session=True)
    except BaseException:
        err.close()
        raise
    p.errfile = err
    return p


def cmd_page(args):
    for name in ("run.json", "topology.json", "series.csv"):
        if not os.path.exists(os.path.join(args.run, name)):
            print(f"{args.run}: {name} 가 없다(collect 의 실행 폴더가 아니다)", file=sys.stderr)
            return 2
    if (args.window is not None and not args.window > 0) or (args.refresh is not None and not args.refresh > 0):
        print("--window 와 --refresh 는 0보다 커야 한다", file=sys.stderr)
        return 2
    why = prepare_out_file(args.html)
    if why:
        print(why, file=sys.stderr)
        return 2
    name = collides(args.run, args.html)
    if name:
        print(f"{args.html}: 실행 폴더의 {name} 와 같은 파일이다", file=sys.stderr)
        return 2
    if args.nice:
        try:
            os.nice(args.nice)
        except OSError:
            pass
    write_atomic(args.html, render_run(args.run, args.window, args.refresh))
    return 0
