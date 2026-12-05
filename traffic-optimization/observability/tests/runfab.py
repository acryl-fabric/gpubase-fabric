# Copyright 2026 ACRYL Inc. and the JONATHAN GPUBASE Fabric contributors
# SPDX-License-Identifier: MPL-2.0
#
# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""경합 분석 테스트용 합성 실행 폴더(실제 장비 값이 아니다).

run.json·topology.json·series.csv·marks.csv 를 collect 와 같은 형식으로 직접 쓴다. 값은 열마다 함수
f(i, tick_ms) → 값(None 이면 빈 칸)로 준다. 묶음마다 주기가 다를 수 있다(주기가 간격보다 길면 그 묶음은 주기마다만
읽고 나머지 줄은 status=skip).
"""
import csv
import json
import os

from observability.run import ColumnSet

T0 = 1_800_000_000_000


class F:
    """열 하나(collect 의 Field 와 같은 이름의 속성)."""

    def __init__(self, channel, group, target, metric, unit, kind, fn, scope="", direction="", topo_ref=None,
                 dims=None, role="value"):
        self.channel, self.group, self.target, self.metric, self.unit, self.kind = channel, group, target, metric, unit, kind
        self.fn, self.scope, self.direction, self.topo_ref, self.dims, self.role = fn, scope, direction, topo_ref, dims or {}, role
        self.source, self.verified, self.quality_of, self.col = "synthetic", "unverified", None, None


def topology(node="n1", gpus=(), nics=(), nvmes=(), sockets=2):
    """작은 토폴로지: gpus = [(bdf, cap_GBps)], nics = [(bdf, netdev, line_GBps, rdma)], nvmes = [(bdf, cap)]."""
    devices, links, netdevs, ports = [], [], [], []
    for bdf, cap in gpus:
        devices.append({"id": bdf, "kind": "gpu", "numa": "numa:0", "link": f"link:{bdf[:-2]}"})
        links.append({"id": f"link:{bdf[:-2]}", "functions": [bdf], "cap_GBps": cap, "gen": 4, "width": 16})
    for bdf, nd, line, rdma in nics:
        devices.append({"id": bdf, "kind": "nic", "numa": "numa:0", "link": f"link:{bdf[:-2]}", "netdevs": [nd]})
        links.append({"id": f"link:{bdf[:-2]}", "functions": [bdf], "cap_GBps": 31.5, "gen": 4, "width": 16})
        netdevs.append({"id": nd, "function": bdf, "line_GBps": line, "speed_mbps": int(line * 8000)})
        if rdma:
            ports.append({"id": rdma, "function": bdf, "link_layer": "Ethernet", "netdev": nd, "netdev_source": "gid_attrs"})
    for bdf, cap in nvmes:
        devices.append({"id": bdf, "kind": "nvme", "numa": "numa:0", "link": f"link:{bdf[:-2]}"})
        links.append({"id": f"link:{bdf[:-2]}", "functions": [bdf], "cap_GBps": cap, "gen": 3, "width": 4})
    numa = [{"id": "numa:0", "node": 0, "cpus": "0-31,64-95", "socket": "socket:0"},
            {"id": "numa:1", "node": 1, "cpus": "32-63,96-127", "socket": "socket:1"}][:sockets]
    return {"schema": "gpubase-fabric.topology/v1alpha1", "node": node,
            "sockets": [{"id": f"socket:{i}"} for i in range(sockets)], "numa": numa, "devices": devices, "links": links,
            "netdevs": netdevs, "rdma_ports": ports, "pairs": []}


def make_run(d, fields, n=60, interval_ms=1000, periods=None, marks=(), node="n1", mode="always", skew_ms=0,
             topo=None, task=None, statuses=None, t0=T0, extra_run=None, clock=True, partial_tail=False,
             late_rows=()):
    """d 에 실행 폴더를 만든다. periods = {묶음: 주기 ms}(기본 간격). statuses = {(줄 번호, 묶음): 상태}.
    late_rows = window_ok=0 으로 둘 줄 번호."""
    os.makedirs(d, exist_ok=True)
    groups = []
    for f in fields:
        if f.group not in groups:
            groups.append(f.group)
    periods = dict(periods or {})
    cs = ColumnSet(fields, groups)
    header = cs.header()
    rows = []
    last = {g: None for g in groups}
    for i in range(n):
        tick = t0 + (i + 1) * interval_ms
        row = {"tick_ms": tick, "t_end": "", "skipped_ticks": 0, "window_ok": 0 if i in late_rows else 1,
               "read_ms": 1.0}
        for g in groups:
            per = periods.get(g, interval_ms)
            due = (tick - t0) % per == 0
            st = (statuses or {}).get((i, g))
            if not due:
                row.update({f"win.{g}.start_ms": "", f"win.{g}.end_ms": "", f"status.{g}": "skip", f"fail.{g}": ""})
                continue
            start = last[g] if last[g] is not None else tick - per
            row.update({f"win.{g}.start_ms": start, f"win.{g}.end_ms": tick, f"status.{g}": st or "ok", f"fail.{g}": ""})
            last[g] = tick
        for f in fields:
            per = periods.get(f.group, interval_ms)
            due = (tick - t0) % per == 0
            v = f.fn(i, tick) if due else None
            row[f.col] = "" if v is None else repr(float(v))
        rows.append(row)
    with open(os.path.join(d, "series.csv"), "w", newline="") as fh:
        w = csv.DictWriter(fh, fieldnames=header)
        w.writeheader()
        for r in rows:
            w.writerow({k: r.get(k, "") for k in header})
        if partial_tail:
            fh.write(f"{t0 + (n + 1) * interval_ms},")      # 덜 쓴 줄
    run = {"schema": "gpubase-fabric.observation-run/v1alpha1", "run_id": f"run-{node}-{os.path.basename(d)}",
           "node": node, "mode": mode, "interval_ms": interval_ms, "started_ms": t0, "ended_ms": t0 + n * interval_ms,
           "status": "finished", "groups": {g: {"period_ms": periods.get(g, interval_ms)} for g in groups},
           "columns": cs.dictionary(), "availability": []}
    if clock:
        run["clock"] = {"wall_minus_series_ms": skew_ms}
    if task:
        run["task"] = task
    run.update(extra_run or {})
    with open(os.path.join(d, "run.json"), "w") as fh:
        json.dump(run, fh)
    with open(os.path.join(d, "topology.json"), "w") as fh:
        json.dump(topo or topology(node), fh)
    with open(os.path.join(d, "marks.csv"), "w") as fh:
        fh.write("t_ms,kind,name,value,unit\n")
        for m in marks:
            t, kind, name, *rest = m
            fh.write(f"{t},{kind},{name}" + (f",{rest[0]},{rest[1] if len(rest) > 1 else ''}" if rest else "") + "\n")
    return d


def const(v):
    return lambda i, t: v


def at(t0=T0, interval_ms=1000):
    """줄 번호 → 그 줄 틱 시각."""
    return lambda i: t0 + (i + 1) * interval_ms
