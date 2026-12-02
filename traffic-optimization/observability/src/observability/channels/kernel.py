# Copyright 2026 ACRYL Inc. and the JONATHAN GPUBASE Fabric contributors
# SPDX-License-Identifier: MPL-2.0
#
# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""제조사 중립 커널 신호(root 불필요). 묶음 셋:

kernel (매 틱)
  - PSI /proc/pressure/{cpu,memory,io} 의 some·full total(µs 누적) → 창 동안 멈춘 시간 비율(%)
    = Δtotal_µs / 경과_µs × 100. 노드 전체 값이다.
  - /proc/vmstat 의 NUMA·이주 카운터(노드 전체, 초당).
  - /sys/devices/system/node/node<N>/numastat(그 노드 기준, 초당). numa_miss·other_node 가 원격 할당 쪽이다.
irq (상시 30 s, 프로파일 1 s)
  - 장치 MSI 인터럽트별 /sys/kernel/irq/<n>/per_cpu_count(CPU별 누적 횟수)를 처리 CPU 의 NUMA 로 합한 초당
    횟수. 누적값의 차분이라 읽기 사이의 인터럽트를 빠뜨리지 않는다. 처리한 CPU 의 위치이지 장치의 메모리
    접근 위치가 아니고, 인터럽트 묶음 처리 때문에 트래픽 양과 비례하지 않는다. 다른 장치와 같이 쓰는
    IRQ 는 넣지 않는다(소유 장치는 모든 PCI 장치의 msi_irqs 로 찾는다).
pcie_health (상시 30 s, 프로파일 5 s)
  - 링크의 현재 속도·폭(상태값)과 width_degraded(현재 폭 < 양 끝 최대 폭의 최소). 속도 하락은 GPU 유휴
    절전에서도 정상이라 저하로 보지 않는다.
  - AER aer_dev_{correctable,nonfatal,fatal} 의 TOTAL_ERR_* 증가량. 하위 항목은 중복이라 읽지 않는다.
