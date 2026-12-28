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
cpu (매 틱)
  - /proc/stat 의 CPU별 시간(USER_HZ 틱 누적)을 소켓(topology numa 의 socket, 없으면 NUMA 노드)별로 합한 코어
    수(1 = 코어 하나를 다 씀). cpu_busy = user + nice + system + irq + softirq(steal 은 빼고, guest 는 user 에
    이미 들어 있다), 그리고 cpu_user(user + nice)·cpu_system·cpu_irq·cpu_softirq·cpu_iowait. cpu_irq 는 커널이
    하드웨어 인터럽트 시간을 따로 셀 때만 둔다(부팅 뒤 irq 칸이 모두 0 이면 빼고 이유를 남긴다). 노드의 모든
    프로세스와 커널을 합한 값이라 작업별이 아니다(작업별은 task 채널). softirq 는 네트워크·블록 완료 처리,
    iowait 는 I/O 를 기다리며 쉰 시간이다(사용이 아니다). 열의 dims.limit 은 그 소켓의 CPU 수다.
  - 틱 기반 집계라 0.1 s 창에서는 거칠다(USER_HZ 100 이면 CPU 하나에 창마다 10틱). iowait 는 커널이 되돌리는
    일이 있어(proc(5)) 소켓 합이 줄면 앞 값을 유지한다. 처음 본 CPU 가 빠지면(오프라인) 그 소켓은 빈 값이다.
cpu_each (매 틱)
  - /proc/stat 의 CPU 하나하나의 busy(user + nice + system + irq + softirq) 코어 수(0~1). 대상 `cpu:<번호>`,
    dims.socket 은 그 CPU 의 소켓. 작업의 CPU 집합이 얼마나 바빴는지를 나중에 그 집합만 골라 보려고 둔다(② 경합
    분석). CPU 가 많으면 열도 많다(128 CPU 면 128 열).
cpufreq (1 s)
  - 소켓마다 CPU 클럭의 평균(MHz). /proc/cpuinfo 의 cpu MHz 를 한 번에 읽고, 그 줄이 없으면(x86 밖)
    /sys/devices/system/cpu/cpu<N>/cpufreq/scaling_cur_freq(kHz)를 CPU 마다 읽는다. x86 에서 scaling_cur_freq 는
    CPU 하나에 약 20 ms 걸려(커널이 잠깐 쉬었다 잰다, CPU 128 개면 2.6 s) 1 s 주기를 지키지 못한다. 같은 소켓에서
    여러 코어가 바쁘면 터보 여유가 줄어 한 스레드의 클럭이 낮아진다(소켓 단위 간섭의 단서). dims.limit 은
    cpuinfo_max_freq 의 최댓값. 커널이 낸 추정값이다.
numamem (1 s)
  - /sys/devices/system/node/node<N>/meminfo 의 MemFree·MemUsed·FilePages(GiB). NUMA 노드마다 남은 메모리가
    모자라면 그 노드에 묶인 작업이 메모리 부족으로 죽는다(numactl --membind). dims.limit 은 MemTotal.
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
import os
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
# /proc/stat cpuN 칸(0부터): 0 user 1 nice 2 system 3 idle 4 iowait 5 irq 6 softirq 7 steal
CPU_STATES = (("cpu_busy", (0, 1, 2, 5, 6)), ("cpu_user", (0, 1)), ("cpu_system", (2,)), ("cpu_irq", (5,)),
              ("cpu_softirq", (6,)), ("cpu_iowait", (4,)))


def parse_proc_stat(text):
    """/proc/stat → {CPU 번호: [틱, …]} (cpu 합계 줄은 뺀다)."""
    out = {}
    for line in (text or "").splitlines():
        m = re.match(r"^cpu(\d+)\s+(.*)$", line)
        if m:
            out[int(m.group(1))] = [int(x) for x in m.group(2).split()]
    return out


def user_hz():
    try:
        return os.sysconf("SC_CLK_TCK") or 100
    except (ValueError, OSError, AttributeError):
        return 100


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


def parse_meminfo(text):
    """노드 meminfo("Node 0 MemFree:  123 kB") → {이름: kB}."""
    out = {}
    for line in (text or "").splitlines():
        m = re.match(r"^Node\s+\d+\s+(\w+):\s+(\d+)", line)
        if m:
            out[m.group(1)] = int(m.group(2))
    return out


