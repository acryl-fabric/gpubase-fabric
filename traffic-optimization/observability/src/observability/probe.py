# Copyright 2026 ACRYL Inc. and the JONATHAN GPUBASE Fabric contributors
# SPDX-License-Identifier: MPL-2.0
#
# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""probe: 이 노드에서 수집할 수 있는 것을 미리 본다(파일을 만들지 않는다, sudo 를 쓰지 않는다).

collect 가 시작할 때 하는 것과 같은 일을 한다: 토폴로지를 만들고, 채널마다 probe 로 대상을 찾아 실제로 한 번
읽어 본다(GPU 는 dcgmi 로 짧게, NIC 는 ethtool 통계 한 번). 그 결과를 채널·대상별 상태(ok / unsupported /
denied / disabled …)와 이유, 묶음별 주기와 열 수로 보인다. 쓸 수 없는 채널의 값만 빠지고 나머지는 모인다
(환경에 맞춰 가용 채널만 쓴다).

권한 안내: 작업 카운터(task)와 소켓 메모리(memory, uncore IMC)는 perf 이벤트를 연다. root 이거나
kernel.perf_event_paranoid 가 낮거나(task 는 2 이하, 시스템 전체 uncore 는 0 이하) 실행 파일에 CAP_PERFMON 이 있어야
한다. GPU 채널은 DCGM 호스트 엔진(nv-hostengine)이 돌고 있어야 한다.

종료 코드: 쓸 수 있는 채널이 하나라도 있으면 0, 하나도 없으면 1, 토폴로지를 못 만들면 2.
"""
import json
import socket
import sys

from . import topology as tp
from . import topology_enrich

HINTS = {
    "denied": "권한이 없다",
    "unsupported": "이 노드에 없거나 읽을 수 없다",
    "disabled": "꺼져 있다",
}


def run_probe(env, mode="always", names=None, tools=True, node=None):
    """→ 보고서 dict. 채널마다 대상별 가용성, 필드 수, 묶음 주기."""
    from .collect import CHANNELS, DEFAULT_INTERVAL_MS, GpuChannel, PauseChannel
    topo = tp.build(env, node=node)
    topology_enrich.enrich(topo, env, tools=tools)
    interval = DEFAULT_INTERVAL_MS[mode]
    report = {"node": node or topo.get("node") or socket.gethostname(), "mode": mode, "interval_ms": interval, "channels": []}
    for name in names or [n for n in CHANNELS if n != "task"]:
        ch = CHANNELS[name]()
        if isinstance(ch, PauseChannel):
            ch.deadline_s = interval / 2000
        if isinstance(ch, GpuChannel):
            ch.dcgm_ms = 100 if mode == "profile" else max(100, interval // 2)
        try:
            fields, avail = ch.probe(env, topo, mode)
        except Exception as e:           # 채널 하나가 죽어도 다른 채널은 본다
            report["channels"].append({"channel": name, "error": f"{type(e).__name__}: {e}", "targets": [],
                                       "groups": {}, "fields": 0})
            continue
        groups = {}
        for g, min_ms in ch.groups(mode).items():
            n = sum(1 for f in fields if f.group == g)
            if n:
                ticks = max(1, -(-max(min_ms, interval) // interval))
                groups[g] = {"period_ms": ticks * interval, "fields": n}
        targets = {}
        for a in avail:
            d = a.as_dict()
            targets.setdefault((d["target"], d["status"]), d)
        for f in fields:                 # 필드가 있는 대상은 ok(채널이 따로 적지 않았어도)
            targets.setdefault((f.target, "ok"), {"channel": name, "target": f.target, "status": "ok", "reason": ""})
        report["channels"].append({"channel": name, "fields": len(fields), "groups": groups,
                                   "targets": sorted(targets.values(), key=lambda d: (d["status"] != "ok", d["target"]))})
    report["perf_event_paranoid"] = env.read_int("/proc/sys/kernel/perf_event_paranoid")
    report["usable"] = [c["channel"] for c in report["channels"] if c["fields"]]
    return report


def _line(c):
    ok = [t for t in c["targets"] if t["status"] == "ok"]
    bad = [t for t in c["targets"] if t["status"] != "ok"]
    head = f"{c['channel']:<7} "
    if c.get("error"):
        return [head + f"오류: {c['error']}"]
    if c["fields"]:
        per = ", ".join(f"{g} {v['period_ms'] / 1000:g}초({v['fields']}열)" for g, v in c["groups"].items())
        out = [head + f"ok — 대상 {len(ok)}개, {per}"]
    else:
        out = [head + "쓸 수 없음"]
    for t in bad:
        out.append(f"        - {t['target']}: {t['status']} {t.get('reason') or HINTS.get(t['status'], '')}".rstrip())
    return out


def cmd_probe(args, env=None):
    from .collect import CHANNELS
    from .hostenv import HostEnv
    env = env or HostEnv()
    names = args.channels.split(",") if args.channels else None
    for n in names or []:
        if n not in CHANNELS or n == "task":
            print(f"알 수 없는 채널: {n} (가능: {', '.join(c for c in CHANNELS if c != 'task')})", file=sys.stderr)
            return 2
    try:
        rep = run_probe(env, args.mode, names, tools=not args.no_tools, node=args.node)
    except Exception as e:
        print(f"토폴로지를 만들지 못했다: {type(e).__name__}: {e}", file=sys.stderr)
        return 2
    if args.json:
        print(json.dumps(rep, ensure_ascii=False, indent=1))
    else:
        print(f"노드 {rep['node']} — {rep['mode']} 모드(간격 {rep['interval_ms'] / 1000:g}초)")
        for c in rep["channels"]:
            print("\n".join(_line(c)))
        p = rep["perf_event_paranoid"]
        print(f"\nperf_event_paranoid = {p if p is not None else '?'}: 작업 카운터(collect -- 명령의 task 채널)는 2 이하, "
              "소켓 메모리(memory)는 0 이하 또는 CAP_PERFMON 이 필요하다")
        print("GPU 채널은 DCGM 호스트 엔진이 필요하다(sudo systemctl start nvidia-dcgm).")
    return 0 if rep["usable"] else 1