"""
import re

from ..topology import PCI_DEVICES, parse_gts
from ..topology_enrich import parse_cpulist
from .base import Availability, Channel, Field, Snapshot

PSI_RES = ("cpu", "memory", "io")
VMSTAT = ("numa_hit", "numa_miss", "numa_foreign", "numa_local", "numa_other", "pgmigrate_success",
          "numa_pages_migrated")
NUMASTAT = ("numa_hit", "numa_miss", "numa_foreign", "local_node", "other_node")
AER = (("correctable", "TOTAL_ERR_COR"), ("nonfatal", "TOTAL_ERR_NONFATAL"), ("fatal", "TOTAL_ERR_FATAL"))
NODE_DIR = "/sys/devices/system/node"


def parse_psi(text):
    """→ {"some": total_us, "full": total_us}."""
    out = {}
    for line in (text or "").splitlines():
        m = re.match(r"^(some|full)\b.*\btotal=(\d+)", line)
        if m:
            out[m.group(1)] = int(m.group(2))
    return out


def parse_kv(text):
    out = {}
    for line in (text or "").splitlines():
        p = line.split()
        if len(p) >= 2 and p[-1].lstrip("-").isdigit():
            out[p[0]] = int(p[-1])
    return out


class KernelChannel(Channel):
    name = "kernel"

    def __init__(self):
        self.psi, self.vm, self.numa = [], [], []
        self.irqs = []          # (irq 번호, 장치 id)
        self.cpu_numa = {}
        self.links = []         # (링크 id, 첫 기능, 링크 최대 폭)
        self.aer = []           # 기능 id

    def groups(self, mode):
        return {"kernel": 10, "irq": 30000 if mode == "always" else 1000,
                "pcie_health": 30000 if mode == "always" else 5000}

    def probe(self, env, topo, mode):
        fields, avail = [], []
        # PSI
        for res in PSI_RES:
            st, text = env.read_status(f"/proc/pressure/{res}")
            kinds = parse_psi(text) if st == "ok" else {}
            for k in sorted(kinds):
                self.psi.append(res)
                fields.append(Field(self.name, "kernel", "node", f"psi_{res}_{k}", "pct", "ratio", (f"psi:{res}:{k}",),
                                    scale=100 / 1e6, source=f"/proc/pressure/{res} {k} total", verified="documented"))
            avail.append(Availability(self.name, "node", "ok" if kinds else ("denied" if st == "denied" else "unsupported"),
                                      "" if kinds else f"/proc/pressure/{res}: {st}", metric=f"psi_{res}"))
        self.psi = sorted(set(self.psi))
        # vmstat
        vm = parse_kv(env.read("/proc/vmstat"))
        for k in VMSTAT:
            if k in vm:
                self.vm.append(k)
                fields.append(Field(self.name, "kernel", "node", k, "per_s", "rate", (f"vm:{k}",),
                                    source=f"/proc/vmstat {k}", verified="documented"))
        # 노드별 numastat
        for n in topo["numa"]:
            ns = parse_kv(env.read(f"{NODE_DIR}/node{n['node']}/numastat"))
            keys = [k for k in NUMASTAT if k in ns]
            if keys:
                self.numa.append(n["node"])
            for k in keys:
                fields.append(Field(self.name, "kernel", n["id"], k, "per_s", "rate", (f"numa:{n['node']}:{k}",),
                                    source=f"node{n['node']}/numastat {k}", verified="documented"))
            for c in parse_cpulist(n["cpus"]):
                self.cpu_numa[c] = n["id"]
        # 장치 IRQ: 모든 PCI 장치의 msi_irqs 로 소유를 찾는다
        owners = {}
        for name in env.listdir(PCI_DEVICES) or []:
            for irq in env.listdir(f"{PCI_DEVICES}/{name}/msi_irqs") or []:
                owners.setdefault(irq, set()).add(name.lower())
        numa_ids = sorted({x for x in self.cpu_numa.values()})
        for d in topo["devices"]:
            irqs = env.listdir(f"{PCI_DEVICES}/{d['id']}/msi_irqs")
            if not irqs:
                continue
            own = [i for i in irqs if len(owners.get(i, ())) == 1 and env.exists(f"/sys/kernel/irq/{i}/per_cpu_count")]
            if not own or not numa_ids:
                avail.append(Availability(self.name, d["id"], "unsupported",
                                          "IRQ 별 CPU 횟수를 읽을 수 없거나 모두 다른 장치와 같이 쓴다", metric="irq"))
                continue
            self.irqs += [(i, d["id"]) for i in own]
            for nid in numa_ids:
                fields.append(Field(self.name, "irq", d["id"], f"irq_{nid.replace(':', '')}", "per_s", "rate",
                                    tuple(f"irq:{i}:{nid}" for i in own), dims={"numa": nid, "irqs": len(own),
                                    "shared_skipped": len(irqs) - len(own)},
                                    source="/sys/kernel/irq/<n>/per_cpu_count", verified="documented",
                                    topo_ref=d["link"]))
            avail.append(Availability(self.name, d["id"], "ok", metric="irq"))
        # 링크 상태와 AER
        for l in topo["links"]:
            first = l["functions"][0]
            if env.read(f"{PCI_DEVICES}/{first}/current_link_width") is None:
                continue
            self.links.append((l["id"], first, l["width"]))
            fields.append(Field(self.name, "pcie_health", l["id"], "link_speed", "gts", "state", (f"lk:{l['id']}:speed",),
                                calc="state", source="current_link_speed", verified="measured", topo_ref=l["id"]))
            fields.append(Field(self.name, "pcie_health", l["id"], "link_width", "lanes", "state", (f"lk:{l['id']}:width",),
                                calc="state", source="current_link_width", verified="measured", topo_ref=l["id"]))
            if l["width"]:
                fields.append(Field(self.name, "pcie_health", l["id"], "width_degraded", "flag", "state",
                                    (f"lk:{l['id']}:degraded",), calc="state", source="current < 양 끝 최대 폭",
                                    verified="measured", topo_ref=l["id"]))
        for d in topo["devices"]:
            if env.read(f"{PCI_DEVICES}/{d['id']}/aer_dev_correctable") is None:
                continue
            self.aer.append(d["id"])
            for kind, _ in AER:
                fields.append(Field(self.name, "pcie_health", d["id"], f"aer_{kind}", "count", "increment",
                                    (f"aer:{d['id']}:{kind}",), calc="increment", source=f"aer_dev_{kind} TOTAL",
                                    verified="documented", topo_ref=d["link"]))
        return fields, avail

    def read(self, env, group, clock):
        t0 = clock.now()
        values, fail = {}, {}
        if group == "kernel":
            for res in self.psi:
                for k, v in parse_psi(env.read(f"/proc/pressure/{res}")).items():
                    values[f"psi:{res}:{k}"] = v
            vm = parse_kv(env.read("/proc/vmstat"))
            for k in self.vm:
                if k in vm:
                    values[f"vm:{k}"] = vm[k]
            for n in self.numa:
                for k, v in parse_kv(env.read(f"{NODE_DIR}/node{n}/numastat")).items():
                    values[f"numa:{n}:{k}"] = v
        elif group == "irq":
            for irq, dev in self.irqs:
                text = env.read(f"/sys/kernel/irq/{irq}/per_cpu_count")
                if text is None:
                    fail[dev] = "error"
                    continue
                sums = {}
                for cpu, c in enumerate(text.split(",")):
                    nid = self.cpu_numa.get(cpu)
                    if nid and c.strip().isdigit():
                        sums[nid] = sums.get(nid, 0) + int(c)
                for nid in set(self.cpu_numa.values()):
                    values[f"irq:{irq}:{nid}"] = sums.get(nid, 0)
        elif group == "pcie_health":
            for lid, first, width in self.links:
                base = f"{PCI_DEVICES}/{first}"
                speed, cur = parse_gts(env.read(f"{base}/current_link_speed")), env.read_int(f"{base}/current_link_width")
                if speed is None or cur is None:
                    fail[lid] = "error"
                    continue
                values[f"lk:{lid}:speed"], values[f"lk:{lid}:width"] = speed, cur
                if width:
                    values[f"lk:{lid}:degraded"] = int(cur < width)
            for dev in self.aer:
                for kind, total in AER:
                    v = parse_kv(env.read(f"{PCI_DEVICES}/{dev}/aer_dev_{kind}")).get(total)
                    if v is None:
                        fail[dev] = "error"
                    else:
                        values[f"aer:{dev}:{kind}"] = v
        return Snapshot(t0, clock.now(), values, fail)
