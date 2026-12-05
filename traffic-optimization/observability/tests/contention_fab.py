# Copyright 2026 ACRYL Inc. and the JONATHAN GPUBASE Fabric contributors
# SPDX-License-Identifier: MPL-2.0
#
# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""경합 분석 시나리오용 합성 노드(실제 장비 값이 아니다).

노드 하나: GPU 2장(GPU0·GPU1, 링크 31.5 GB/s), NIC 포트 하나(회선 25 GB/s), NVMe 하나(링크 3.94 GB/s), 소켓 2.
열 이름(키) → 줄 번호 i 의 값 함수. 주지 않은 키는 0(셌는데 0). None 을 돌려주면 빈 칸(관측 없음).
"""
from runfab import T0, F, make_run, topology

G0, G1, NIC, NVME, ND = "0000:31:00.0", "0000:4b:00.0", "0000:17:00.0", "0000:98:00.0", "netdev:ens9f0np0"
TOPO = topology(gpus=[(G0, 31.5), (G1, 31.5)], nics=[(NIC, ND, 25.0, "rdma:mlx5_0/1")], nvmes=[(NVME, 3.94)])

KEYS = {
    "g0_out": ("gpu", "gpu", G0, "pcie_to_host", "GBps", "rate", "pcie_tlp_with_headers"),
    "g0_in": ("gpu", "gpu", G0, "pcie_from_host", "GBps", "rate", "pcie_tlp_with_headers"),
    "g1_out": ("gpu", "gpu", G1, "pcie_to_host", "GBps", "rate", "pcie_tlp_with_headers"),
    "g1_in": ("gpu", "gpu", G1, "pcie_from_host", "GBps", "rate", "pcie_tlp_with_headers"),
    "procs0": ("gpu", "gpu_procs", G0, "processes", "count", "gauge", ""),
    "procs1": ("gpu", "gpu_procs", G1, "processes", "count", "gauge", ""),
    "tx_phy": ("link", "ethtool", ND, "tx_phy", "GBps", "rate", "phy_port_frames"),
    "rx_phy": ("link", "ethtool", ND, "rx_phy", "GBps", "rate", "phy_port_frames"),
    "rx_pause": ("pause", "ethtool", ND, "rx_global_pause_time", "pct", "rate", ""),
    "tx_pause": ("pause", "ethtool", ND, "tx_global_pause_time", "pct", "rate", ""),
    "stall_rd": ("pause", "ethtool", ND, "pcie_stalled_rd", "pct", "gauge", ""),
    "stall_wr": ("pause", "ethtool", ND, "pcie_stalled_wr", "pct", "gauge", ""),
    "dram0_r": ("memory", "imc", "socket:0", "dram_read", "GBps", "rate", ""),
    "dram0_w": ("memory", "imc", "socket:0", "dram_write", "GBps", "rate", ""),
    "dram1_r": ("memory", "imc", "socket:1", "dram_read", "GBps", "rate", ""),
    "dram1_w": ("memory", "imc", "socket:1", "dram_write", "GBps", "rate", ""),
    "nvme_r": ("link", "link", NVME, "read", "GBps", "rate", "block_payload"),
    "nvme_qd": ("link", "link", NVME, "read_qdepth", "reqs", "rate", ""),
    "nvme_iops": ("link", "link", NVME, "read_iops", "per_s", "rate", ""),
    "nvme_w": ("link", "link", NVME, "write", "GBps", "rate", "block_payload"),
    "nvme_wqd": ("link", "link", NVME, "write_qdepth", "reqs", "rate", ""),
    "nvme_wiops": ("link", "link", NVME, "write_iops", "per_s", "rate", ""),
    "rx_pause5": ("pause", "ethtool", ND, "rx_prio5_pause_time", "pct", "rate", ""),
    "psi": ("kernel", "kernel", "node", "psi_cpu_some", "pct", "ratio", ""),
    "cores": ("task", "task", "task", "cpu_cores", "cores", "rate", ""),
    "sm0": ("gpu", "gpu", G0, "sm_active", "ratio", "ratio", ""),
    "sm1": ("gpu", "gpu", G1, "sm_active", "ratio", "ratio", ""),
}
EACH = range(32, 56)        # CPU 하나하나의 busy 열(cpu<N> 키, 기본 0): 작업 CPU 집합 32-39·40-47·48-55
NODE_GIB = 125.0
DEFAULT = {"procs0": 0.0, "procs1": 0.0, "nvme_iops": 1000.0, "nvme_qd": 0.3, "nvme_wiops": 1000.0, "nvme_wqd": 0.3}


def fields(series, task=False):
    out = []
    for k, (ch, grp, tgt, metric, unit, kind, scope) in KEYS.items():
        if k == "cores" and not task:
            continue
        fn = series.get(k)
        if fn is None:
            v = DEFAULT.get(k, 0.0)
            fn = (lambda v: lambda i, t: v)(v)
        elif not callable(fn):
            fn = (lambda v: lambda i, t: v)(fn)
        out.append(F(ch, grp, tgt, metric, unit, kind, fn, scope=scope))
    for c in EACH:
        fn = series.get(f"cpu{c}", 0.0)
        out.append(F("kernel", "cpu_each", f"cpu:{c}", "cpu_busy_each", "cores", "rate",
                     fn if callable(fn) else (lambda v: lambda i, t: v)(fn), dims={"socket": "socket:1", "limit": 1}))
    for node in (0, 1):
        fn = series.get(f"memfree{node}", 100.0)
        out.append(F("kernel", "numamem", f"numa:{node}", "mem_free", "GiB", "gauge",
                     fn if callable(fn) else (lambda v: lambda i, t: v)(fn), dims={"limit": NODE_GIB}))
    return out


def tick(i):
    return T0 + (i + 1) * 1000


def alone(d, job, series, n=50, pre=10, phase="run", rate=None, cpus="32-39", cores=1.5, node="n1", rss=None):
    """혼자 프로파일: pre 줄 뒤에 작업 구간, rate(초당 진행)가 있으면 진행량. 수로 준 값은 작업 구간에만 두고
    작업 전 기준 구간은 유휴(기본값)로 둔다. 함수로 준 값은 그대로."""
    marks = [(tick(pre), "start", f"{job}/{phase}"), (tick(n - 1), "end", f"{job}/{phase}")]
    if rate:
        marks += [(tick(i), "progress", f"{job}/{phase}", rate * (i - pre), "steps") for i in range(pre, n)]
    task = {"start_ms": tick(pre), "end_ms": tick(n - 1),
            "placement": {"samples": 10, "cpus": cpus, "cpus_active": cpus, "changed": False,
                          "affinity_sets": [{"cpus": cpus, "cpu_s": 100.0, "cores": cores}], "cgroup": {},
                          "rss_gib_max": rss}}
    s = {}
    for k, v in series.items():                  # 수로 준 값은 작업 구간에만(작업 전 기준 구간은 유휴)
        s[k] = v if callable(v) else (lambda v, d: lambda i, t: v if i >= pre else d)(v, DEFAULT.get(k, 0.0))
    s.setdefault("cores", lambda i, t: cores if i >= pre else 0.0)
    return make_run(d, fields(s, task=True), n=n, marks=marks, topo=TOPO, task=task, mode="profile", node=node)


def corun(d, victim, blocks, series, n=120, vrate=None, node="n1", extra_marks=()):
    """같이 돌린 상시 실행: 피해(victim) 구간은 처음부터 끝까지, blocks = [(작업, 시작 줄, 끝 줄)].
    vrate(i) = 줄 i 의 피해 진행 속도(steps/s) → 누적 진행량으로 남긴다."""
    marks = [(tick(0), "start", f"{victim}/run")]
    for job, a, b in blocks:
        marks += [(tick(a), "start", f"{job}/run"), (tick(b), "end", f"{job}/run")]
    if vrate:
        cum = 0.0
        for i in range(n):
            marks.append((tick(i), "progress", f"{victim}/run", round(cum, 6), "steps"))
            cum += vrate(i)
    marks.append((tick(n - 1), "end", f"{victim}/run"))
    marks += list(extra_marks)
    marks.sort(key=lambda m: m[0])
    return make_run(d, fields(series), n=n, marks=marks, topo=TOPO, node=node)


def during(blocks, base, extra):
    """줄 i 가 blocks 의 어느 구간 [a, b) 에 들면 그 작업의 값 extra[작업](수나 함수), 아니면 base."""
    def fn(i, t):
        for job, a, b in blocks:
            if a <= i < b and job in extra:
                v = extra[job]
                return v(i) if callable(v) else v
        return base
    return fn
