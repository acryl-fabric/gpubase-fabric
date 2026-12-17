# Copyright 2026 ACRYL Inc. and the JONATHAN GPUBASE Fabric contributors
# SPDX-License-Identifier: MPL-2.0
#
# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""합성 입력: topology.json, prediction.json 의 v1alpha1 모양을 필요한 키만 만든다(실장비 값 없음).

기본 노드 "n1": 2소켓(소켓마다 NUMA 하나, CPU 0-7,16-23 / 8-15,24-31, 메모리 64 GiB),
GPU 둘은 소켓0의 서로 다른 루트 포트, GPU 하나는 소켓1, NVMe 하나는 소켓1, RDMA 포트 하나는 소켓0(25 GB/s).
"""
import json

NODE = "n1"
G0, G1, G2 = "0000:31:00.0", "0000:4b:00.0", "0000:ca:00.0"
NV = "0000:98:00.0"
NIC = "0000:17:00.0"
ND = "netdev:eth0"
GIB = 2 ** 30


SMT0 = [f"{c},{c + 16}" for c in range(0, 8)]
SMT1 = [f"{c},{c + 16}" for c in range(8, 16)]


def topology(gpus=((G0, 0, "numa:0"), (G1, 1, "numa:0"), (G2, 2, "numa:1")), shared=(), mem_gib=64, node=NODE, smt=True):
    devices = [{"id": b, "kind": "gpu", "numa": n, "link": f"link:{b[:-2]}", "gpu": {"index": i, "name": "GPU"},
                "netdevs": [], "rdma_ports": []} for b, i, n in gpus]
    devices.append({"id": NV, "kind": "nvme", "numa": "numa:1", "link": f"link:{NV[:-2]}", "block_devices": ["nvme0n1"]})
    devices.append({"id": NIC, "kind": "nic", "numa": "numa:0", "link": f"link:{NIC[:-2]}", "netdevs": [ND],
                    "rdma_ports": ["rdma:mlx5_0/1"]})
    links = [{"id": d["link"], "cap_GBps": 31.5 if d["kind"] != "nvme" else 3.9} for d in devices]
    links.append({"id": "link:sw-up", "cap_GBps": 31.5})
    numa = [{"id": "numa:0", "node": 0, "cpus": "0-7,16-23", "socket": "socket:0", "mem_bytes": mem_gib * GIB,
             "smt": SMT0 if smt else None},
            {"id": "numa:1", "node": 1, "cpus": "8-15,24-31", "socket": "socket:1", "mem_bytes": mem_gib * GIB,
             "smt": SMT1 if smt else None}]
    return {
        "schema": "gpubase-fabric.topology/v1alpha1", "node": node,
        "sockets": [{"id": "socket:0", "numa": ["numa:0"]}, {"id": "socket:1", "numa": ["numa:1"]}],
        "numa": numa,
        "devices": devices, "links": links,
        "netdevs": [{"id": ND, "function": NIC, "speed_Mbps": 200000, "line_GBps": 25.0}],
        "rdma_ports": [{"id": "rdma:mlx5_0/1", "device": "mlx5_0", "port": 1, "link_layer": "Ethernet",
                        "function": NIC, "netdev": ND}],
        "pairs": [{"a": a, "b": b, "shared_links": ["link:sw-up"]} for a, b in shared],
    }


SPEC = {"gpu_link": 31.5, "dram": 85.0, "nvme": 3.9, "nic_line": 25.0}
THR = 0.02        # 합성 "쓴다" 문턱(GB/s)


def _item(kind, p50, p95=None, spec=None):
    p95 = p50 * 1.2 if p95 is None else p95
    return {"kind": kind, "p50": p50, "p95": p95, "use_threshold_GBps": THR, "spec_GBps": spec}


def job(gpu=None, dram=None, cores=None, cpus="", rss=None, nvme=None, nic=None, rate=10.0, node=NODE, phases=None,
        procs=None):
    """작업 하나의 단계 목록. gpu = {BDF: (SM p50, in p50, out p50)}, dram = {"socket:0": p50 | (p50, p95)},
    nvme = {BDF: {"read": p50}}, nic = {netdev: {"tx": p50}}, rss = (상주, 익명, 공유) GiB."""
    res = {}
    for b, (sm, gin, gout) in (gpu or {}).items():
        res[f"{node}/gpu_compute:{b}"] = {"kind": "gpu_compute", "p50": sm, "p95": None if sm is None else min(1.0, sm * 1.2),
                                          "signal_base": {"연산 프로세스 수": (procs or {}).get(b, 1.0 if sm else 0.0)}}
        res[f"{node}/gpu_link:{b}/in"] = _item("gpu_link", gin, spec=SPEC["gpu_link"])
        res[f"{node}/gpu_link:{b}/out"] = _item("gpu_link", gout, spec=SPEC["gpu_link"])
    for s, v in (dram or {}).items():
        p50, p95 = v if isinstance(v, tuple) else (v, None)
        res[f"{node}/dram:{s}"] = _item("dram", p50, p95, SPEC["dram"])
    for b, dirs in (nvme or {}).items():
        for k, v in dirs.items():
            res[f"{node}/nvme:{b}/{k}"] = _item("nvme", v, spec=SPEC["nvme"])
    for nd, dirs in (nic or {}).items():
        for k, v in dirs.items():
            res[f"{node}/nic_line:{nd}/{k}"] = _item("nic_line", v, spec=SPEC["nic_line"])
    ph = {"phase": "run", "instance": 1, "resources": res,
          "progress": {"name": "x/run", "rate_per_s": rate, "unit": "steps", "points": 50, "notes": []}}
    if cores is not None:
        ph["cpu"] = {"sets": [{"cpus": cpus, "cores": cores}], "cores_p50": cores, "set_size": 0, "notes": []}
    if rss is not None:
        ph["memory"] = dict(zip(("rss_gib_max", "rss_anon_gib_max", "rss_shmem_gib_max"), rss))
    return [ph] + list(phases or [])


def prediction(jobs, node=NODE):
    """jobs = {이름: job(...)} → prediction.json 모양(자원 메타는 행에서 모은다. 관측 툴처럼 소켓 메모리는 두 소켓 모두)."""
    meta = {}
    for phases in jobs.values():
        for ph in phases:
            for rid, it in ph["resources"].items():
                meta.setdefault(rid, {"kind": it["kind"], "spec_GBps": it.get("spec_GBps")})
    for s in ("socket:0", "socket:1"):
        meta.setdefault(f"{node}/dram:{s}", {"kind": "dram", "spec_GBps": SPEC["dram"]})
    return {"schema": "gpubase-fabric.contention-prediction/v1alpha1", "resources": meta, "jobs": jobs}


def write(path, doc):
    with open(path, "w", encoding="utf-8") as f:
        json.dump(doc, f)
    return str(path)