def parse_cpuinfo_mhz(text):
    """/proc/cpuinfo → {CPU 번호: cpu MHz}. cpu MHz 줄이 없는 CPU 는 빠진다."""
    out, cpu = {}, None
    for line in (text or "").splitlines():
        key, _, val = line.partition(":")
        key = key.strip()
        try:
            if key == "processor":
                cpu = int(val)
            elif key == "cpu MHz" and cpu is not None:
                out[cpu] = float(val)
        except ValueError:
            continue
    return out


class KernelChannel(Channel):
    name = "kernel"

    def __init__(self):
        self.psi, self.vm, self.numa = [], [], []
        self.irqs = []          # (irq 번호, 장치 id)
        self.cpu_numa = {}
        self.links = []         # (링크 id, 첫 기능, 링크 최대 폭)
        self.aer = []           # 기능 id
        self.cpu_groups = {}    # 소켓(또는 NUMA) id → [CPU 번호]
        self._iowait = {}       # 소켓 → 마지막 iowait 합(줄지 않게)
        self.cpu_states = CPU_STATES
        self.cpu_each = []      # CPU 번호(cpu_each 묶음)
        self.freq_groups = {}   # 소켓 → [클럭을 읽을 수 있는 CPU]
        self.freq_src = {}      # 소켓 → "cpuinfo" | "sysfs"
        self.mem_nodes = []     # meminfo 를 읽을 수 있는 NUMA 노드 번호

    def groups(self, mode):
        return {"kernel": 10, "cpu": 10, "cpu_each": 10, "cpufreq": 1000, "numamem": 1000,
                "irq": 30000 if mode == "always" else 1000,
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
        # 소켓별 CPU 시간
        st, text = env.read_status("/proc/stat")
        per_cpu = parse_proc_stat(text) if st == "ok" else {}
        for n in topo["numa"]:
            cpus = [c for c in parse_cpulist(n["cpus"]) if c in per_cpu] if n.get("cpus") else []
            if cpus:
                self.cpu_groups.setdefault(n.get("socket") or n["id"], []).extend(cpus)
        hz = user_hz()
        if self.cpu_groups and not any(len(v) > 5 and v[5] for v in per_cpu.values()):
            self.cpu_states = tuple(x for x in CPU_STATES if x[0] != "cpu_irq")      # 부팅 뒤 irq 가 0 이면 세지 않는 커널
            avail.append(Availability(self.name, "node", "unsupported", "커널이 하드웨어 인터럽트 시간을 따로 세지 않는다"
                                      "(CONFIG_IRQ_TIME_ACCOUNTING 꺼짐 등): 끼어든 쪽의 시간에 들어간다", metric="cpu_irq"))
        for target, cpus in sorted(self.cpu_groups.items(), key=lambda kv: (len(kv[0]), kv[0])):
            cpus.sort()
            for metric, _ in self.cpu_states:
                fields.append(Field(self.name, "cpu", target, metric, "cores", "rate", (f"cpu:{target}:{metric}",),
                                    scale=1 / hz, scope="node_all_processes", source="/proc/stat CPU별 시간의 소켓 합",
                                    dims={"cpus": len(cpus), "limit": len(cpus), "user_hz": hz}, verified="documented"))
        avail.append(Availability(self.name, "node", "ok" if self.cpu_groups else ("denied" if st == "denied" else "unsupported"),
                                  "" if self.cpu_groups else f"/proc/stat: {st} 또는 CPU 의 소켓을 모른다", metric="cpu"))
        # CPU 하나하나의 busy
        sock_of = {c: t for t, cpus in self.cpu_groups.items() for c in cpus}
        for c in sorted(sock_of):
            self.cpu_each.append(c)
            fields.append(Field(self.name, "cpu_each", f"cpu:{c}", "cpu_busy_each", "cores", "rate", (f"cpu1:{c}",),
                                scale=1 / hz, scope="node_all_processes", source="/proc/stat cpuN busy",
                                dims={"socket": sock_of[c], "limit": 1}, verified="documented"))
        # 소켓별 CPU 클럭
        info = parse_cpuinfo_mhz(env.read("/proc/cpuinfo"))
        for target, cpus in sorted(self.cpu_groups.items(), key=lambda kv: (len(kv[0]), kv[0])):
            if all(c in info for c in cpus):
                ok, src = list(cpus), "cpuinfo"
            else:
                ok = [c for c in cpus if env.read_int(f"/sys/devices/system/cpu/cpu{c}/cpufreq/scaling_cur_freq") is not None]
                src = "sysfs"
            if not ok:
                continue
            self.freq_groups[target] = ok
            self.freq_src[target] = src
            mx = max((env.read_int(f"/sys/devices/system/cpu/cpu{c}/cpufreq/cpuinfo_max_freq") or 0) for c in ok)
            fields.append(Field(self.name, "cpufreq", target, "cpu_freq", "MHz", "gauge", (f"freq:{target}",),
                                calc="state", source=("/proc/cpuinfo cpu MHz" if src == "cpuinfo"
                                                      else "cpufreq scaling_cur_freq") + " 소켓 평균",
                                dims={"cpus": len(ok), "limit": round(mx / 1000) if mx else None}, verified="documented"))
        avail.append(Availability(self.name, "node", "ok" if self.freq_groups else "unsupported",
                                  "" if self.freq_groups else "/proc/cpuinfo 의 cpu MHz 도 cpufreq scaling_cur_freq 도 "
                                  "없다(가상 머신·드라이버 없음)", metric="cpu_freq"))
        # NUMA 노드별 메모리
        for n in topo["numa"]:
            mi = parse_meminfo(env.read(f"{NODE_DIR}/node{n['node']}/meminfo"))
            if "MemFree" not in mi:
                continue
            self.mem_nodes.append(n["node"])
            total = mi.get("MemTotal")
            for key, metric in (("MemFree", "mem_free"), ("MemUsed", "mem_used"), ("FilePages", "mem_file")):
                if key in mi:
                    fields.append(Field(self.name, "numamem", n["id"], metric, "GiB", "gauge", (f"mem:{n['node']}:{key}",),
                                        calc="state", scale=1 / 2 ** 20, source=f"node{n['node']}/meminfo {key}",
                                        dims={"limit": round(total / 2 ** 20, 1) if total else None}, verified="documented"))
        avail.append(Availability(self.name, "node", "ok" if self.mem_nodes else "unsupported",
                                  "" if self.mem_nodes else "NUMA 노드 meminfo 를 읽을 수 없다", metric="mem_free"))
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
        elif group == "cpu":
            per_cpu = parse_proc_stat(env.read("/proc/stat"))
            for target, cpus in self.cpu_groups.items():
                if not all(c in per_cpu and len(per_cpu[c]) >= 7 for c in cpus):
                    fail[target] = "error"           # 오프라인이 된 CPU 가 있다
                    continue
                for metric, idx in self.cpu_states:
                    v = sum(per_cpu[c][i] for c in cpus for i in idx)
                    if metric == "cpu_iowait":
                        v = max(v, self._iowait.get(target, v))
                        self._iowait[target] = v
                    values[f"cpu:{target}:{metric}"] = v
        elif group == "cpu_each":
            per_cpu = parse_proc_stat(env.read("/proc/stat"))
            for c in self.cpu_each:
                row = per_cpu.get(c)
                if row is None or len(row) < 7:
                    fail[f"cpu:{c}"] = "error"
                    continue
                values[f"cpu1:{c}"] = sum(row[i] for i in (0, 1, 2, 5, 6))
        elif group == "cpufreq":
            info = None
            if "cpuinfo" in self.freq_src.values():
                info = parse_cpuinfo_mhz(env.read("/proc/cpuinfo"))
            for target, cpus in self.freq_groups.items():
                if self.freq_src[target] == "cpuinfo":
                    xs = [info[c] for c in cpus if c in info]
                else:
                    xs = [env.read_int(f"/sys/devices/system/cpu/cpu{c}/cpufreq/scaling_cur_freq") for c in cpus]
                    xs = [x / 1000 for x in xs if x is not None]
                if xs:
                    values[f"freq:{target}"] = sum(xs) / len(xs)
                else:
                    fail[target] = "error"
        elif group == "numamem":
            for n in self.mem_nodes:
                mi = parse_meminfo(env.read(f"{NODE_DIR}/node{n}/meminfo"))
                if not mi:
                    fail[f"numa:{n}"] = "error"
                    continue
                for key in ("MemFree", "MemUsed", "FilePages"):
                    if key in mi:
                        values[f"mem:{n}:{key}"] = mi[key]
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
