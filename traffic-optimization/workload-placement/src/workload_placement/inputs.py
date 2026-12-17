# Copyright 2026 ACRYL Inc. and the JONATHAN GPUBASE Fabric contributors
# SPDX-License-Identifier: MPL-2.0
#
# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""입력 파일 읽기와 노드 모형.

형식의 정본은 observability 컴포넌트의 docs/FORMATS.md(v1alpha1)다. 여기서는 스키마 문자열을 확인하고
배치에 필요한 것만 꺼낸다: NUMA 노드(CPU 목록, 메모리), 소켓, GPU(번호, NUMA), NVMe, RDMA 포트(회선 속도),
장치 쌍이 함께 지나는 PCIe 링크.
"""
import json
import re
from dataclasses import dataclass, field, replace

SCHEMAS = {
    "topology": "gpubase-fabric.topology/v1alpha1",
    "prediction": "gpubase-fabric.contention-prediction/v1alpha1",
    "state": "gpubase-fabric.placement-state/v1alpha1",
    "plan": "gpubase-fabric.placement-plan/v1alpha1",
}


class InputError(ValueError):
    """입력 파일이 없거나, 형식이 다르거나, 필요한 값이 없다."""


def _reject(x):
    raise InputError(f"JSON 에 유한하지 않은 수 {x}")


def load(path, kind):
    """path 의 JSON 을 읽고 kind 의 스키마인지 확인한다."""
    try:
        with open(path, encoding="utf-8") as f:
            doc = json.load(f, parse_constant=_reject)
    except OSError as e:
        raise InputError(f"{path}: {e.strerror or e}") from e
    except json.JSONDecodeError as e:
        raise InputError(f"{path}: JSON 이 아니다({e.msg}, {e.lineno}행)") from e
    got = doc.get("schema") if isinstance(doc, dict) else None
    if got != SCHEMAS[kind]:
        raise InputError(f"{path}: {kind} 형식이 아니다(기대 {SCHEMAS[kind]}, 받음 {got})")
    return doc


def parse_cpulist(text):
    """'0-3,8,10-11' → frozenset. 빈 문자열은 빈 집합."""
    out = set()
    for part in (text or "").split(","):
        part = part.strip()
        if not part:
            continue
        a, _, b = part.partition("-")
        try:
            lo, hi = int(a), int(b or a)
        except ValueError as e:
            raise InputError(f"CPU 목록을 읽지 못함: {text!r}") from e
        if hi < lo:
            raise InputError(f"CPU 목록 구간이 거꾸로다: {part!r}")
        out.update(range(lo, hi + 1))
    return frozenset(out)


def format_cpulist(cpus):
    """정수 모음 → '0-3,8' (연속 구간을 묶는다)."""
    xs = sorted(cpus)
    parts = []
    i = 0
    while i < len(xs):
        j = i
        while j + 1 < len(xs) and xs[j + 1] == xs[j] + 1:
            j += 1
        parts.append(str(xs[i]) if i == j else f"{xs[i]}-{xs[j]}")
        i = j + 1
    return ",".join(parts)


@dataclass(frozen=True)
class Numa:
    id: str            # "numa:0"
    node: int          # 0 (numactl 번호)
    socket: str        # "socket:0"
    cpus: frozenset
    mem_gib: float | None
    smt: tuple | None = None   # 하이퍼스레드 짝 묶음("0,64" …), 토폴로지에 없으면 None


@dataclass(frozen=True)
class Gpu:
    bdf: str
    index: int | None  # CUDA_VISIBLE_DEVICES 번호(nvidia-smi 순서), 모르면 None
    numa: str | None
    link_GBps: float | None
    name: str = ""
    label: str = ""     # 사람이 보는 이름(GPU0). 토폴로지의 label, 없으면 nvidia-smi 번호나 BDF 순서


@dataclass(frozen=True)
class Nvme:
    bdf: str
    numa: str | None
    link_GBps: float | None
    block: tuple = ()
    label: str = ""     # 사람이 보는 이름(nvme0, 토폴로지의 label)


@dataclass(frozen=True)
class Port:
    netdev: str        # "netdev:ens9f0np0"
    rdma: str          # "rdma:mlx5_0/1"
    device: str        # "mlx5_0"
    function: str      # BDF
    numa: str | None
    line_GBps: float | None   # 협상 속도(방향당). None 이면 링크가 내려갔거나 모름


@dataclass
class Node:
    """topology.json 에서 배치에 필요한 것만."""
    name: str
    numa: dict = field(default_factory=dict)      # id → Numa
    gpus: dict = field(default_factory=dict)      # BDF → Gpu
    nvmes: dict = field(default_factory=dict)     # BDF → Nvme
    ports: dict = field(default_factory=dict)     # netdev id → Port
    shared: dict = field(default_factory=dict)    # frozenset({BDF, BDF}) → [(링크 id, cap_GBps)]
    notes: list = field(default_factory=list)

    def sockets(self):
        return sorted({n.socket for n in self.numa.values()})

    def socket_of(self, numa_id):
        n = self.numa.get(numa_id)
        return n.socket if n else None

    def numa_of_cpus(self, cpus):
        """CPU 모음이 걸친 NUMA 노드 id 들(정렬)."""
        return sorted(n.id for n in self.numa.values() if n.cpus & set(cpus))

    def gpu_name(self, bdf):
        g = self.gpus.get(bdf)
        return g.label if g and g.label else f"GPU {bdf}"

    def nvme_name(self, bdf):
        n = self.nvmes.get(bdf)
        return n.label if n and n.label else f"NVMe {bdf}"

    def gpu_ref(self, ref):
        """입력의 GPU 지정(BDF 또는 이름 GPU0, 대소문자 무관) → BDF. 없으면 None."""
        ref = str(ref)
        if ref in self.gpus:
            return ref
        return next((b for b, g in self.gpus.items() if g.label and g.label.lower() == ref.lower()), None)

    def numa_by_node(self, node):
        return next((n for n in self.numa.values() if n.node == node), None)


def _gib(b):
    return None if b in (None, 0) else b / 2 ** 30


_NVME_NS = re.compile(r"^nvme(\d+)(?:c(\d+))?n\d+$")


def _nvme_label(d):
    """NVMe 이름: 토폴로지의 label, 없으면(옛 토폴로지) 컨트롤러 이름이 하나로 정해질 때만(관측 툴과 같은 규칙)."""
    if d.get("label"):
        return d["label"]
    ctrls = d.get("nvme_controllers")
    if ctrls is None:
        ctrls = [f"nvme{m.group(2) or m.group(1)}" for m in map(_NVME_NS.match, d.get("block_devices") or []) if m]
    return ctrls[0] if len(set(ctrls)) == 1 else ""


def node_from_topology(topo):
    """topology.json(dict) → Node."""
    name = topo.get("node") or ""
    node = Node(name)
    for n in topo.get("numa") or []:
        cpus = parse_cpulist(n.get("cpus") or "")
        node.numa[n["id"]] = Numa(n["id"], int(n.get("node", len(node.numa))), n.get("socket") or n["id"].replace("numa", "socket"),
                                  cpus, _gib(n.get("mem_bytes")), tuple(n["smt"]) if n.get("smt") else None)
    if not node.numa:
        raise InputError("토폴로지에 NUMA 노드가 없다")
    only = next(iter(node.numa)) if len(node.numa) == 1 else None
    links = {ln["id"]: ln.get("cap_GBps") for ln in topo.get("links") or []}
    for d in topo.get("devices") or []:
        numa = d.get("numa") or only
        cap = links.get(d.get("link"))
        if d.get("kind") == "gpu":
            g = d.get("gpu") or {}
            node.gpus[d["id"]] = Gpu(d["id"], g.get("index"), numa, cap, g.get("name") or d.get("name") or "",
                                     d.get("label") or "")
        elif d.get("kind") == "nvme":
            node.nvmes[d["id"]] = Nvme(d["id"], numa, cap, tuple(d.get("block_devices") or ()), _nvme_label(d))
    if any(not g.label for g in node.gpus.values()):     # 이름이 없는 옛 토폴로지: 관측 툴과 같은 규칙
        bdfs = sorted(node.gpus)
        idx = [node.gpus[b].index for b in bdfs]
        by_index = all(i is not None for i in idx) and len(set(idx)) == len(idx)
        for n, b in enumerate(bdfs):
            if not node.gpus[b].label:
                node.gpus[b] = replace(node.gpus[b], label=f"GPU{idx[n] if by_index else n}")
    dev_numa = {d["id"]: (d.get("numa") or only) for d in topo.get("devices") or []}
    line = {nd["id"]: nd.get("line_GBps") for nd in topo.get("netdevs") or []}
    for p in topo.get("rdma_ports") or []:
        nd = p.get("netdev")
        if not nd:
            node.notes.append(f"RDMA 포트 {p.get('id')} 의 netdev 를 모름 → 후보에서 뺌")
            continue
        node.ports[nd] = Port(nd, p["id"], p.get("device") or "", p.get("function") or "",
                              dev_numa.get(p.get("function")), line.get(nd))
    for pr in topo.get("pairs") or []:
        if pr.get("shared_links"):
            node.shared[frozenset((pr["a"], pr["b"]))] = [(x, links.get(x)) for x in pr["shared_links"]]
    if any(g.index is None for g in node.gpus.values()):
        node.notes.append("GPU 번호(nvidia-smi 순서)를 모르는 GPU 가 있다 → CUDA_VISIBLE_DEVICES 대신 BDF 를 적는다")
    return node
