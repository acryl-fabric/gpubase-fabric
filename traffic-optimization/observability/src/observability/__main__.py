# Copyright 2026 ACRYL Inc. and the JONATHAN GPUBASE Fabric contributors
# SPDX-License-Identifier: MPL-2.0
#
# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""python -m observability <명령>.

  topo      노드의 PCIe 토폴로지(텍스트, JSON, HTML)
  collect   통합 수집(실행 폴더에 시계열과 열 사전)
  watch     터미널 실시간 화면(파일 없음)
  page      실행 폴더의 페이지(위 토폴로지·용량, 아래 타임라인)
  summarize 실행 폴더의 구간 요약(summary.json)
"""
import argparse
import sys

from . import VERSION
from . import topology as tp
from . import topology_enrich, topology_html
from .hostenv import HostEnv
from .run import dumps, prepare_out_file, write_atomic

PROG = "python -m observability"


def _gbps(v):
    return f"{v:.1f} GB/s" if v is not None else "용량 모름"


def text_tree(topo):
    """사람이 읽는 트리: 소켓 → 호스트 브리지 → 브리지 → 장치."""
    numa = {n["id"]: n for n in topo["numa"]}
    links = {l["id"]: l for l in topo["links"]}
    kids = {}
    for x in topo["bridges"] + topo["devices"]:
        kids.setdefault(x["parent"], []).append(x)
    for h in topo["host_bridges"]:
        if h["parent"]:
            kids.setdefault(h["parent"], []).append(h)
    lines = []

    def item(x, depth):
        pad = "  " * depth
        if x["id"].startswith("hb:"):
            lines.append(f"{pad}{x['id']}")
        elif "role" in x:
            lines.append(f"{pad}{x['id']}  {x['role']}" + (f"  {x.get('name')}" if x.get("name") else ""))
        else:
            l = links.get(x["link"]) if x["link"] else None
            spec = f"Gen{l['gen']} x{l['width']}, {_gbps(l['cap_GBps'])}" if l and l["gen"] else (
                "링크 정보 없음" if l else "")
            refs = " ".join([r.split(":", 1)[1] for r in x["netdevs"] + x["rdma_ports"]] + x["block_devices"])
            name = (x.get("gpu") or {}).get("name") or x.get("model") or ""
            kind = x.get("label") or x["kind"]          # GPU0, nvme0 (이름이 없으면 종류)
            lines.append(f"{pad}{x['id']}  {kind}" + (f"  {name}" if name else "") +
                         (f"  [{spec}]" if spec else "") + (f"  {refs}" if refs else ""))
        for c in sorted(kids.get(x["id"], []), key=lambda c: (c["id"].startswith("hb:"), tp.bdf_key(c["id"]))):
            item(c, depth + 1)

    by_socket = {}
    for h in topo["host_bridges"]:
        if h["parent"]:
            continue
        sock = numa.get(h["numa"], {}).get("socket") if h["numa"] else None
        by_socket.setdefault(sock, []).append(h)
    for sock in sorted(by_socket, key=lambda s: (s is None, s or "")):
        ns = [n for n in topo["numa"] if n["socket"] == sock] if sock else []
        head = f"소켓 {sock.split(':')[1]}" if sock else "소켓 미상"
        if ns:
            head += "  " + ", ".join(f"NUMA {n['node']} (CPU {n['cpus']})" for n in ns)
        lines.append(head)
        for h in by_socket[sock]:
            item(h, 1)
    return "\n".join(lines) + "\n"


def cmd_topo(args, env=None):
    for path in (args.json, args.html):
        why = prepare_out_file(path)
        if why:
            print(why, file=sys.stderr)
            return 2
    env = env or HostEnv()
    topo = tp.build(env, include_all=args.all, node=args.node, pairs=args.pairs)
    topology_enrich.enrich(topo, env, tools=not args.no_tools)
    topo["tool_version"] = VERSION
    if args.json == "-":
        sys.stdout.write(dumps(topo))
        return 0
    if args.json:
        write_atomic(args.json, dumps(topo))
    if args.html:
        write_atomic(args.html, topology_html.render(topo))
    if not args.json and not args.html:
        sys.stdout.write(text_tree(topo))
    return 0


def parser():
    ap = argparse.ArgumentParser(prog=PROG, description="GPU 노드 관측: PCIe 토폴로지와 통합 수집")
    ap.add_argument("--version", action="version", version=f"%(prog)s {VERSION}")
    sub = ap.add_subparsers(dest="cmd", required=True, metavar="<명령>")
    t = sub.add_parser("topo", help="PCIe 토폴로지", description="sysfs PCI 트리로 노드의 PCIe 토폴로지를 만든다")
    t.add_argument("--json", metavar="FILE", help="JSON 으로 쓴다('-' 이면 표준 출력에 JSON 만)")
    t.add_argument("--html", metavar="FILE", help="정적 HTML 로 쓴다(스크립트 없음)")
    t.add_argument("--all", action="store_true", help="관심 장치(GPU·NIC·NVMe·가속기·화면)만이 아니라 모든 PCI 기능")
    t.add_argument("--pairs", choices=("default", "all", "none"), default="default",
                   help="장치 쌍 관계: default(GPU·NIC·NVMe 조합) | all | none")
    t.add_argument("--no-tools", action="store_true", help="lspci·nvidia-smi 를 부르지 않는다(sysfs 만)")
    t.add_argument("--node", help="출력에 적을 노드 이름")
    t.set_defaults(func=cmd_topo)

    pr = sub.add_parser("probe", help="수집할 수 있는 것 점검", description="collect 를 시작할 때처럼 채널마다 대상을 찾아 "
                        "한 번 읽어 보고, 쓸 수 있는 것과 없는 이유를 보인다(파일을 만들지 않는다)")
    pr.add_argument("--mode", choices=("always", "profile"), default="always", help="주기를 볼 모드(기본 always)")
    pr.add_argument("--channels", metavar="LIST", help="점검할 채널(쉼표). 기본은 전부(task 는 collect -- 명령에서만)")
    pr.add_argument("--json", action="store_true", help="JSON 보고서를 표준 출력에")
    pr.add_argument("--no-tools", action="store_true", help="lspci·nvidia-smi 를 부르지 않는다")
    pr.add_argument("--node", help="보고서에 적을 노드 이름")
    pr.set_defaults(func=_probe)

    mg = sub.add_parser("merge", help="실행 폴더 맞대어 붙이기", description="여러 실행 폴더(보통 노드마다 하나)의 "
                        "series.csv 를 tick_ms 로 외부 조인한다(재집계 없음). 노드 사이 시계 동기는 보장하지 않는다")
    mg.add_argument("runs", nargs="+", metavar="DIR", help="collect 의 실행 폴더(둘 이상, 간격이 같고 노드 이름이 달라야 한다)")
    mg.add_argument("--out", required=True, metavar="FILE", help="쓸 CSV. 계보는 FILE.merge.json")
    mg.set_defaults(func=_merge)

    c = sub.add_parser("collect", help="통합 수집", description="틱 격자에 맞춰 장치·커널 카운터를 모아 실행 폴더에 남긴다")
    c.add_argument("--out", required=True, metavar="DIR", help="실행 폴더(없거나 비어 있어야 한다)")
    c.add_argument("--prometheus", type=int, metavar="PORT", help="최신 행을 Prometheus 게이지로 이 포트에서 내보낸다(/metrics)")
    c.add_argument("--prometheus-addr", default="127.0.0.1", metavar="ADDR", help="내보낼 주소(기본 127.0.0.1, 인증 없음)")
    c.add_argument("--mode", choices=("always", "profile"), default=None,
                   help="always: 상시(기본 1 s, 가벼운 항목) | profile: 작업 프로파일(기본 0.1 s, 항목 많이). "
                        "기본은 명령을 감싸면 profile, 아니면 always")
    c.add_argument("-i", "--interval", type=float, metavar="SEC", help="간격(초, 0.01 이상). 기본은 모드에 따른다")
    c.add_argument("--duration", type=float, metavar="SEC", help="이 시간만큼 모으고 끝낸다(없으면 Ctrl-C 까지)")
    c.add_argument("--channels", metavar="LIST", help="쓸 채널(쉼표). 기본은 전부: link,rnic,pause,kernel,memory,mbm,gpu")
    c.add_argument("--no-tools", action="store_true", help="토폴로지 덧붙이기에서 lspci·nvidia-smi 를 부르지 않는다")
    c.add_argument("--node", help="run.json 에 적을 노드 이름(기본 호스트 이름)")
    c.add_argument("--html", metavar="FILE", help="모니터링 페이지(위 토폴로지·용량, 아래 최근 타임라인)를 주기적으로 다시 쓴다")
    c.add_argument("--html-every", type=float, default=10, metavar="SEC", help="페이지를 다시 쓰는 주기(기본 10초)")
    c.add_argument("--html-window", type=int, default=1800, metavar="SEC", help="페이지에 보일 최근 구간(기본 1800초)")
    c.add_argument("--pre", type=float, default=2.0, metavar="SEC", help="명령을 감쌀 때 작업 전 기준 구간(기본 2초)")
    c.add_argument("--post", type=float, default=2.0, metavar="SEC", help="명령을 감쌀 때 작업이 끝난 뒤 더 모으는 구간(기본 2초)")
    c.add_argument("--redact-cmd", action="store_true", help="run.json 에 감싼 명령을 남기지 않는다")
    c.add_argument("--keep", type=float, metavar="SEC", help="명령을 감싸지 않을 때 디스크에 남길 최근 구간(기본 1800초, "
                   "0 = 다 남김). 감싼 작업은 표시한 구간(PROF_MARK)만 남긴다")
    c.add_argument("command", nargs=argparse.REMAINDER, metavar="-- 명령 [인자...]",
                   help="이 명령을 감싸 실행하며 모은다. 작업이 끝나면 --post 뒤에 끝내고, 작업의 종료 코드를 돌려준다")
    c.set_defaults(func=_collect)

    w = sub.add_parser("watch", help="터미널 실시간 화면", description="collect 와 같은 수집을 파일 없이 돌리며 장치별 최근 값을 보인다")
    w.add_argument("--mode", choices=("always", "profile"), default="always")
    w.add_argument("-i", "--interval", type=float, metavar="SEC", help="간격(초). 기본은 모드에 따른다")
    w.add_argument("--channels", metavar="LIST", help="쓸 채널(쉼표). 기본은 전부")
    w.add_argument("--no-tools", action="store_true", help="lspci·nvidia-smi 를 부르지 않는다")
    w.add_argument("--node", help="화면에 적을 노드 이름")
    w.add_argument("--once", action="store_true", help="한 번 보이고 끝낸다(화면을 지우지 않는다)")
    w.set_defaults(func=_watch)

    p = sub.add_parser("page", help="실행 폴더의 페이지", description="collect 의 실행 폴더로 페이지(위 토폴로지·용량, 아래 "
                       "타임라인)를 그린다. 수집 중인 폴더도 된다")
    p.add_argument("run", metavar="DIR", help="collect 의 실행 폴더")
    p.add_argument("--html", required=True, metavar="FILE", help="쓸 HTML 파일")
    p.add_argument("--window", type=float, metavar="SEC", help="마지막 줄에서 이만큼 전까지만(기본 실행 전체)")
    p.add_argument("--refresh", type=float, metavar="SEC", help="이 주기로 스스로 새로고침하는 수집 중 페이지로 그린다")
    p.add_argument("--nice", type=int, default=0, help=argparse.SUPPRESS)
    p.set_defaults(func=_page)

    s = sub.add_parser("summarize", help="구간 요약", description="실행 폴더의 열마다 구간 통계를 summary.json 으로 쓴다. "
                       "기본 구간은 실행 전체와(명령을 감쌌으면) 작업 구간. 작업이 구간 표시(PROF_MARK)를 남겼으면 작업 구간 대신 표시한 구간마다")
    s.add_argument("run", metavar="DIR", help="collect 의 실행 폴더")
    s.add_argument("--from", dest="from_", metavar="T", help="구간 시작(UTC epoch ms 또는 ISO, 예: 2026-12-02T10:00:00Z)")
    s.add_argument("--to", metavar="T", help="구간 끝(포함하지 않음)")
    s.add_argument("--marks", metavar="CSV", help="name,start,end 줄마다 구간 하나")
    s.add_argument("--out", metavar="FILE", help="쓸 파일(기본 DIR/summary.json, '-' 이면 표준 출력)")
    s.set_defaults(func=_summarize)

    pd = sub.add_parser("predict", help="경합 자원 목록(혼자 프로파일들)", description="작업마다 혼자 돌린 실행 폴더로 "
                        "작업·단계별 자원 사용과, 둘 이상의 작업이 함께 쓰는 자원의 수요 합(단독 분위수의 합) / 사양을 낸다. "
                        "같이 돌리기 전의 주의 목록이지 판정이 아니다")
    pd.add_argument("runs", nargs="+", metavar="RUN", help="작업 하나씩 혼자 돌린 collect 실행 폴더(1개 이상)")
    pd.add_argument("--name", metavar="A,B,...", help="실행 순서대로 작업 이름(표시가 없거나 이름을 바꿀 때)")
    pd.add_argument("--spec", metavar="FILE", help="관리자가 준 사양(spec.json: 소켓 메모리, NVMe 정격 등)")
    pd.add_argument("--idle", metavar="RUN", action="append", help="작업 없이 돌린 상시 실행(여러 번 줄 수 있다. 같은 노드에 "
                    "여럿이면 실행마다 잰 잡음의 중앙값). '쓴다'의 기준(유휴 잡음)을 여기서 잰다. 없으면 각 실행의 작업 전 기준 구간에서")
    pd.add_argument("--config", metavar="FILE", help="문턱 설정(JSON). 기본값을 덮는다")
    pd.add_argument("--out", metavar="FILE", help="쓸 파일(기본 prediction.json, '-' 이면 표준 출력에 JSON 만)")
    pd.set_defaults(func=_predict)

    rk = sub.add_parser("rank", help="먼저 볼 자원(같이 돌린 상시 실행)", description="같이 돌린 상시 실행에서 피해 작업마다 "
                        "먼저 볼 자원 묶음과 근거(사용·공유·노출도·압축·위치 신호)를 낸다. 원인을 판정하지 않는다")
    rk.add_argument("prediction", metavar="PREDICTION", help="predict 가 쓴 prediction.json")
    rk.add_argument("corun", metavar="CORUN", help="같이 돌린 상시 collect 실행 폴더(작업들이 PROF_MARK 로 구간을 남김)")
    rk.add_argument("--victim", required=True, metavar="NAME", help="피해 작업 이름(prediction.json 의 작업)")
    rk.add_argument("--from", dest="from_", metavar="T", help="표시 대신 이 구간(UTC ms 또는 ISO). 동시 작업은 모름으로 본다")
    rk.add_argument("--to", metavar="T", help="구간 끝")
    rk.add_argument("--control", metavar="RUN", help="대조 실행: 묶음의 자원 하나만 떼고 같은 작업들을 다시 돌린 상시 실행 폴더")
    rk.add_argument("--control-changed", metavar="RES", help="대조에서 바꾼 자원(사람이 적는 이름이나 자원 id)")
    rk.add_argument("--peer", metavar="RUN", help="두 노드일 때 상대 노드의 상시 실행 폴더(흐름 제어를 근거로 붙임)")
    rk.add_argument("--peer-port", metavar="NETDEV", help="상대 노드의 포트(netdev 이름). 포트가 하나면 생략")
    rk.add_argument("--peer-clock-ok", action="store_true", help="두 노드 시계가 맞다(PTP·NTP 확인)고 밝힌다")
    rk.add_argument("--config", metavar="FILE", help="문턱 설정(JSON). prediction.json 의 설정을 덮는다")
    rk.add_argument("--out", metavar="FILE", help="쓸 파일(기본 rank.json, '-' 이면 표준 출력에 JSON 만)")
    rk.set_defaults(func=_rank)

    m = sub.add_parser("mark", help="구간 표시·진행량 남기기", description="작업 안에서 구간 표시나 진행량을 남긴다(환경 변수 "
                       "PROF_MARK 의 파일에 한 줄). PROF_MARK 가 없으면 아무것도 하지 않는다")
    m.add_argument("kind", choices=("start", "end", "mark", "progress"),
                   help="start·end = 구간의 시작·끝(같은 이름끼리 짝), mark = 한 시점, progress = 누적 진행량(값 필요)")
    m.add_argument("name", help="이름(쉼표·따옴표 없이). 작업이 여럿이면 작업/단계")
    m.add_argument("value", nargs="?", type=float, help="수(progress 는 지금까지의 누적: 스텝·샘플·바이트 등)")
    m.add_argument("--unit", metavar="U", help="value 의 단위(예: steps)")
    m.add_argument("--file", metavar="FILE", help="표시 파일(기본 $PROF_MARK)")
    m.set_defaults(func=_mark)
    return ap


def _mark(args, env=None):
    from .marks import cmd_mark
    return cmd_mark(args)


def _predict(args, env=None):
    from .contention import cmd_predict
    return cmd_predict(args)


def _rank(args, env=None):
    from .rank import cmd_rank
    return cmd_rank(args)


def _summarize(args, env=None):
    from .summary import cmd_summarize
    return cmd_summarize(args)


def _page(args, env=None):
    from .page import cmd_page
    return cmd_page(args)


def _probe(args, env=None):
    from .probe import cmd_probe
    return cmd_probe(args, env)


def _merge(args, env=None):
    from .merge import cmd_merge
    return cmd_merge(args, env)


def _watch(args, env=None):
    from .watch import cmd_watch
    return cmd_watch(args, env)


def _collect(args, env=None):
    from .collect import cmd_collect
    return cmd_collect(args, env)


def main(argv=None, env=None):
    """env: 테스트가 가짜 호스트를 넣는다. 없으면 실제 호스트."""
    args = parser().parse_args(argv)
    args.argv = list(sys.argv[1:] if argv is None else argv)
    return args.func(args, env)


if __name__ == "__main__":
    sys.exit(main())
