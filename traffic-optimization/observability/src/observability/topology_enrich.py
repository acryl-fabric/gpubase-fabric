# Copyright 2026 ACRYL Inc. and the JONATHAN GPUBASE Fabric contributors
# SPDX-License-Identifier: MPL-2.0
#
# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""토폴로지에 덧붙이는 정보. 모두 선택이고, 출처마다 상태(topo["sources"])를 남긴다.

- lspci: 장치 이름
- nvidia-smi: GPU 번호와 이름, 활성 NVLink 수, `topo -m` 관계(우리 관계와 나란히 두는 교차 확인)
- /proc/irq: 장치 인터럽트가 어느 CPU(NUMA)에서 처리되도록 설정됐는지

tools=False(`topo --no-tools`)면 외부 명령을 부르지 않는다. sysfs 로 만든 구조와 참조는 그대로다.
상태 코드: ok | disabled | unsupported | missing(명령 없음) | denied | timeout | error.
"""
import re
import shlex

from .topology import PCI_DEVICES, label_devices, normalize_bdf

TIMEOUT = 5.0
_ANSI = re.compile(r"\x1b\[[0-9;]*m")


def enrich(topo, env, tools=True):
    src = topo["sources"]
    if tools:
        _names(topo, env, src)
        _gpus(topo, env, src)
        label_devices(topo)       # nvidia-smi 번호가 생겼으면 GPU 이름을 그것으로
    else:
        for k in ("lspci", "nvidia_smi", "nvlink", "nvidia_smi_topo"):
            src[k] = "disabled"
    _irq_affinity(topo, env, src)
    return topo


def _status(result):
    return "ok" if result.status == "ok" else result.status


# --------------------------------------------------------------------------- lspci

def parse_lspci_mm(text):
    """`lspci -D -mm` → {bdf: ("제조사 장치", "장치")}."""
    out = {}
    for line in text.splitlines():
        try:
            f = shlex.split(line)
        except ValueError:
            continue
        if len(f) < 4:
            continue
        bdf = normalize_bdf(f[0])
        if bdf:
            out[bdf] = (f"{f[2]} {f[3]}".strip(), f[3])
    return out


def _names(topo, env, src):
    r = env.run(["lspci", "-D", "-mm"], TIMEOUT)
    src["lspci"] = _status(r)
    names = parse_lspci_mm(r.stdout) if r.status == "ok" else {}
    for item in topo["devices"] + topo["bridges"]:
        item["name"], item["model"] = names.get(item["id"], (None, None))


# --------------------------------------------------------------------------- nvidia-smi

def parse_gpu_query(text):
    """`nvidia-smi --query-gpu=index,pci.bus_id,name --format=csv,noheader` → {bdf: (번호, 이름)}."""
    out = {}
    for line in text.splitlines():
        p = [x.strip() for x in line.split(",", 2)]
        if len(p) == 3 and p[0].isdigit():
            bdf = normalize_bdf(p[1])
            if bdf:
                out[bdf] = (int(p[0]), p[2])
    return out


def parse_nvlink_status(text):
    """`nvidia-smi nvlink -s` → {GPU 번호: 활성 링크 수}.
    활성 링크가 없는 GPU 는 "all links are inActive" 한 줄만 나온다(개발 노드 실측)."""
    active, gpu = {}, None
    for line in text.splitlines():
        m = re.match(r"GPU (\d+):", line)
        if m:
            gpu = int(m.group(1))
            active[gpu] = 0
        elif gpu is not None and re.search(r"Link \d+:\s*[\d.]+\s*GB/s", line):
            active[gpu] += 1
    return active


def parse_topo_m(text):
    """`nvidia-smi topo -m` → ({(라벨, 라벨): 관계}, {NIC 라벨: RDMA 장치 이름}).

    머리줄은 "CPU Affinity" 앞까지가 라벨이다(GPU0, NIC0 … 옛 버전은 mlx5_0 처럼 장치 이름).
    머리줄의 밑줄 같은 터미널 제어 문자는 지운다. 표는 빈 줄에서 끝난다.
    """
    rel, nic, labels, in_table = {}, {}, None, False
    for raw in text.splitlines():
        line = _ANSI.sub("", raw).rstrip()
        tok = line.split()
        m = re.match(r"^\s*(NIC\d+):\s*(\S+)\s*$", line)
        if m:
            nic[m.group(1)] = m.group(2)
            continue
        if labels is None:
            if "CPU" in tok and "Affinity" in line:
                labels = tok[:tok.index("CPU")]
                in_table = True
            continue
        if in_table:
            if not tok:
                in_table = False
            elif tok[0] in labels:
                for lab, val in zip(labels, tok[1:1 + len(labels)]):
                    if lab != tok[0] and val != "X":
                        rel[(tok[0], lab)] = val
    for lab in labels or []:
        if not re.match(r"^(GPU|NIC)\d+$", lab):
            nic.setdefault(lab, lab)      # 옛 형식: 라벨이 곧 RDMA 장치 이름
    return rel, nic


def _gpus(topo, env, src):
    gpus = [d for d in topo["devices"] if d["kind"] == "gpu"]
    for d in gpus:
        d["gpu"] = None
    if not gpus:
        for k in ("nvidia_smi", "nvlink", "nvidia_smi_topo"):
            src[k] = "unsupported"
        return
    r = env.run(["nvidia-smi", "--query-gpu=index,pci.bus_id,name", "--format=csv,noheader"], TIMEOUT)
    src["nvidia_smi"] = _status(r)
    if r.status != "ok":
        src["nvlink"] = src["nvidia_smi_topo"] = "disabled"
        return
    q = parse_gpu_query(r.stdout)
    index_bdf = {}
    for d in gpus:
        if d["id"] in q:
            idx, name = q[d["id"]]
            d["gpu"] = {"index": idx, "name": name, "nvlink_active": None}
            index_bdf[idx] = d["id"]

    r = env.run(["nvidia-smi", "nvlink", "-s"], TIMEOUT)
    src["nvlink"] = _status(r)
    if r.status == "ok":
        active = parse_nvlink_status(r.stdout)
        for d in gpus:
            if d["gpu"] is not None:
                d["gpu"]["nvlink_active"] = active.get(d["gpu"]["index"])

    r = env.run(["nvidia-smi", "topo", "-m"], TIMEOUT)
    src["nvidia_smi_topo"] = _status(r)
    if r.status != "ok":
        return
    rel, nic = parse_topo_m(r.stdout)
    rdma_fn = {p["device"]: p["function"] for p in topo["rdma_ports"]}
    label_bdf = {f"GPU{i}": b for i, b in index_bdf.items()}
    label_bdf.update({lab: rdma_fn[dev] for lab, dev in nic.items() if dev in rdma_fn})
    by_pair = {}
    for (la, lb), v in rel.items():
        if la in label_bdf and lb in label_bdf:
            by_pair[frozenset((label_bdf[la], label_bdf[lb]))] = v
    for p in topo["pairs"]:
        p["nvidia_smi"] = by_pair.get(frozenset((p["a"], p["b"])))


# --------------------------------------------------------------------------- 인터럽트 처리 CPU

def parse_cpulist(text):
    cpus = set()
    for part in (text or "").split(","):
        part = part.strip()
        if not part:
            continue
        a, _, b = part.partition("-")
        if a.isdigit() and (not b or b.isdigit()):
            cpus.update(range(int(a), int(b or a) + 1))
    return cpus


def _irq_affinity(topo, env, src):
    cpu_numa = {}
    for n in topo["numa"]:
        for c in parse_cpulist(n["cpus"]):
            cpu_numa[c] = n["id"]
    statuses = set()
    for d in topo["devices"]:
        irqs = env.listdir(f"{PCI_DEVICES}/{d['id']}/msi_irqs")
        if not irqs:
            d["irq"] = None
            continue
        by_numa, remote, unknown = {}, 0, 0
        for n in irqs:
            st, text = env.read_status(f"/proc/irq/{n}/effective_affinity_list")
            statuses.add(st)
            numas = {cpu_numa.get(c) for c in parse_cpulist(text)} - {None} if st == "ok" else set()
            if not numas:
                unknown += 1
                continue
            for x in numas:
                by_numa[x] = by_numa.get(x, 0) + 1
            if d["numa"] is not None and d["numa"] not in numas:
                remote += 1
        d["irq"] = {"count": len(irqs), "by_numa": dict(sorted(by_numa.items())), "unknown": unknown,
                    "remote": remote if d["numa"] is not None else None}
    if not statuses:
        src["irq_affinity"] = "unsupported"
    elif statuses == {"ok"}:
        src["irq_affinity"] = "ok"
    else:
        src["irq_affinity"] = next(s for s in ("denied", "error", "missing") if s in statuses)
