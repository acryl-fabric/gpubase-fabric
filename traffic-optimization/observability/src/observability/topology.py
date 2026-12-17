# Copyright 2026 ACRYL Inc. and the JONATHAN GPUBASE Fabric contributors
# SPDX-License-Identifier: MPL-2.0
#
# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""노드 내부 PCIe 토폴로지. sysfs PCI 트리만 읽는다(CPU 제조사와 무관).

장치마다 /sys/bus/pci/devices/<bdf> 의 실제 경로(예: /sys/devices/pci0000:30/0000:30:02.0/0000:31:00.0)를
따라가 호스트 브리지 → 브리지 → 장치의 트리를 만든다. 경로의 모든 구성요소를 읽으므로 PCIe 스위치나
PCI 브리지 뒤의 장치도 빠지지 않는다. VMD 처럼 PCI 기능 아래 다시 나타나는 루트 버스(pci10000:00)는
그 기능을 부모로 하는 호스트 브리지로 둔다.

포트 역할(root_port / switch_up / switch_down / pci_bridge)은 설정 공간(root 필요)이 아니라 트리 모양으로
추론한다. 링크 용량은 양 끝(위쪽 포트와 장치)의 최대 속도·폭 중 작은 값으로 계산하고, 한쪽이라도
모르면 null 이다.
"""
import re

from .hostenv import HostEnv

SCHEMA = "gpubase-fabric.topology/v1alpha1"
PCI_DEVICES = "/sys/bus/pci/devices"
SYS_NODE = "/sys/devices/system/node"
SYS_CPU = "/sys/devices/system/cpu"
SYS_IB = "/sys/class/infiniband"

_BDF = re.compile(r"^([0-9a-fA-F]{4,8}):([0-9a-fA-F]{2}):([0-9a-fA-F]{2})\.([0-7])$")
_HB = re.compile(r"^pci([0-9a-fA-F]{4,8}):([0-9a-fA-F]{2})$")
_GTS = re.compile(r"([\d.]+)\s*GT/s")
GPU_VENDORS = {0x10DE, 0x1002}     # VGA 클래스로 보이는 NVIDIA·AMD GPU


# --------------------------------------------------------------------------- 이름과 단위

def parse_bdf(text):
    """'0000:31:00.0' → (도메인, 버스, 장치, 기능). 형식이 아니면 None."""
    m = _BDF.match(text or "")
    if not m:
        return None
    return int(m.group(1), 16), int(m.group(2), 16), int(m.group(3), 16), int(m.group(4))


def bdf_str(domain, bus, dev, fn):
    """정규 BDF: 도메인은 최소 4자리 16진 소문자, 상위 자릿수는 보존한다."""
    return f"{domain:04x}:{bus:02x}:{dev:02x}.{fn}"


def normalize_bdf(text):
    p = parse_bdf(text)
    return bdf_str(*p) if p else None


def bdf_key(bdf):
    return parse_bdf(bdf) or (1 << 32, 0, 0, 0)


def link_id(bdf):
    """다기능 장치는 링크 하나를 같이 쓴다: 기능 번호를 뺀 BDF."""
    return "link:" + bdf.rsplit(".", 1)[0]


def hb_id(domain, bus):
    return f"hb:{domain:04x}:{bus:02x}"


def parse_gts(text):
    m = _GTS.search(text or "")
    return float(m.group(1)) if m else None


def lane_GBps(gts):
    """레인 하나의 데이터 속도(GB/s). Gen1·2 는 8b/10b, Gen3~5 는 128b/130b. 32 GT/s 초과는 모른다."""
    if gts is None or gts <= 0 or gts > 32:
        return None
    enc = 8 / 10 if gts <= 5.0 else 128 / 130
    return gts * enc / 8


def pcie_gen(gts):
    return {2.5: 1, 5.0: 2, 8.0: 3, 16.0: 4, 32.0: 5}.get(gts)


def link_capacity(up_speed, up_width, dev_speed, dev_width):
    """양 끝의 최대 속도·폭 각각의 최솟값으로 용량(GB/s). 한쪽이라도 모르면 None."""
    if None in (up_speed, up_width, dev_speed, dev_width):
        return None, None, None
    speed, width = min(up_speed, dev_speed), min(up_width, dev_width)
    lane = lane_GBps(speed)
    return speed, width, (round(lane * width, 3) if lane else None)


def device_kind(cls, vendor):
    """PCI 클래스 → 관심 장치 종류. 관심 밖이면 None."""
    if cls is None:
        return None
    base, sub = cls >> 16, (cls >> 8) & 0xFF
    if base == 0x03:
        if sub == 0x02 or vendor in GPU_VENDORS:
            return "gpu"
        return "display"
    if base == 0x02:
        return "nic"            # Ethernet(0x00), InfiniBand(0x07) 등
    if base == 0x01 and sub == 0x08:
        return "nvme"
    if base == 0x12:
        return "accel"
    return None


def is_bridge(cls):
    return cls is not None and (cls >> 8) in (0x0604, 0x0609)


# --------------------------------------------------------------------------- 읽기

def _parse_path(real):
    """실제 경로 → [('hb', 도메인, 버스) | ('fn', bdf)] (경로 순서). PCI 와 무관한 앞부분은 건너뛴다."""
    out = []
    for comp in real.split("/"):
        m = _HB.match(comp)
        if m:
            out.append(("hb", int(m.group(1), 16), int(m.group(2), 16)))
            continue
        b = normalize_bdf(comp)
        if b and out:
            out.append(("fn", b))
    return out


def _cpulist_first(text):
    if not text:
        return None
    first = text.split(",")[0].split("-")[0].strip()
    return int(first) if first.isdigit() else None


def read_numa(env):
    nodes = []
    for name in env.listdir(SYS_NODE) or []:
        m = re.match(r"^node(\d+)$", name)
        if not m:
            continue
        n = int(m.group(1))
        cpus = env.read(f"{SYS_NODE}/{name}/cpulist")
        first = _cpulist_first(cpus)
        pkg = env.read_int(f"{SYS_CPU}/cpu{first}/topology/physical_package_id") if first is not None else None
        mem = env.read(f"{SYS_NODE}/{name}/meminfo") or ""
        mm = re.search(r"MemTotal:\s+(\d+)\s*kB", mem)
        nodes.append({"id": f"numa:{n}", "node": n, "cpus": cpus or None,
                      "socket": f"socket:{pkg}" if pkg is not None and pkg >= 0 else None,
                      "mem_bytes": int(mm.group(1)) * 1024 if mm else None,
                      "smt": _smt_groups(env, cpus)})
    nodes.sort(key=lambda x: x["node"])
    return nodes


def _smt_groups(env, cpus):
    """노드 CPU 의 하이퍼스레드 짝 묶음(코어마다 thread_siblings_list), 첫 CPU 순. 하나라도 못 읽으면 None.

    CPU 번호만으로는 짝을 알 수 없어(제조사·BIOS 마다 번호 규칙이 다르다) sysfs 를 그대로 옮긴다."""
    groups = {}
    for part in (cpus or "").split(","):
        lo, _, hi = part.strip().partition("-")
        if not lo.isdigit() or (hi and not hi.isdigit()):
            return None
        for c in range(int(lo), int(hi or lo) + 1):
            text = env.read(f"{SYS_CPU}/cpu{c}/topology/thread_siblings_list")
            if not text:
                return None
            groups.setdefault(text.strip(), _cpulist_first(text))
    return [g for g, _ in sorted(groups.items(), key=lambda kv: kv[1])] or None


def _attr_int(env, base, name, b=0):
    return env.read_int(f"{base}/{name}", base=b)


def _func_attrs(env, bdf):
    base = f"{PCI_DEVICES}/{bdf}"
    cls = _attr_int(env, base, "class", 16)
    numa = env.read_int(f"{base}/numa_node")
    drv = env.realpath(f"{base}/driver") if env.exists(f"{base}/driver") else None
    physfn = env.realpath(f"{base}/physfn") if env.exists(f"{base}/physfn") else None
    return {
        "class": cls,
        "vendor": _attr_int(env, base, "vendor", 16),
        "device": _attr_int(env, base, "device", 16),
        "numa": numa if numa is not None and numa >= 0 else None,
        "driver": drv.rsplit("/", 1)[-1] if drv else None,
        "physfn": normalize_bdf(physfn.rsplit("/", 1)[-1]) if physfn else None,
        "max_speed": parse_gts(env.read(f"{base}/max_link_speed")),
        "max_width": env.read_int(f"{base}/max_link_width"),
        "cur_speed": parse_gts(env.read(f"{base}/current_link_speed")),
        "cur_width": env.read_int(f"{base}/current_link_width"),
    }


def _net_speed(env, name):
    """이더넷 협상 속도(/sys/class/net/<이름>/speed, Mb/s) → 방향당 GB/s. 링크가 꺼져 있거나 모르면 None.
    포트를 지나는 바이트의 상한이다(PCIe 링크 용량과 별개, 사용률 분모는 둘 중 작은 쪽)."""
    mbps = env.read_int(f"/sys/class/net/{name}/speed")
    return {"speed_Mbps": mbps if mbps and mbps > 0 else None,
            "line_GBps": round(mbps / 8000, 3) if mbps and mbps > 0 else None}


def _port_netdev(env, dev, port, link_layer, netdevs):
    """RDMA 포트 → 그 포트의 netdev 와 출처. RoCE 포트는 GID 0 의 netdev(gid_attrs/ndevs/0)가 그 포트의 것이다.
    그것을 못 읽으면 같은 PCI 기능의 netdev 가 하나뿐인 이더넷 포트만 그것으로 한다. 여럿이거나 InfiniBand 면 모른다
    (None): 다중 포트·대표 netdev 가 있는 기능에서 첫 netdev 를 고르면 다른 포트의 회선을 분모로 쓴다."""
    name = env.read(f"{SYS_IB}/{dev}/ports/{port}/gid_attrs/ndevs/0")
    if name:
        return f"netdev:{name}", "gid_attrs"
    if link_layer == "Ethernet" and len(netdevs) == 1:
        return f"netdev:{netdevs[0]}", "only_netdev"
    return None, None


def _refs(env, bdf):
    base = f"{PCI_DEVICES}/{bdf}"
    netdevs = env.listdir(f"{base}/net") or []
    rdma_ports = []
    for dev in env.listdir(f"{base}/infiniband") or []:
        for port in env.listdir(f"{SYS_IB}/{dev}/ports") or []:
            ll = env.read(f"{SYS_IB}/{dev}/ports/{port}/link_layer")
            nd, src = _port_netdev(env, dev, port, ll, netdevs)
            rdma_ports.append({"id": f"rdma:{dev}/{port}", "device": dev, "port": int(port) if port.isdigit() else port,
                               "link_layer": ll, "function": bdf, "netdev": nd, "netdev_source": src})
    block, ctrls = [], []
    for ctrl in env.listdir(f"{base}/nvme") or []:
        ctrls.append(ctrl)
        for ns in env.listdir(f"{base}/nvme/{ctrl}") or []:
            if re.match(rf"^{re.escape(ctrl)}n\d+$", ns) or re.match(r"^nvme\d+c\d+n\d+$", ns):
                block.append(ns)
    return netdevs, rdma_ports, block, sorted(ctrls)


# --------------------------------------------------------------------------- 만들기

def build(env=None, include_all=False, node=None, pairs="default"):
    """sysfs 를 읽어 토폴로지 dict 를 만든다(JSON 으로 그대로 쓸 수 있다).
    pairs: "default"(GPU·NIC·NVMe 사이의 정해진 조합) | "all"(모든 장치 쌍) | "none"."""
    env = env or HostEnv()
    names = env.listdir(PCI_DEVICES)
    status = "ok" if names is not None else "missing"
    funcs, hbs, parent = {}, {}, {}
    for name in names or []:
        bdf = normalize_bdf(name)
        if not bdf:
            continue
        chain = _parse_path(env.realpath(f"{PCI_DEVICES}/{name}"))
        prev = None
        for item in chain:
            if item[0] == "hb":
                hid = hb_id(item[1], item[2])
                hbs.setdefault(hid, {"id": hid, "domain": item[1], "bus": item[2], "parent": prev})
                prev = hid
            else:
                parent.setdefault(item[1], prev)
                prev = item[1]
        if bdf not in parent:     # 경로를 못 읽은 기능
            parent[bdf] = None
        funcs[bdf] = _func_attrs(env, bdf)
    # 경로에만 나오고 목록에는 없는 기능(드물다)도 속성을 읽는다
    for bdf in list(parent):
        if bdf not in funcs:
            funcs[bdf] = _func_attrs(env, bdf)

    children = {}
    for bdf, p in parent.items():
        children.setdefault(p, []).append(bdf)

    def kind_of(bdf):
        a = funcs[bdf]
        return "bridge" if is_bridge(a["class"]) else device_kind(a["class"], a["vendor"])

    # 관심 장치와 그 조상만 남긴다(--all 이면 전부)
    keep = set()
    for bdf in funcs:
        k = kind_of(bdf)
        if include_all or (k not in (None, "bridge")):
            x = bdf
            while x is not None and x not in keep:
                keep.add(x)
                x = parent.get(x) if not x.startswith("hb:") else hbs[x]["parent"]

    bridges, devices, links = [], [], []
    for bdf in sorted((b for b in keep if not b.startswith("hb:")), key=bdf_key):
        a, p = funcs[bdf], parent.get(bdf)
        if kind_of(bdf) == "bridge":
            bridges.append({"id": bdf, "role": _role(bdf, parent, children, kind_of), "parent": p,
                            "numa": _numa_id(a["numa"]), "max_speed_gts": a["max_speed"],
                            "max_width": a["max_width"]})
        else:
            netdevs, rdma, block, ctrls = _refs(env, bdf)
            devices.append({"id": bdf, "kind": kind_of(bdf) or "other", "class": f"0x{a['class']:06x}" if a["class"] is not None else None,
                            "vendor": _hex4(a["vendor"]), "device": _hex4(a["device"]),
                            "numa": _numa_id(a["numa"]), "parent": p, "driver": a["driver"],
                            "physfn": a["physfn"], "link": None,
                            "netdevs": [f"netdev:{n}" for n in netdevs], "rdma_ports": [r["id"] for r in rdma],
                            "rdma": bool(rdma), "block_devices": block, "nvme_controllers": ctrls, "_rdma": rdma})
    # 링크: 위쪽이 PCI 브리지(루트 포트, 스위치 하향 포트, PCI 브리지)인 기능마다. 스위치 상향 포트와
    # 하향 포트 사이는 스위치 안쪽이라 링크로 두지 않는다. VF 는 PF 의 링크를 쓴다.
    roles = {b["id"]: b["role"] for b in bridges}
    by_link = {}
    for item in bridges + devices:
        bdf, p = item["id"], item["parent"]
        if item.get("physfn"):
            continue
        if p is None or p.startswith("hb:") or roles.get(p) == "switch_up":
            continue
        lid = link_id(bdf)
        by_link.setdefault(lid, {"id": lid, "upstream": p, "functions": []})["functions"].append(bdf)
    for lid, l in sorted(by_link.items(), key=lambda kv: bdf_key(kv[0][5:] + ".0")):
        first = funcs[l["functions"][0]]
        up = funcs.get(l["upstream"], {})
        speed, width, cap = link_capacity(up.get("max_speed"), up.get("max_width"), first["max_speed"], first["max_width"])
        l.update({"gen": pcie_gen(speed), "speed_gts": speed, "width": width, "cap_GBps": cap,
                  "ends": {"upstream": {"max_speed_gts": up.get("max_speed"), "max_width": up.get("max_width")},
                           "device": {"max_speed_gts": first["max_speed"], "max_width": first["max_width"]}},
                  "current": {"speed_gts": first["cur_speed"], "width": first["cur_width"]}})
        links.append(l)
    link_of = {f: l["id"] for l in links for f in l["functions"]}
    for d in devices:
        d["link"] = link_of.get(d["physfn"] or d["id"])
    for b in bridges:
        b["link"] = link_of.get(b["id"])

    netdevs = [{"id": n, "function": d["id"], **_net_speed(env, n.split(":", 1)[1])} for d in devices for n in d["netdevs"]]
    rdma_ports = [r for d in devices for r in d.pop("_rdma")]
    host_bridges = [dict(h) for h in sorted(hbs.values(), key=lambda h: (h["domain"], h["bus"]))
                    if h["id"] in keep or include_all]
    for h in host_bridges:
        # 호스트 브리지의 NUMA = 그 아래 기능들의 NUMA(하나로 정해질 때만)
        under = {funcs[b]["numa"] for b, p in parent.items() if p == h["id"] and funcs[b]["numa"] is not None}
        h["numa"] = _numa_id(under.pop()) if len(under) == 1 else None
    numa = read_numa(env)
    sockets = sorted({n["socket"] for n in numa if n["socket"]}, key=lambda s: int(s.split(":")[1]))
    topo = {
        "schema": SCHEMA,
        "node": node,
        "sources": {"sysfs": status},
        "sockets": [{"id": s, "numa": [n["id"] for n in numa if n["socket"] == s]} for s in sockets],
        "numa": numa,
        "host_bridges": host_bridges,
        "bridges": bridges,
        "devices": devices,
        "links": links,
        "netdevs": netdevs,
        "rdma_ports": rdma_ports,
    }
    topo["pairs"] = device_pairs(topo, pairs) if pairs != "none" else []
    return label_devices(topo)


def _role(bdf, parent, children, kind_of):
    """브리지 역할을 트리 모양으로 추론한다(설정 공간의 포트 종류는 root 권한이 있어야 읽힌다)."""
    p = parent.get(bdf)
    if p is None or p.startswith("hb:"):
        return "root_port"
    if kind_of(p) != "bridge":
        return "unknown"
    prole = _role(p, parent, children, kind_of)
    if prole == "switch_up":
        return "switch_down"
    kids = children.get(bdf, [])
    kid_bridges = [k for k in kids if kind_of(k) == "bridge"]
    if kids and len(kid_bridges) == len(kids):
        return "switch_up"      # 하향 포트(루트 포트·스위치 하향 포트) 아래에서 브리지만 거느린다
    if kids and not kid_bridges:
        return "pci_bridge"
    return "unknown"


def _numa_id(n):
    return f"numa:{n}" if n is not None else None


def _hex4(v):
    return f"0x{v:04x}" if v is not None else None


def path_to_host(topo, item_id):
    """장치·브리지에서 호스트 브리지까지 지나는 id 목록(자신 포함, 위로)."""
    parents = {x["id"]: x["parent"] for x in topo["bridges"] + topo["devices"]}
    parents.update({h["id"]: h["parent"] for h in topo["host_bridges"]})
    out, x = [], item_id
    while x is not None and x not in out:
        out.append(x)
        x = parents.get(x)
    return out


# --------------------------------------------------------------------------- 사람이 보는 이름

_NVME_NS = re.compile(r"^nvme(\d+)(?:c(\d+))?n\d+$")


def _nvme_controllers(d):
    """NVMe 기능의 커널 컨트롤러 이름들. 옛 기록(`nvme_controllers` 없음)은 블록 장치 이름으로 얻는다:
    다중 경로의 숨은 경로 `nvmeXcYnZ` 는 컨트롤러 Y, 아니면 `nvmeXnY` 의 X(다중 경로가 아닐 때 컨트롤러 번호)."""
    if d.get("nvme_controllers") is not None:
        return set(d["nvme_controllers"])
    ms = [m for m in map(_NVME_NS.match, d.get("block_devices") or []) if m]
    return {f"nvme{m.group(2) or m.group(1)}" for m in ms}


def device_labels(topo):
    """장치 id(BDF) → (이름, 출처). 이름은 표시에만 쓰고, 키와 열 이름은 BDF 그대로다.

    GPU: 모든 GPU 에 nvidia-smi 번호가 있으면 `GPU<번호>`(출처 `nvidia-smi`), 아니면 BDF 순서로 `GPU0`, `GPU1` …
    (출처 `bus_order`. nvidia-smi 번호도 보통 이 순서다). NVMe: 커널 컨트롤러 이름(`nvme0`, 출처 `kernel`).
    VF, 그 밖의 장치, 컨트롤러가 하나가 아닌 NVMe 는 넣지 않는다(표시는 BDF).
    이름이 없는 옛 기록도 같은 규칙으로 이름을 얻는다."""
    devs = [d for d in topo.get("devices") or [] if not d.get("physfn")]
    out = {}
    gpus = sorted((d for d in devs if d.get("kind") == "gpu"), key=lambda d: bdf_key(d["id"]))
    idx = [(d.get("gpu") or {}).get("index") for d in gpus]
    if gpus and all(isinstance(i, int) for i in idx) and len(set(idx)) == len(idx):
        out.update({d["id"]: (f"GPU{i}", "nvidia-smi") for d, i in zip(gpus, idx)})
    else:
        out.update({d["id"]: (f"GPU{n}", "bus_order") for n, d in enumerate(gpus)})
    for d in devs:
        if d.get("kind") == "nvme":
            ctrls = _nvme_controllers(d)
            if len(ctrls) == 1:
                out[d["id"]] = (ctrls.pop(), "kernel")
    return out


def device_names(topo):
    """장치 id(BDF) → 이름(device_labels 의 이름만). 이름이 없는 장치는 빠진다."""
    return {k: v[0] for k, v in device_labels(topo).items()}


def device_title(names, target):
    """화면 줄의 장치 이름: 이름이 있으면 "GPU0 31:00.0"(이름 + 도메인을 뺀 bus ID), 없으면 target 그대로."""
    return f"{names[target]} {target[5:]}" if target in names else target


def label_devices(topo):
    """device_labels 를 장치마다 `label`·`label_source` 로 적는다(이름이 없으면 null)."""
    labels = device_labels(topo)
    for d in topo.get("devices") or []:
        d["label"], d["label_source"] = labels.get(d["id"], (None, None))
    return topo


# --------------------------------------------------------------------------- 장치 쌍

DEFAULT_PAIRS = {("gpu", "gpu"), ("gpu", "nic"), ("gpu", "nvme"), ("nic", "nic"), ("nic", "nvme")}


def _units(topo):
    """브리지 → 셈 단위. PCIe 스위치는 상향 포트와 하향 포트들을 합쳐 하나로 센다(nvidia-smi 의 PIX 와 같은 뜻)."""
    roles = {b["id"]: b for b in topo["bridges"]}
    out = {}
    for bid, b in roles.items():
        out[bid] = b["parent"] if b["role"] == "switch_down" and b["parent"] in roles else bid
    return out


def relation(topo, a, b):
    """두 장치 사이의 PCIe 관계: SAME(같은 장치의 다른 기능) | PIX | PXB | PHB | NODE | SYS | None(모름).

    PIX: 브리지(스위치는 하나로 센다) 하나만 지난다 · PXB: 여러 브리지, 호스트 브리지는 지나지 않는다 ·
    PHB: 같은 호스트 브리지 · NODE: 같은 NUMA 노드의 다른 호스트 브리지 · SYS: NUMA 노드(소켓 간 링크)를 건넌다.
    """
    devs = {d["id"]: d for d in topo["devices"]}
    da, db = devs[a], devs[b]
    la, lb = da["link"], db["link"]
    if la is not None and la == lb:
        return "SAME"
    pa, pb = path_to_host(topo, a)[1:], path_to_host(topo, b)[1:]
    common = [x for x in pa if x in pb]
    if common:
        lca = common[0]
        if lca.startswith("hb:"):
            return "PHB"
        units = _units(topo)
        below_a = pa[:pa.index(lca)]
        below_b = pb[:pb.index(lca)]
        crossed = {units.get(x, x) for x in below_a + below_b + [lca] if not x.startswith("hb:")}
        return "PIX" if len(crossed) == 1 else "PXB"
    if da["numa"] is None or db["numa"] is None:
        return None
    return "NODE" if da["numa"] == db["numa"] else "SYS"


def _links_to_host(topo, item_id):
    links = {x["id"]: x.get("link") for x in topo["bridges"] + topo["devices"]}
    return [links[x] for x in path_to_host(topo, item_id) if links.get(x)]


def device_pairs(topo, mode="default"):
    """장치 쌍 목록. VF 는 PF 와 경로가 같아 빼고, 같은 장치의 기능 쌍도 뺀다(관계가 늘 SAME 이다)."""
    sock = {n["id"]: n["socket"] for n in topo["numa"]}
    devs = [d for d in topo["devices"] if not d["physfn"]]
    out = []
    for i, a in enumerate(devs):
        for b in devs[i + 1:]:
            if a["link"] is not None and a["link"] == b["link"]:
                continue
            kinds = tuple(sorted((a["kind"], b["kind"])))
            if mode == "default" and kinds not in DEFAULT_PAIRS:
                continue
            same_numa = None if a["numa"] is None or b["numa"] is None else a["numa"] == b["numa"]
            sa, sb = sock.get(a["numa"]), sock.get(b["numa"])
            shared = [l for l in _links_to_host(topo, a["id"]) if l in _links_to_host(topo, b["id"])]
            out.append({"a": a["id"], "b": b["id"], "kinds": [a["kind"], b["kind"]],
                        "pcie": relation(topo, a["id"], b["id"]), "same_numa": same_numa,
                        "cross_socket": None if sa is None or sb is None else sa != sb,
                        "shared_links": shared})
    return out
