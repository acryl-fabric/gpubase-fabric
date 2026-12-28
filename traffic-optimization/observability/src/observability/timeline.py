# Copyright 2026 ACRYL Inc. and the JONATHAN GPUBASE Fabric contributors
# SPDX-License-Identifier: MPL-2.0
#
# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""타임라인 페이지: 위는 토폴로지와 링크 용량, 아래는 장치·경로별 시간축 활용률(스크립트 없음).

줄 순서는 토폴로지 맨 아래 행의 장치 순서, 그다음 노드 신호. 링크 바이트 그래프의 높이는 그 링크의 용량이라
높이가 곧 활용률이다(범위가 PCIe 와 다른 값은 "추정"). 픽셀 칸마다 평균 선과 최소~최대 띠로 줄여 긴 구간도
같은 폭에 그린다. 오른쪽에 그 구간의 평균·p95·최대.

모니터링(collect --html)은 최근 창으로 주기적으로 다시 쓰고 페이지가 스스로 새로고침한다. 프로파일 보고서는
실행 전체로 한 번 쓴다.
"""
import html
import time

from . import topology_html
from .topology import device_names

PLOT_W, STRIP_H, LABEL_W, STAT_X = 860, 58, 230, 40
COLORS = {"gpu": "#2e7d32", "rnic": "#1565c0", "nic": "#4f7fae", "nvme": "#c96a12", "memory": "#b5473a", "node": "#6a4fb3",
          "task": "#455a64"}


def _e(s):
    return html.escape(str(s), quote=True)


def _num(v):
    if v in ("", None):
        return None
    try:
        return float(v)
    except (TypeError, ValueError):
        return None


NIC_HEALTH = {"pcie_stalled_rd": "읽기", "pcie_stalled_wr": "쓰기", "rx_buffer_over_85pct": "수신 버퍼 85% 넘음",
              "rx_discards": "수신 버림", "tx_discards": "송신 버림", "pcie_buffer_overflow": "PCIe 버퍼 넘침"}


# --------------------------------------------------------------------------- 무엇을 그릴까

def _series(columns, pick):
    """열 사전에서 조건에 맞는 값 열들 → [(열, 열 사전 항목)]."""
    return [(c["col"], c) for c in columns if c.get("role") == "value" and pick(c)]


def strips(topo, columns):
    """→ [(제목, 부제, 종류 색, [차트])]. 차트 = (이름, y 최대, 단위, [(이름, 열, 점선)]).
    y 최대: 숫자 = 용량, None = 차트마다 자동, "shared:<이름>" = 같은 이름의 차트끼리 같은 축(소켓끼리 비교)."""
    out = []
    links = {l["id"]: l for l in topo["links"]}
    tc = {c["metric"]: col for col, c in _series(columns, lambda c: c.get("channel") == "task")}
    if tc:                 # 감싼 작업: 맨 위
        charts = []
        if "cpu_cores" in tc:
            charts.append(("CPU 사용 (코어 수)", None, "코어", [("코어", tc["cpu_cores"], False)]))
        if "llc_miss_mem" in tc:
            charts.append(("메모리 요청 (LLC 미스, 추정)", "shared:memory", "GB/s", [("LLC 미스 × 64 B", tc["llc_miss_mem"], False)]))
        ic = [(n, tc[m], m == "cycles") for m, n in (("instructions", "명령어"), ("cycles", "사이클")) if m in tc]
        if ic:
            charts.append(("명령어·사이클", None, "G/s", ic))
        if charts:
            out.append(("작업", "감싼 명령과 그 자식·스레드", "task", charts))
    dev_names = device_names(topo)     # GPU0, nvme0 (옛 기록도 같은 규칙)
    for d in topo["devices"]:
        if d.get("physfn") or d["kind"] not in ("gpu", "nic", "nvme"):
            continue
        cap = (links.get(d["link"]) or {}).get("cap_GBps")
        kind = "rnic" if d["kind"] == "nic" and d.get("rdma") else d["kind"]
        if d["kind"] == "nic":   # 포트 바이트의 상한은 이더넷 회선과 PCIe 중 작은 쪽
            lines = [n.get("line_GBps") for n in topo.get("netdevs") or [] if n["id"] in (d.get("netdevs") or [])]
            lines = [x for x in lines if x]
            if lines and (cap is None or max(lines) < cap):
                cap = max(lines)
        charts = []
        if d["kind"] == "gpu":
            pc = _series(columns, lambda c: c["target"] == d["id"] and c["metric"] in ("pcie_to_host", "pcie_from_host"))
            if pc:
                charts.append(("PCIe (헤더 포함)", cap, "GB/s", [("장치→호스트" if c["direction"] == "to_host" else "호스트→장치",
                                                                col, c["direction"] != "to_host") for col, c in pc]))
            nv = _series(columns, lambda c: c["target"] == d["id"] and c["metric"].startswith("nvlink_"))
            if nv:
                charts.append(("NVLink", None, "GB/s", [(c["metric"].split("_")[1], col, c["metric"].endswith("rx")) for col, c in nv]))
            act = {c["metric"]: col for col, c in _series(columns, lambda c: c["target"] == d["id"] and c["metric"] in
                                                          ("sm_active", "sm_occupancy", "tensor_active", "dram_active"))}
            names = (("sm_active", "SM 활동"), ("sm_occupancy", "SM 점유"), ("tensor_active", "텐서"), ("dram_active", "메모리"))
            if act:
                charts.append(("GPU 안쪽 활동", 1.0, "비율", [(n, act[m], m != "sm_active") for m, n in names if m in act]))
            st = {c["metric"]: (col, c) for col, c in _series(columns, lambda c: c["target"] == d["id"] and c["metric"] in
                                                              ("mem_used", "power", "sm_clock", "temperature"))}
            for m, title, unit, top in (("mem_used", "메모리 사용량 (축 = 전체)", "GiB", None),
                                        ("power", "전력 (축 = 한도)", "W", None), ("sm_clock", "SM 클럭 (축 = 최대)", "MHz", None),
                                        ("temperature", "온도", "°C", 100)):
                if m in st:          # 축의 위 끝: 시작 때 DCGM 에서 읽은 한도(dims.limit), 없으면 자동
                    col, c = st[m]
                    lim = (c.get("dims") or {}).get("limit")
                    charts.append((title if lim else title.split(" (")[0], lim or top, unit, [(title.split(" (")[0], col, False)]))
            pc = _series(columns, lambda c: c["target"] == d["id"] and c["metric"] == "processes")
            if pc:               # 같은 GPU 를 나눠 쓰는 작업 수(시간 분할 간섭은 활동 지표에 거의 안 보인다)
                charts.append(("연산 프로세스 수", None, "개", [("프로세스", pc[0][0], False)]))
        elif d["kind"] == "nvme":
            io = _series(columns, lambda c: c["target"] == d["id"] and c["metric"] in ("read", "write"))
            if io:
                charts.append(("읽기·쓰기 (데이터만, 추정)", cap, "GB/s",
                               [("읽기" if c["metric"] == "read" else "쓰기", col, c["metric"] == "write") for col, c in io]))
            rq = {c["metric"]: col for col, c in _series(columns, lambda c: c["target"] == d["id"] and c["metric"] in
                                                         ("read_iops", "write_iops", "read_qdepth", "write_qdepth"))}
            tp = _series(columns, lambda c: c["target"] == d["id"] and c["metric"] == "temperature")
            if tp:               # 축의 위 끝: 경고 온도(dims.limit), 없으면 100 °C
                col, c = tp[0]
                charts.append(("온도 (축 = 경고 온도)" if (c.get("dims") or {}).get("limit") else "온도",
                               (c.get("dims") or {}).get("limit") or 100, "°C", [("온도", col, False)]))
            ops = [(op, n) for op, n in (("read", "읽기"), ("write", "쓰기")) if f"{op}_qdepth" in rq and f"{op}_iops" in rq]
            if ops:          # 평균 지연 = 평균 처리 중 요청 / 초당 요청(리틀의 법칙), 요청 없는 창은 빈 값
                charts.append(("평균 지연 (요청당)", None, "ms",
                               [(n, ("div", rq[f"{op}_qdepth"], rq[f"{op}_iops"], 1000.0), op == "write") for op, n in ops]))
                charts.append(("큐 깊이 (평균 처리 중 요청)", None, "개", [(n, rq[f"{op}_qdepth"], op == "write") for op, n in ops]))
        else:
            ports = set(d.get("rdma_ports") or [])
            nets = set(d.get("netdevs") or [])
            rd = _series(columns, lambda c: c["target"] in ports and c["metric"] in ("rx", "tx"))
            if rd:
                charts.append(("RDMA 바이트 (추정)", cap, "GB/s", [(c["metric"], col, c["metric"] == "tx") for col, c in rd]))
            nb = _series(columns, lambda c: c["target"] in nets and c["metric"] in ("rx", "tx", "rx_phy", "tx_phy"))
            if nb:
                charts.append(("netdev·포트 바이트 (추정)", cap, "GB/s", [(c["metric"], col, c["metric"].startswith("tx")) for col, c in nb]))
            ev = _pause_series(columns, nets) + [(c["metric"], [col], False) for col, c in
                                                 _series(columns, lambda c: c["target"] in ports and c["metric"] in ("cnp_sent", "cnp_handled"))]
            if ev:
                charts.append(("pause·CNP (초당)", None, "/s", ev))
            pt = _series(columns, lambda c: c["target"] in nets and c.get("channel") == "pause"
                         and c["metric"].endswith("_pause_time"))
            if pt:               # 흐름 제어로 멈춘 시간: rx = 상대가 우리를 멈춤, tx = 우리가 상대를 멈춤
                charts.append(("흐름 제어로 멈춘 시간 (%)", None, "%",
                               [(c["metric"].replace("_pause_time", "").replace("_", " "), col, c["metric"].startswith("tx"))
                                for col, c in pt]))
            hl = _series(columns, lambda c: c["target"] in nets and c.get("channel") == "pause" and c["metric"] in NIC_HEALTH)
            many = len({c["target"] for _, c in hl}) > 1
            lab = lambda c, n: f"{c['target'].split(':', 1)[1]} {n}" if many else n
            st = [(lab(c, NIC_HEALTH[c["metric"]]), col, c["metric"].endswith("wr")) for col, c in hl if c["unit"] == "pct"]
            if st:               # NIC 가 PCIe 로 내보낸 요청이 크레딧 부족으로 멈춘 시간(최근 1초 %)
                charts.append(("NIC PCIe 정체 (%)", 100, "%", st))
            bf = [(lab(c, NIC_HEALTH[c["metric"]]), col, c["metric"] != "rx_buffer_over_85pct") for col, c in hl
                  if c["metric"] in ("rx_buffer_over_85pct", "rx_discards", "tx_discards", "pcie_buffer_overflow")]
            if bf:
                charts.append(("NIC 버퍼 압박·버림 (초당)", None, "/s", bf))
        if charts:
            refs = " ".join([r.split(":", 1)[1] for r in (d.get("netdevs") or []) + (d.get("rdma_ports") or [])]
                            + (d.get("block_devices") or []))
            name = (d.get("gpu") or {}).get("name") or d.get("model") or ""
            sub = (refs + "  " + name).strip()
            kname = dev_names.get(d["id"]) or {'rnic': 'RNIC', 'gpu': 'GPU', 'nvme': 'NVMe', 'nic': 'NIC'}[kind]
            out.append((f"{kname} {d['id'][5:]}",
                        sub if len(sub) <= 26 else sub[:25] + "…", kind, charts))
    numa_of = {s["id"]: s.get("numa") or [] for s in topo.get("sockets") or []}
    sockets = sorted({c["target"] for c in columns if c.get("role") == "value" and (c.get("channel") in ("memory", "mbm")
                      or (c.get("channel") == "kernel" and c.get("group") == "cpu"))}, key=lambda t: (len(t), t))
    for s in sockets:
        charts = []
        cpu = {c["metric"]: (col, c) for col, c in _series(columns, lambda c: c["target"] == s and c.get("group") == "cpu")}
        if "cpu_busy" in cpu:   # 노드의 모든 프로세스·커널, 축 = 그 소켓의 CPU 수
            lim = (cpu["cpu_busy"][1].get("dims") or {}).get("limit")
            cs = [("사용", cpu["cpu_busy"][0], False)] + [(n, cpu[m][0], True) for m, n in (("cpu_system", "커널"),
                                                                                         ("cpu_softirq", "softirq"), ("cpu_iowait", "I/O 대기")) if m in cpu]
            charts.append(("CPU 사용 (축 = CPU 수)" if lim else "CPU 사용", lim, "코어", cs))
        dram = _series(columns, lambda c: c["target"] == s and c["metric"] in ("dram_read", "dram_write"))
        if dram:          # 메모리 컨트롤러: DRAM 전부(장치 DMA 포함)
            charts.append(("DRAM 읽기·쓰기", "shared:memory", "GB/s",
                           [("읽기" if c["metric"] == "dram_read" else "쓰기", col, c["metric"] == "dram_write")
                            for col, c in dram]))
        mbm = _series(columns, lambda c: c["target"] == s and c["metric"] in ("mbm_total", "mbm_local"))
        if mbm:           # resctrl MBM: 이 소켓 코어가 보낸 것, local 아래 틈 = 원격
            charts.append(("코어 트래픽 (MBM)", "shared:memory", "GB/s",
                           [("전체" if c["metric"] == "mbm_total" else "로컬", col, c["metric"] == "mbm_local")
                            for col, c in mbm]))
        if charts:
            nodes = ", ".join(n.replace(":", " ").upper() for n in numa_of.get(s, []))
            title = f"소켓 {s.split(':')[1]}" if s.startswith("socket:") else s.replace(":", " ").upper()
            out.append((title, (nodes + " · " if nodes else "") + "프로세스 구분 없음", "memory", charts))
    psi = _series(columns, lambda c: c["target"] == "node" and c["metric"].startswith("psi_") and c["metric"].endswith("_some"))
    if psi:
        out.append(("노드 압박 (PSI)", "멈춘 시간 비율", "node", [("some", None, "%", [(c["metric"][4:-5], col, False) for col, c in psi])]))
    remote = _series(columns, lambda c: c["target"].startswith("numa:") and c["metric"] == "other_node")
    if remote:
        out.append(("NUMA 원격 할당", "다른 노드에 놓인 페이지(초당)", "node",
                    [("other_node", None, "/s", [(c["target"].replace(":", " "), col, False) for col, c in remote])]))
    return out


def _pause_series(columns, nets):
    """pause 는 화면에서 방향별 합 하나로 줄인다(CSV 에는 원본이 그대로 있다).
    PHY 의 모든 제어 프레임(priority=all)이 있으면 그것을, 없으면 xoff·pause 프레임(전역+우선순위)을 더한다.
    xon 은 '다시 보내라'는 프레임이라 더하지 않는다."""
    out = []
    for direction in ("rx", "tx"):
        cs = _series(columns, lambda c: c["target"] in nets and c["channel"] == "pause"
                     and c["dims"].get("measure") == "frames" and c["dims"].get("direction") == direction)
        allp = [col for col, c in cs if c["dims"].get("priority") == "all"]
        cols = allp or [col for col, c in cs if c["dims"].get("xon_xoff", "xoff") == "xoff"]
        if cols:
            out.append((f"{direction} pause", cols, False))
    return out


# --------------------------------------------------------------------------- 그리기

def _stats(vals):
    v = sorted(x for x in vals if x is not None)
    if not v:
        return None
    p95 = v[min(len(v) - 1, int(round(0.95 * (len(v) - 1))))]
    return sum(v) / len(v), p95, v[-1]


def _chart(y0, title, ymax, unit, series, rows, t0, t1, color, per_window, group_of=None):
    """한 차트. per_window: {열: [창 길이(초)]} — 증가량을 초당으로 바꿀 때 쓴다.
    group_of: {열: 묶음} — 그 묶음을 읽지 않은 줄(status=skip)은 점도 빈 값도 아니라 건너뛴다(선을 끊지 않는다)."""
    h = STRIP_H - 14
    g = [f"<text class=s x='{LABEL_W - 8}' y='{y0 + 14}' text-anchor='end'>{_e(title)}</text>",
         f"<rect class='plot' x='{LABEL_W}' y='{y0 + 4}' width='{PLOT_W}' height='{h}'></rect>",
         f"<line class='grid' x1='{LABEL_W}' x2='{LABEL_W + PLOT_W}' y1='{y0 + 4 + h / 2:.1f}' y2='{y0 + 4 + h / 2:.1f}'></line>"]
    data = []
    for name, col, dashed in series:
        pts = []
        first = col[1] if isinstance(col, tuple) else col[0] if isinstance(col, list) else col
        skip_key = f"status.{(group_of or {}).get(first)}"
        for r in rows:
            if r.get(skip_key) == "skip":
                continue
            if isinstance(col, tuple):          # ("div", 분자, 분모, 배율): 분모가 0 이거나 없으면 빈 값
                a, b = _num(r.get(col[1])), _num(r.get(col[2]))
                pts.append((r["_t"], a / b * col[3] if a is not None and b else None))
                continue
            cols = col if isinstance(col, list) else [col]
            vs = [_num(r.get(c)) for c in cols]
            v = sum(vs) if vs and all(x is not None for x in vs) else None
            if v is not None and per_window and cols[0] in per_window:
                w = per_window[cols[0]](r)
                v = v / w if w else None
            pts.append((r["_t"], v))
        data.append((name, col, dashed, pts))
    shared = isinstance(ymax, tuple)          # ("shared", 값): 같은 종류 차트끼리 같은 축
    top = ymax[1] if shared else ymax
    if top is None:
        top = max([v for _, _, _, p in data for _, v in p if v is not None] + [0]) * 1.15 or 1.0
    note = " (공통 축)" if shared else (" (용량)" if ymax and unit == "GB/s" else "")
    g.append(f"<text class=ax x='{LABEL_W + PLOT_W + 4}' y='{y0 + 12}'>{top:.3g} {_e(unit)}{note}</text>"
             f"<text class=ax x='{LABEL_W + PLOT_W + 4}' y='{y0 + h + 4}'>0</text>")
    span = max(t1 - t0, 1e-9)
    stats_lines = []
    y = lambda v: y0 + 4 + h - min(max(v, 0), top) / top * h
    for name, col, dashed, pts in data:
        # 빈 창이 둘 이상 이어지면 선을 끊는다(그 건너편과 잇지 않는다). 하나뿐인 빈 창은 잇는다: 0.1초 수집에서
        # DCGM 샘플이 창 경계에서 흔들려 창의 몇 %가 하나씩 비는데, 그때마다 끊으면 선이 잘게 부서진다.
        runs, cur, empty = [], {}, 0
        for t, v in sorted(pts, key=lambda p: p[0]):
            if v is None:
                empty += 1
                if empty == 2 and cur:
                    runs.append(cur)
                    cur = {}
                continue
            empty = 0
            cur.setdefault(int((t - t0) / span * (PLOT_W - 1)), []).append(v)
        if cur:
            runs.append(cur)
        for cols in runs:
            xs = sorted(cols)
            mean = lambda x: sum(cols[x]) / len(cols[x])
            if len(xs) == 1:          # 홀로 있는 값은 점으로
                g.append(f"<circle cx='{LABEL_W + xs[0]}' cy='{y(mean(xs[0])):.1f}' r='1.8' fill='{color}'></circle>")
                continue
            band = [f"{LABEL_W + x},{y(max(cols[x])):.1f}" for x in xs] + [f"{LABEL_W + x},{y(min(cols[x])):.1f}" for x in reversed(xs)]
            line = [f"{LABEL_W + x},{y(mean(x)):.1f}" for x in xs]
            g.append(f"<polygon points='{' '.join(band)}' fill='{color}' opacity='0.15'></polygon>")
            g.append(f"<polyline points='{' '.join(line)}' fill='none' stroke='{color}' stroke-width='1.6'"
                     f"{' stroke-dasharray=' + chr(39) + '4 3' + chr(39) if dashed else ''}></polyline>")
        st = _stats([v for _, v in pts])
        stats_lines.append(f"{name}: " + (f"평균 {st[0]:.3g} · p95 {st[1]:.3g} · 최대 {st[2]:.3g}" if st else "값 없음"))
    for i, s in enumerate(stats_lines[:4]):
        g.append(f"<text class=st x='{LABEL_W + PLOT_W + STAT_X + 60}' y='{y0 + 14 + 13 * i}'>{_e(s)}</text>")
    return "".join(g)


def timeline_svg(topo, columns, rows, t0_ms=None, t1_ms=None, marks=None):
    """rows: series.csv 의 줄(dict). 시간축은 tick_ms. marks: [(이름, utc_ms)] — 모든 줄을 가로지르는 세로선."""
    rows = [dict(r, _t=int(r["tick_ms"]) / 1000) for r in rows if r.get("tick_ms") not in (None, "")]
    if not rows:
        return "<p class=note>아직 수집된 줄이 없다.</p>"
    t0 = (t0_ms / 1000) if t0_ms else rows[0]["_t"]
    t1 = (t1_ms / 1000) if t1_ms else rows[-1]["_t"]
    by_col = {c["col"]: c for c in columns}

    def window_s(col):
        g = by_col[col]["group"]

        def f(r):
            a, b = _num(r.get(f"win.{g}.start_ms")), _num(r.get(f"win.{g}.end_ms"))
            return (b - a) / 1000 if a is not None and b is not None and b > a else None
        return f
    per_window = {c["col"]: window_s(c["col"]) for c in columns if c.get("role") == "value" and c.get("kind") == "increment"}
    group_of = {c["col"]: c.get("group") for c in columns}
    layout = strips(topo, columns)
    shared = {}
    for _, _, _, charts in layout:
        for _, ymax, _, series in charts:
            if isinstance(ymax, str):
                vals = [_num(r.get(col)) for _, col, _ in series for r in rows if not isinstance(col, list)]
                shared[ymax] = max([shared.get(ymax, 0)] + [v for v in vals if v is not None])
    parts, y = [], 0
    for title, sub, kind, charts in layout:
        parts.append(f"<text class=t x='8' y='{y + 16}'>{_e(title)}</text><text class=s x='8' y='{y + 31}'>{_e(sub)}</text>")
        for ch in charts:
            name, ymax, unit, series = ch
            if isinstance(ymax, str):
                ymax = ("shared", shared.get(ymax, 0) * 1.15 or 1.0)
            parts.append(_chart(y, name, ymax, unit, series, rows, t0, t1, COLORS[kind], per_window, group_of))
            y += STRIP_H
        y += 10
    span_c = max(t1 - t0, 1e-9)
    for name, ms in marks or []:
        t = ms / 1000
        if t0 <= t <= t1:
            x = LABEL_W + (t - t0) / span_c * (PLOT_W - 1)
            parts.append(f"<line class='mark' x1='{x:.1f}' x2='{x:.1f}' y1='0' y2='{y - 6}'></line>"
                         f"<text class=mk x='{x + 3:.1f}' y='{y - 8}'>{_e(name)}</text>")
    # 시간축(이 서버의 현지 시각)
    span = max(t1 - t0, 1)
    step = next(s for s in (1, 2, 5, 10, 15, 30, 60, 120, 300, 600, 900, 1800, 3600, 7200, 10 ** 9) if span / s <= 10)
    first = (int(t0) // step + 1) * step
    for s in range(first, int(t1) + 1, step):
        x = LABEL_W + (s - t0) / span * (PLOT_W - 1)
        parts.append(f"<line class='grid' x1='{x:.1f}' x2='{x:.1f}' y1='{y}' y2='{y + 6}'></line>"
                     f"<text class=ax x='{x:.1f}' y='{y + 18}' text-anchor='middle'>{time.strftime('%H:%M:%S', time.localtime(s))}</text>")
    y += 26
    w = LABEL_W + PLOT_W + STAT_X + 420
    return (f"<svg xmlns='http://www.w3.org/2000/svg' width='{w}' height='{y}' viewBox='0 0 {w} {y}' role='img' "
            f"aria-label='장치별 타임라인'>{''.join(parts)}</svg>")


CSS = """
.plot{fill:#fafbfc;stroke:#d5dae0}.grid{stroke:#e3e7ec;stroke-dasharray:3 3}
svg .st{font-size:11px;fill:#33404d}svg .ax{font-size:10.5px;fill:#5b6876}
.meta{font-size:13px;color:#4b5560;margin:0 0 8px}.meta b{color:#1d232b}
.mark{stroke:#1d232b;stroke-width:1;stroke-dasharray:6 3;opacity:.7}svg .mk{font-size:11px;fill:#1d232b}
table.sum{border-collapse:collapse;font-size:12.5px;margin:4px 0 14px}table.sum td,table.sum th{padding:3px 10px;
border-bottom:1px solid #e3e7ec;text-align:right}table.sum td:first-child,table.sum td:nth-child(2),table.sum th{text-align:left}
table.sum th{color:#4b5560;font-weight:600}code{font-size:12px;background:#f1f3f5;padding:1px 4px;border-radius:3px}
"""


def page(topo, run, rows, title, subtitle, refresh_s=None, t0_ms=None, t1_ms=None, marks=None, extra_html="",
         body_html=None):
    """토폴로지(위) + 타임라인(아래). refresh_s 를 주면 그 주기로 스스로 새로고침한다(모니터링).
    body_html 을 주면 타임라인 하나 대신 그것을 넣는다(구간마다 타임라인)."""
    # HTML 새로고침은 정수 초다. 0 이면 브라우저가 쉬지 않고 다시 읽으므로 1초 아래는 1초로 올린다.
    meta = (f"<meta http-equiv='refresh' content='{max(1, round(refresh_s))}'>" if refresh_s else "")
    info = (f"<p class=meta>노드 <b>{_e(run.get('node'))}</b> · 모드 <b>{_e(run.get('mode'))}</b> · 간격 "
            f"<b>{run.get('interval_ms')} ms</b> · 상태 <b>{_e(run.get('status'))}</b> · 줄 {len(rows)}</p>")
    return (f"<!doctype html><html lang=ko><meta charset=utf-8>{meta}<meta name=viewport content='width=device-width,initial-scale=1'>"
            f"<title>{_e(title)}</title><style>{topology_html.CSS}{CSS}</style><body><h1>{_e(title)}</h1>"
            f"<p class=sub>{_e(subtitle)}</p>{info}"
            f"<div class=wrap>{topology_html.svg(topo)}</div>{extra_html}"
            f"<h2>타임라인</h2><p class=sub>링크 바이트 그래프의 높이 = 링크 용량(높이가 곧 활용률), 가운데 점선 = 50%. "
            f"실선 장치→호스트·수신·읽기, 점선 반대 방향. 옅은 띠 = 같은 픽셀 칸의 최소~최대. "
            f"'추정'은 PCIe 가 아니라 장치가 본 데이터를 센 값. 시각은 이 서버의 현지 시각.</p>"
            + (body_html if body_html is not None else
               f"<div class=wrap>{timeline_svg(topo, run.get('columns', []), rows, t0_ms, t1_ms, marks)}</div>")
            + "</body></html>")
