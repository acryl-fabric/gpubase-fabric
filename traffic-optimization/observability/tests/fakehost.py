# Copyright 2026 ACRYL Inc. and the JONATHAN GPUBASE Fabric contributors
# SPDX-License-Identifier: MPL-2.0
#
# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""가짜 호스트: <root>/sys 아래에 PCI 트리, NUMA, RDMA 를 실제 sysfs 와 같은 모양으로 만든다.

HostEnv(root=<root>) 로 읽는다. 장치 경로는 /sys/devices/pci<도메인>:<버스>/<브리지>/.../<기능>,
/sys/bus/pci/devices/<bdf> 는 그 경로로 가는 심볼릭 링크다.
"""
import pathlib

GEN = {1: "2.5 GT/s PCIe", 2: "5.0 GT/s PCIe", 3: "8.0 GT/s PCIe", 4: "16.0 GT/s PCIe", 5: "32.0 GT/s PCIe"}


class FakeHost:
    def __init__(self, root):
        self.root = pathlib.Path(root)
        self.sys = self.root / "sys"
        self.pci = self.sys / "bus" / "pci" / "devices"
        self.pci.mkdir(parents=True, exist_ok=True)
        self.paths = {}          # hb id 또는 bdf → 실제 디렉터리

    @staticmethod
    def _write(d, **attrs):
        for k, v in attrs.items():
            if v is not None:
                (d / k).write_text(f"{v}\n")

    def numa(self, node, cpus, socket, mem_kb=64 * 1024 * 1024, smt=None):
        """smt = 하이퍼스레드 짝 묶음 목록(예: ["0,4", "1,5"]) → 묶음의 CPU 마다 thread_siblings_list."""
        d = self.sys / "devices" / "system" / "node" / f"node{node}"
        d.mkdir(parents=True, exist_ok=True)
        self._write(d, cpulist=cpus)
        (d / "meminfo").write_text(f"Node {node} MemTotal:       {mem_kb} kB\nNode {node} MemFree: 1 kB\n")
        first = int(cpus.split(",")[0].split("-")[0])
        t = self.sys / "devices" / "system" / "cpu" / f"cpu{first}" / "topology"
        t.mkdir(parents=True, exist_ok=True)
        self._write(t, physical_package_id=socket)
        for g in smt or ():
            members = [c for p in g.split(",") for c in range(int(p.split("-")[0]), int(p.split("-")[-1]) + 1)]
            for c in members:
                ct = self.sys / "devices" / "system" / "cpu" / f"cpu{c}" / "topology"
                ct.mkdir(parents=True, exist_ok=True)
                self._write(ct, thread_siblings_list=g)
        return self

    def cpufreq(self, cpu, cur_khz, max_khz=None):
        d = self.sys / "devices" / "system" / "cpu" / f"cpu{cpu}" / "cpufreq"
        d.mkdir(parents=True, exist_ok=True)
        self._write(d, scaling_cur_freq=cur_khz, cpuinfo_max_freq=max_khz)
        return self

    def cpuinfo(self, mhz):
        """/proc/cpuinfo: {CPU: MHz} → CPU 마다 processor·cpu MHz 줄(x86 모양)."""
        blocks = [f"processor\t: {c}\nmodel name\t: Fake CPU\ncpu MHz\t\t: {m:.3f}\n" for c, m in sorted(mhz.items())]
        (self.root / "proc").mkdir(exist_ok=True)
        (self.root / "proc" / "cpuinfo").write_text("\n".join(blocks))
        return self

    def node_meminfo(self, node, total_kb, free_kb, used_kb=None, file_kb=None):
        d = self.sys / "devices" / "system" / "node" / f"node{node}"
        d.mkdir(parents=True, exist_ok=True)
        lines = [f"Node {node} MemTotal:       {total_kb} kB", f"Node {node} MemFree:        {free_kb} kB"]
        if used_kb is not None:
            lines.append(f"Node {node} MemUsed:        {used_kb} kB")
        if file_kb is not None:
            lines.append(f"Node {node} FilePages:      {file_kb} kB")
        (d / "meminfo").write_text("\n".join(lines) + "\n")
        return self

    def host_bridge(self, domain=0, bus=0x30, under=None):
        name = f"pci{domain:04x}:{bus:02x}"
        base = self.paths[under] if under else self.sys / "devices"
        d = base / name
        d.mkdir(parents=True, exist_ok=True)
        hid = f"hb:{domain:04x}:{bus:02x}"
        self.paths[hid] = d
        return hid

    def func(self, bdf, parent, cls, vendor=0x10DE, device=0x20F1, numa=-1, gen=None, width=None,
             cur_gen=None, cur_width=None, driver=None, net=(), rdma=(), nvme=None, physfn=None, link_layer="Ethernet",
             gid_ndev=None):
        d = self.paths[parent] / bdf
        d.mkdir(parents=True, exist_ok=True)
        self._write(d, **{"class": f"0x{cls:06x}", "vendor": f"0x{vendor:04x}", "device": f"0x{device:04x}",
                          "numa_node": numa,
                          "max_link_speed": GEN.get(gen), "max_link_width": width,
                          "current_link_speed": GEN.get(cur_gen or gen), "current_link_width": cur_width or width})
        (self.pci / bdf).symlink_to(d)
        self.paths[bdf] = d
        if driver:
            drv = self.sys / "bus" / "pci" / "drivers" / driver
            drv.mkdir(parents=True, exist_ok=True)
            (d / "driver").symlink_to(drv)
        for n in net:
            (d / "net" / n).mkdir(parents=True, exist_ok=True)
        for r in rdma:
            (d / "infiniband" / r).mkdir(parents=True, exist_ok=True)
            port = self.sys / "class" / "infiniband" / r / "ports" / "1"
            port.mkdir(parents=True, exist_ok=True)
            self._write(port, link_layer=link_layer, state="4: ACTIVE")
            ndev = gid_ndev if gid_ndev is not None else (net[0] if net and link_layer == "Ethernet" else "")
            if ndev:             # RoCE: GID 0 의 netdev = 그 포트의 netdev
                (port / "gid_attrs" / "ndevs").mkdir(parents=True, exist_ok=True)
                (port / "gid_attrs" / "ndevs" / "0").write_text(ndev + "\n")
        if nvme:
            (d / "nvme" / nvme / f"{nvme}n1").mkdir(parents=True, exist_ok=True)
        if physfn:
            (d / "physfn").symlink_to(self.paths[physfn])
        return bdf

    def uncore_pmu(self, name, ptype, cpumask="0,32", events=None, formats=None):
        """/sys/bus/event_source/devices/<name>: type, cpumask, format/*, events/<이름>(+ .scale, .unit)."""
        d = self.sys / "bus" / "event_source" / "devices" / name
        (d / "events").mkdir(parents=True, exist_ok=True)
        (d / "format").mkdir(exist_ok=True)
        self._write(d, type=ptype, cpumask=cpumask)
        for k, v in (formats or {"event": "config:0-7", "umask": "config:8-15"}).items():
            (d / "format" / k).write_text(v + "\n")
        for ev, (spec, scale, unit) in (events or {}).items():
            (d / "events" / ev).write_text(spec + "\n")
            if scale is not None:
                (d / "events" / f"{ev}.scale").write_text(f"{scale}\n")
            if unit is not None:
                (d / "events" / f"{ev}.unit").write_text(unit + "\n")
        return self

    def imc_icelake(self, instances=2, cpumask="0,32"):
        """Ice Lake 서버 모양: uncore_imc_free_running_N(read·write)과 uncore_imc_N(cas_count_*)이 함께 있다."""
        for i in range(instances):
            self.uncore_pmu(f"uncore_imc_free_running_{i}", 91 + i, cpumask, {
                "read": ("event=0xff,umask=0x20", "6.103515625e-5", "MiB"),
                "write": ("event=0xff,umask=0x21", "6.103515625e-5", "MiB"),
                "dclk": ("event=0xff,umask=0x10", None, None)})
            self.uncore_pmu(f"uncore_imc_{i}", 79 + i, cpumask, {
                "cas_count_read": ("event=0x04,umask=0x0f", "6.103515625e-5", "MiB"),
                "cas_count_write": ("event=0x04,umask=0x30", "6.103515625e-5", "MiB")})
        return self

    def resctrl(self, domains=None, features="llc_occupancy\nmbm_total_bytes\nmbm_local_bytes", group=""):
        """/sys/fs/resctrl: info/L3_MON/mon_features, <group>/mon_data/mon_L3_XX/{mbm_total_bytes,mbm_local_bytes}.
        domains = {L3 id: (total, local)}. 값에 문자열(Unavailable)도 넣을 수 있다. L3 id N 은 NUMA N 의 첫 CPU 에 둔다."""
        r = self.sys / "fs" / "resctrl"
        (r / "info" / "L3_MON").mkdir(parents=True, exist_ok=True)
        (r / "info" / "L3_MON" / "mon_features").write_text(features + "\n")
        (r / "mon_groups").mkdir(exist_ok=True)
        base = r / group if group else r
        for i, (total, local) in (domains or {}).items():
            d = base / "mon_data" / f"mon_L3_{i:02d}"
            d.mkdir(parents=True, exist_ok=True)
            (d / "mbm_total_bytes").write_text(f"{total}\n")
            (d / "mbm_local_bytes").write_text(f"{local}\n")
            node = self.sys / "devices" / "system" / "node" / f"node{i}" / "cpulist"
            if node.exists():
                first = int(node.read_text().split(",")[0].split("-")[0])
                c = self.sys / "devices" / "system" / "cpu" / f"cpu{first}" / "cache" / "index3"
                c.mkdir(parents=True, exist_ok=True)
                (c / "id").write_text(f"{i}\n")
        return self

    def irqs(self, bdf, affinity):
        """장치의 MSI 인터럽트와 처리 CPU 설정. affinity: {IRQ 번호: "CPU 목록"}."""
        d = self.paths[bdf] / "msi_irqs"
        d.mkdir(exist_ok=True)
        for n, cpus in affinity.items():
            (d / str(n)).write_text("msix\n")
            irq = self.root / "proc" / "irq" / str(n)
            irq.mkdir(parents=True, exist_ok=True)
            (irq / "effective_affinity_list").write_text(f"{cpus}\n")

    def block_stat(self, ns, read_sectors=0, write_sectors=0, reads=10, read_ms=5, writes=20, write_ms=7):
        d = self.sys / "block" / ns
        d.mkdir(parents=True, exist_ok=True)
        (d / "stat").write_text(f"    {reads} 0 {read_sectors} {read_ms} {writes} 0 {write_sectors} {write_ms} 0 12 12 0 0 0 0 0 0\n")

    def nvme_hwmon(self, bdf, ctrl="nvme0", milli_c=35000, max_milli_c=85850):
        """NVMe 컨트롤러 hwmon: temp1_input(밀리 °C), temp1_max(경고 온도)."""
        d = self.paths[bdf] / "nvme" / ctrl / "hwmon0"
        d.mkdir(parents=True, exist_ok=True)
        (d / "temp1_label").write_text("Composite\n")
        (d / "temp1_input").write_text(f"{milli_c}\n")
        if max_milli_c is not None:
            (d / "temp1_max").write_text(f"{max_milli_c}\n")

    def netdev_stats(self, name, rx=0, tx=0):
        d = self.sys / "class" / "net" / name / "statistics"
        d.mkdir(parents=True, exist_ok=True)
        (d / "rx_bytes").write_text(f"{rx}\n")
        (d / "tx_bytes").write_text(f"{tx}\n")

    def ib_counters(self, dev, port=1, counters=None, hw=None):
        base = self.sys / "class" / "infiniband" / dev / "ports" / str(port)
        for sub, vals in (("counters", counters or {}), ("hw_counters", hw or {})):
            d = base / sub
            d.mkdir(parents=True, exist_ok=True)
            for k, v in vals.items():
                (d / k).write_text(f"{v}\n")

    def psi(self, res, some_us, full_us=None):
        d = self.root / "proc" / "pressure"
        d.mkdir(parents=True, exist_ok=True)
        text = f"some avg10=0.00 avg60=0.00 avg300=0.00 total={some_us}\n"
        if full_us is not None:
            text += f"full avg10=0.00 avg60=0.00 avg300=0.00 total={full_us}\n"
        (d / res).write_text(text)

    def vmstat(self, **kv):
        (self.root / "proc").mkdir(parents=True, exist_ok=True)
        (self.root / "proc" / "vmstat").write_text("".join(f"{k} {v}\n" for k, v in kv.items()))

    def numastat(self, node, **kv):
        d = self.sys / "devices" / "system" / "node" / f"node{node}"
        d.mkdir(parents=True, exist_ok=True)
        (d / "numastat").write_text("".join(f"{k} {v}\n" for k, v in kv.items()))

    def irq_counts(self, irq, counts):
        d = self.sys / "kernel" / "irq" / str(irq)
        d.mkdir(parents=True, exist_ok=True)
        (d / "per_cpu_count").write_text(",".join(str(c) for c in counts) + "\n")

    def aer(self, bdf, cor=0, nonfatal=0, fatal=0):
        d = self.paths[bdf]
        (d / "aer_dev_correctable").write_text(f"RxErr 0\nBadTLP 0\nTOTAL_ERR_COR {cor}\n")
        (d / "aer_dev_nonfatal").write_text(f"Undefined 0\nTOTAL_ERR_NONFATAL {nonfatal}\n")
        (d / "aer_dev_fatal").write_text(f"Undefined 0\nTOTAL_ERR_FATAL {fatal}\n")

    def set_current_link(self, bdf, gen, width):
        d = self.paths[bdf]
        (d / "current_link_speed").write_text(f"{GEN[gen]}\n")
        (d / "current_link_width").write_text(f"{width}\n")

    # 자주 쓰는 모양 ------------------------------------------------------------------------
    def bridge(self, bdf, parent, gen=4, width=16, numa=-1):
        return self.func(bdf, parent, 0x060400, vendor=0x8086, device=0x347A, numa=numa, gen=gen, width=width)

    def gpu(self, bdf, parent, numa=0, gen=4, width=16, **kw):
        return self.func(bdf, parent, 0x030200, numa=numa, gen=gen, width=width, driver="nvidia", **kw)

    def nic(self, bdf, parent, numa=0, gen=4, width=16, net=(), rdma=(), **kw):
        return self.func(bdf, parent, 0x020000, vendor=0x15B3, device=0x101B, numa=numa, gen=gen, width=width,
                         driver="mlx5_core", net=net, rdma=rdma, **kw)

    def nvme(self, bdf, parent, numa=1, gen=3, width=4, ctrl="nvme0", **kw):
        return self.func(bdf, parent, 0x010802, vendor=0x144D, device=0xA808, numa=numa, gen=gen, width=width,
                         driver="nvme", nvme=ctrl, **kw)


def dev_node(root):
    """개발 노드를 줄인 모양: 소켓 2, GPU 2, ConnectX-6 두 기능, NVMe, 칩셋 아래 BMC 화면 장치."""
    h = FakeHost(root).numa(0, "0-31,64-95", 0).numa(1, "32-63,96-127", 1)
    for bus in (0x16, 0x30, 0x4A):
        hb = h.host_bridge(0, bus)
        h.bridge(f"0000:{bus:02x}:02.0", hb, numa=0)
    h.nic("0000:17:00.0", "0000:16:02.0", net=("ens9f0np0",), rdma=("mlx5_0",))
    h.nic("0000:17:00.1", "0000:16:02.0", net=("ens9f1np1",), rdma=("mlx5_1",))
    h.gpu("0000:31:00.0", "0000:30:02.0")
    h.gpu("0000:4b:00.0", "0000:4a:02.0")
    hb = h.host_bridge(0, 0x97)
    h.bridge("0000:97:04.0", hb, gen=4, width=4, numa=1)
    h.nvme("0000:98:00.0", "0000:97:04.0")
    chip = h.host_bridge(0, 0x00)
    h.bridge("0000:00:1c.3", chip, gen=2, width=1, numa=0)
    h.func("0000:02:00.0", "0000:00:1c.3", 0x060400, vendor=0x1A03, device=0x1150, numa=0, gen=2, width=1)
    h.func("0000:03:00.0", "0000:02:00.0", 0x030000, vendor=0x1A03, device=0x2000, numa=0)   # 링크 속성 없음
    return h


class FakePerf:
    """HostEnv(perf=...) 에 넣는 가짜 perf. 카운터 열쇠 = (type, config, cpu, pid).
    deny 에 (type, cpu) 를 넣으면 EACCES, deny_flags 에 비트를 넣으면 그 비트가 없는 열기를 EACCES(커널 쪽 거부 흉내),
    missing_types 에 type 을 넣으면 ENOENT. mux 에 열쇠를 넣으면 다중화된 것처럼 실제로 센 시간이 짧다."""

    def __init__(self):
        self.counts, self.opened, self.flags, self.closed = {}, {}, {}, []
        self.deny, self.deny_flags, self.missing_types, self.mux = set(), 0, set(), set()
        self.next = 100

    def open(self, ptype, config, cpu, pid=-1, flags=0):
        import errno
        if (ptype, cpu) in self.deny or (self.deny_flags and not flags & self.deny_flags):
            raise OSError(errno.EACCES, "denied")
        if ptype in self.missing_types:
            raise OSError(errno.ENOENT, "no such event")
        h, self.next = self.next, self.next + 1
        k = (ptype, config, cpu, pid)
        self.opened[h], self.flags[h] = k, flags
        self.counts.setdefault(k, 0)
        return h

    def read(self, h):
        k = self.opened[h]
        return self.counts[k], 1000, 400 if k in self.mux else 1000

    def close(self, h):
        self.closed.append(h)

    def add(self, n, **match):
        """match(ptype, config, cpu, pid 가운데 일부)에 맞는 모든 카운터에 n 을 더한다."""
        names = ("ptype", "config", "cpu", "pid")
        for k in self.counts:
            if all(k[names.index(m)] == v for m, v in match.items()):
                self.counts[k] += n
