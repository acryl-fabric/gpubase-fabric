# Copyright 2026 ACRYL Inc. and the JONATHAN GPUBASE Fabric contributors
# SPDX-License-Identifier: MPL-2.0
#
# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""토폴로지 → 정적 HTML 한 장(스크립트·외부 리소스 없음).

층별 행 배치의 SVG: 위에서부터 CPU·메모리 → 루트 포트 → 스위치·브리지 1단, 2단 … → 장치(깊이와
상관없이 맨 아래 행). 소켓 사이는 UPI, CPU 와 메모리 사이는 메모리 채널. PCIe 선 굵기는 링크 폭이고
옆에 규격(Gen4 x16)을 적는다. 사용량은 그림에 겹치지 않는다(시간에 따른 활용률은 수집 결과의
타임라인으로 본다). 그 아래 장치 쌍 관계 행렬, 맨 아래 접힌 칸에 장치 트리와 JSON 원본.
"""
import html
import json

from .topology import bdf_key, relation

LEAF_W, LEAF_H, GAP, SOCK_GAP = 150, 70, 30, 110
ROW_H, TOP, MARGIN, LABEL_W = 96, 120, 24, 96
CPU_W, CPU_H, MEM_W, MEM_H = 210, 58, 124, 58
NODE_W, NODE_H = 128, 40
KIND_NAME = {"gpu": "GPU", "rnic": "RNIC", "nic": "NIC", "nvme": "NVMe", "display": "화면", "accel": "가속기",
             "other": "기타"}

CSS = """
body{margin:0;padding:18px;background:#fff;color:#1d232b;font:14px/1.45 system-ui,-apple-system,"Noto Sans KR",sans-serif}
h1{font-size:18px;margin:0 0 4px}h2{font-size:16px;margin:22px 0 8px}p.sub{color:#69737f;margin:0 0 10px}
.wrap{overflow-x:auto}
svg text{font:12px system-ui,-apple-system,"Noto Sans KR",sans-serif;fill:#1d232b}
svg .t{font-weight:700}svg .s{font-size:10.5px;fill:#4b5560}svg .lab{font-size:10.5px;fill:#5b6876}
.mem{fill:#f8b4a6;stroke:#d9826f}.cpu{fill:#f3e3cf;stroke:#b99877}.rc{fill:#e9d3b8;stroke:none}
.root_port,.unknown,.node{fill:#e4e8ee;stroke:#9aa5b1}.switch,.pci_bridge{fill:#cfc8ea;stroke:#8f84c4}
.gpu{fill:#cfe8c4;stroke:#5c9e4a}.rnic{fill:#c7def0;stroke:#4f8fc2}.nic{fill:#e3eef7;stroke:#7fa9cc}
.nvme{fill:#fbd9b8;stroke:#d9893d}.display{fill:#f2f2f2;stroke:#aaa;stroke-dasharray:4 3}
.accel{fill:#e6d5ee;stroke:#9a6fb3}.other{fill:#f5f5f5;stroke:#bbb}
.pcie{stroke:#7d9fd6;fill:none}.internal{stroke:#9aa5b1;fill:none;stroke-width:1.5}
.upi{stroke:#e0602f;stroke-width:2.5;stroke-dasharray:9 6;fill:none}.memch{stroke:#e88a78;stroke-width:2.5;stroke-dasharray:2 4;fill:none}
table{border-collapse:collapse}th,td{border:1px solid #c9ced6;padding:5px 8px;font-size:12px;text-align:center}
th{background:#eef1f5}td.SAME,td.PIX{background:#c8e6c9}td.PXB{background:#dcedc8}td.PHB{background:#fff9c4}
td.NODE{background:#ffe0b2}td.SYS{background:#ffcdd2}td.diff{outline:2px solid #c62828}
.note{font-size:12px;color:#69737f;max-width:960px}details{margin:6px 0}pre{font-size:11px;white-space:pre-wrap}
ul.tree{margin:0;padding-left:18px}
"""


def _e(s):
    return html.escape(str(s), quote=True)


# --------------------------------------------------------------------------- 그릴 나무

def _display_kind(d):
    if d["kind"] == "nic" and d.get("rdma"):
        return "rnic"
    return d["kind"] if d["kind"] in KIND_NAME else "other"


def _short_name(d):
    """상자에 넣을 모델 이름: nvidia-smi 의 GPU 이름 → lspci 의 장치 칸. 둘 다 없으면 비운다."""
    if d.get("gpu") and d["gpu"].get("name"):
        return d["gpu"]["name"]
    return d.get("model") or ""


def _tree(topo):
    """소켓별 [윗줄 노드] 와 노드 사전. 노드: id, kind, title, lines, children, link."""
    links = {l["id"]: l for l in topo["links"]}
    items = {b["id"]: ("bridge", b) for b in topo["bridges"]}
    items.update({d["id"]: ("device", d) for d in topo["devices"]})
    hbs = {h["id"]: h for h in topo["host_bridges"]}

    def parent_of(x):
        """그릴 부모: 중첩 호스트 브리지(VMD)는 건너뛰고 그 위의 기능으로 잇는다."""
        p = items[x][1]["parent"]
        while p is not None and p.startswith("hb:") and hbs.get(p, {}).get("parent"):
            p = hbs[p]["parent"]
        return p

    nodes = {}
    # 다기능 장치(같은 링크의 잎)는 상자 하나로 합친다
    for x, (typ, it) in sorted(items.items(), key=lambda kv: bdf_key(kv[0])):
        if typ == "device" and it.get("physfn"):
            continue
        key = it["link"] if typ == "device" and it["link"] else x
        n = nodes.get(key)
        if n is None:
            n = nodes[key] = {"id": key, "items": [], "children": [], "parent": parent_of(x), "typ": typ,
                              "link": links.get(it["link"]) if it.get("link") else None}
        n["items"].append(it)
    key_of = {it["id"]: n["id"] for n in nodes.values() for it in n["items"]}
    for n in nodes.values():
        p = n["parent"]
        if p is not None and not p.startswith("hb:"):
            nodes[key_of.get(p, p)]["children"].append(n)
    # 이름과 종류
    for n in nodes.values():
        it = n["items"][0]
        if n["typ"] == "bridge" and not n["children"]:
            n["children"] = []
        if n["typ"] == "bridge":
            role = it["role"]
            n["kind"] = "switch" if role in ("switch_up", "switch_down") else role
            n["title"] = {"root_port": "루트 포트", "switch_up": "스위치 상향", "switch_down": "스위치 하향",
                          "pci_bridge": "PCI 브리지"}.get(role, "브리지") + " " + it["id"][5:]
            n["lines"] = [f"{it['parent']}" if role == "root_port" else ""]
        else:
            n["kind"] = _display_kind(it) if not n["children"] else "node"
            n["title"] = it.get("label") or KIND_NAME.get(n["kind"], "장치")     # GPU0, nvme0 (bus ID 는 아래 줄)
            model = _short_name(it)
            n["lines"] = [model if len(model) <= 26 else model[:25] + "…"] + [
                " ".join([d["id"][5:]] + [r.split(":", 1)[1] for r in d["netdevs"][:1] + d["rdma_ports"]]
                         + d.get("block_devices", [])[:1]) for d in n["items"]][:2]
    numa_sock = {n["id"]: n["socket"] for n in topo["numa"]}
    sockets = {}
    for n in nodes.values():
        p = n["parent"]
        if p is None or p.startswith("hb:"):
            hb = hbs.get(p) if p else None
            sock = numa_sock.get(hb["numa"]) if hb and hb.get("numa") else None
            if sock is None:
                sock = numa_sock.get(n["items"][0].get("numa"))
            sockets.setdefault(sock or "socket:?", []).append(n)
    order = sorted(sockets, key=lambda s: (s == "socket:?", int(s.split(":")[1]) if s[7:].isdigit() else 0))
    return [(s, sorted(sockets[s], key=lambda n: bdf_key(n["items"][0]["id"]))) for s in order]


def _sort_children(n):
    n["children"].sort(key=lambda c: bdf_key(c["items"][0]["id"]))
    for c in n["children"]:
        _sort_children(c)


# --------------------------------------------------------------------------- 배치와 그리기

def _layout(socks):
    def depth(n):
        return 0 if not n["children"] else 1 + max(depth(c) for c in n["children"])
    max_depth = max((depth(n) for _, top in socks for n in top), default=0)
    leaf_row = 1 + max(max_depth, 1)
    x = MARGIN + LABEL_W + CPU_W / 2 + 50 + MEM_W   # 첫 소켓 왼쪽에 메모리 상자 자리
    placed = []
    for i, (sid, top) in enumerate(socks):
        if i:
            x += SOCK_GAP

        def place(n, row):
            nonlocal x
            n["row"] = leaf_row if not n["children"] else row
            if not n["children"]:
                n["x"] = x + LEAF_W / 2
                x += LEAF_W + GAP
                return
            for c in n["children"]:
                place(c, row + 1)
            n["x"] = sum(c["x"] for c in n["children"]) / len(n["children"])
        for n in top:
            _sort_children(n)
            place(n, 1)
        cx = sum(n["x"] for n in top) / len(top) if top else x
        placed.append((sid, top, cx))
    right = x - GAP
    if placed:     # 마지막 소켓 오른쪽의 메모리 상자
        right = max(right, placed[-1][2] + CPU_W / 2 + 50 + MEM_W)
    return placed, leaf_row, right + MARGIN


def _y(row):
    return TOP + row * ROW_H


def _size(n):
    return (LEAF_W, LEAF_H) if not n["children"] else (NODE_W, NODE_H)


def _box(x, y, w, h, cls, title, lines):
    out = [f"<rect class='{cls}' x='{x - w / 2:.1f}' y='{y:.1f}' width='{w}' height='{h}' rx='8' stroke-width='1.5'/>",
           f"<text class=t x='{x:.1f}' y='{y + (18 if lines else h / 2 + 4):.1f}' text-anchor=middle>{_e(title)}</text>"]
    for i, line in enumerate(l for l in lines if l):
        out.append(f"<text class=s x='{x:.1f}' y='{y + 33 + 14 * i:.1f}' text-anchor=middle>{_e(line)}</text>")
    return "".join(out)


def _edge(parent, child):
    _, ph = _size(parent)
    x1, y1 = parent["x"], _y(parent["row"]) + ph
    x2, y2 = child["x"], _y(child["row"])
    ymid = y1 + (_y(parent["row"] + 1) - y1) / 2
    d = f"M{x1:.1f},{y1:.1f} V{ymid:.1f} H{x2:.1f} V{y2:.1f}"
    link = child.get("link")
    if link is None:     # 스위치 안쪽처럼 물리 링크가 아닌 연결
        return f"<path class=internal d='{d}'/>"
    w = {16: 4.5, 8: 3.2, 4: 2.2, 2: 1.6, 1: 1.2}.get(link.get("width"), 1.4)
    lab = f"Gen{link['gen']} x{link['width']}" if link.get("gen") else ("링크 정보 없음" if not link.get("cap_GBps") else "")
    out = [f"<path class=pcie d='{d}' stroke-width='{w}'/>"]
    if lab:
        out.append(f"<text class=lab x='{x2 - 6:.1f}' y='{y2 - 7:.1f}' text-anchor=end>{_e(lab)}</text>")
        if link.get("cap_GBps"):
            out.append(f"<text class=lab x='{x2 + 6:.1f}' y='{y2 - 7:.1f}'>{link['cap_GBps']:.1f} GB/s</text>")
    return "".join(out)


def _walk(nodes):
    for n in nodes:
        yield n
        yield from _walk(n["children"])


def svg(topo):
    socks = _tree(topo)
    placed, leaf_row, width = _layout(socks)
    height = _y(leaf_row) + LEAF_H + 40
    numa = {n["id"]: n for n in topo["numa"]}
    sock_numa = {s["id"]: s["numa"] for s in topo["sockets"]}
    g = []
    # 범례
    lx = MARGIN
    for cls, name in (("gpu", "GPU"), ("rnic", "RNIC"), ("nic", "NIC"), ("nvme", "NVMe"), ("switch", "PCIe 스위치·브리지"),
                      ("root_port", "루트 포트"), ("cpu", "CPU 소켓"), ("mem", "메모리")):
        g.append(f"<rect class='{cls}' x='{lx}' y='14' width='26' height='14' rx='3' stroke-width='1.2'/>"
                 f"<text x='{lx + 32}' y='25'>{name}</text>")
        lx += 52 + 13 * len(name)
    g.append(f"<path class=pcie d='M{MARGIN},48 h40' stroke-width='3'/><text x='{MARGIN + 46}' y='52'>PCIe(굵기 = 폭)</text>"
             f"<path class=upi d='M{MARGIN + 170},48 h40'/><text x='{MARGIN + 216}' y='52'>소켓 간 링크</text>"
             f"<path class=memch d='M{MARGIN + 320},48 h40'/><text x='{MARGIN + 366}' y='52'>메모리 채널</text>"
             f"<path class=internal d='M{MARGIN + 450},48 h40'/><text x='{MARGIN + 496}' y='52'>내부 연결</text>")
    # CPU·메모리
    cy = _y(0)
    for i, (sid, top, cx) in enumerate(placed):
        left = i == 0
        mx = cx - CPU_W / 2 - 50 - MEM_W / 2 if left else cx + CPU_W / 2 + 50 + MEM_W / 2
        for dy in (16, 29, 42):
            a, b = (cx - CPU_W / 2, mx + MEM_W / 2) if left else (cx + CPU_W / 2, mx - MEM_W / 2)
            g.append(f"<path class=memch d='M{a:.1f},{cy + dy} L{b:.1f},{cy + dy}'/>")
        ns = [numa[n] for n in sock_numa.get(sid, []) if n in numa]
        mem = sum(n["mem_bytes"] or 0 for n in ns)
        g.append(_box(mx, cy, MEM_W, MEM_H, "mem", "메모리",
                      [" · ".join(n["id"].replace("numa:", "NUMA ") for n in ns) or "NUMA 미상",
                       f"{mem / 2 ** 30:.0f} GiB" if mem else ""]))
        cpus = ",".join(n["cpus"] or "" for n in ns)
        g.append(f"<rect class=cpu x='{cx - CPU_W / 2:.1f}' y='{cy}' width='{CPU_W}' height='{CPU_H}' rx='8' stroke-width='1.5'/>"
                 f"<rect class=rc x='{cx - CPU_W / 2 + 1:.1f}' y='{cy + 36}' width='{CPU_W - 2}' height='{CPU_H - 37}' rx='6'/>"
                 f"<text class=t x='{cx:.1f}' y='{cy + 20}' text-anchor=middle>"
                 f"{'CPU 소켓 ' + sid.split(':')[1] if sid != 'socket:?' else '소켓 미상'}</text>"
                 f"<text class=s x='{cx:.1f}' y='{cy + 50}' text-anchor=middle>루트 컴플렉스{(' · CPU ' + _e(cpus)) if cpus else ''}</text>")
        bottom = cy + CPU_H
        for n in top:
            ymid = bottom + (_y(1) - bottom) / 2
            g.append(f"<path class=internal d='M{cx:.1f},{bottom} V{ymid:.1f} H{n['x']:.1f} V{_y(n['row'])}'/>")
    if len(placed) > 1:
        for (_, _, a), (_, _, b) in zip(placed, placed[1:]):
            for dy in (14, 29, 44):
                g.append(f"<path class=upi d='M{a + CPU_W / 2:.1f},{cy + dy} L{b - CPU_W / 2:.1f},{cy + dy}'/>")
    # PCIe 선, 그다음 상자(선 위에 그린다)
    for _, top, _ in placed:
        for n in _walk(top):
            for c in n["children"]:
                g.append(_edge(n, c))
    for _, top, _ in placed:
        for n in _walk(top):
            w, h = _size(n)
            g.append(_box(n["x"], _y(n["row"]), w, h, n["kind"], n["title"], n["lines"]))
    names = {0: "CPU·메모리", 1: "루트 포트"}
    names.update({r: f"스위치·브리지 {r - 1}단" for r in range(2, leaf_row)})
    names[leaf_row] = "장치"
    for r, nm in names.items():
        g.append(f"<text class=lab x='{MARGIN}' y='{_y(r) + 24}'>{nm}</text>")
    return (f"<svg xmlns='http://www.w3.org/2000/svg' viewBox='0 0 {width:.0f} {height:.0f}' width='{width:.0f}' "
            f"height='{height:.0f}' role='img' aria-label='PCIe 토폴로지'>{''.join(g)}</svg>")


def matrix(topo):
    devs = [d for d in topo["devices"] if not d["physfn"] and d["kind"] in ("gpu", "nic", "nvme", "accel")]
    seen, shown = set(), []
    for d in devs:                      # 다기능 장치는 첫 기능만
        if d["link"] and d["link"] in seen:
            continue
        seen.add(d["link"])
        shown.append(d)
    if len(shown) < 2:
        return "<p class=note>관계를 볼 장치가 둘 이상 없다.</p>"
    nv = {frozenset((p["a"], p["b"])): p.get("nvidia_smi") for p in topo["pairs"]}
    label = {d["id"]: f"{d.get('label') or KIND_NAME[_display_kind(d)]} {d['id'][5:]}" for d in shown}
    out = ["<table><tr><th></th>" + "".join(f"<th>{_e(label[d['id']])}</th>" for d in shown) + "<th>NUMA</th></tr>"]
    for a in shown:
        out.append(f"<tr><th>{_e(label[a['id']])}</th>")
        for b in shown:
            if a is b:
                out.append("<td>—</td>")
                continue
            r = relation(topo, a["id"], b["id"]) or "?"
            other = nv.get(frozenset((a["id"], b["id"])))
            diff = " diff" if other and other != r and not other.startswith("NV") else ""
            tip = f" title='nvidia-smi: {_e(other)}'" if other else ""
            out.append(f"<td class='{r}{diff}'{tip}>{r}</td>")
        out.append(f"<td>{_e((a['numa'] or '?').replace('numa:', ''))}</td></tr>")
    out.append("</table><p class=note>PIX: 브리지(스위치는 하나로 센다) 하나만 지난다 · PXB: 여러 브리지 · PHB: 같은 호스트 브리지 · "
               "NODE: 같은 NUMA 노드의 다른 호스트 브리지 · SYS: 소켓 간 링크를 건넌다. 빨간 테두리는 nvidia-smi topo -m 과 다른 칸"
               "(칸에 마우스를 올리면 nvidia-smi 값).</p>")
    return "".join(out)


def tree_list(topo):
    socks = _tree(topo)

    def li(n):
        kids = "".join(li(c) for c in n["children"])
        lines = " · ".join(l for l in n["lines"] if l)
        return f"<li>{_e(n['title'])}{(' — ' + _e(lines)) if lines else ''}{f'<ul class=tree>{kids}</ul>' if kids else ''}</li>"
    return "".join(f"<p><b>{_e(s)}</b></p><ul class=tree>{''.join(li(n) for n in top)}</ul>" for s, top in socks)


def render(topo, title=None):
    title = title or f"PCIe 토폴로지{(' — ' + topo['node']) if topo.get('node') else ''}"
    raw = json.dumps(topo, ensure_ascii=False, indent=1)
    return (f"<!doctype html><html lang=ko><meta charset=utf-8><meta name=viewport content='width=device-width,initial-scale=1'>"
            f"<title>{_e(title)}</title><style>{CSS}</style><body><h1>{_e(title)}</h1>"
            f"<p class=sub>sysfs PCI 트리에서 만들었다. 같은 PCIe 층은 같은 행, 장치는 맨 아래 행. 링크 용량은 양 끝 최대 속도·폭 중 작은 값.</p>"
            f"<div class=wrap>{svg(topo)}</div>"
            f"<h2>장치 쌍 관계</h2>{matrix(topo)}"
            f"<details><summary><b>장치 트리</b></summary>{tree_list(topo)}</details>"
            f"<details><summary><b>topology.json</b></summary><pre>{_e(raw)}</pre></details></body></html>")
