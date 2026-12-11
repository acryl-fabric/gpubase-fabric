# Copyright 2026 ACRYL Inc. and the JONATHAN GPUBASE Fabric contributors
# SPDX-License-Identifier: MPL-2.0
#
# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""실행 폴더의 열을 물리 자원 행으로 묶는다(경합 분석용).

자원 행 = (노드, 물리 자원, 방향). 행마다 분자 열(같은 범위·단위의 열만), 사양(값·출처·종류), 위치 신호, 같은 경로
이웃, 위치 묶음(net 네트워크 쪽 / pcie PCIe 쪽 / node 노드 내부)을 적는다.

| 행 | 분자 | 사양 | 위치 신호 |
|---|---|---|---|
| GPU PCIe 링크 TX/RX (GPU 기준) | gpu pcie_to_host / pcie_from_host (GPU 가 센 몫, 헤더 포함, 목적지 구분 없음) | 토폴로지 링크 cap_GBps | — |
| NIC 회선 TX/RX (NIC 기준) | link tx_phy / rx_phy (scope phy_port_frames). 없으면 netdev tx / rx 로 대신하고 "커널 스택 범위" 주석 | 그 포트의 협상 회선 속도(summary.line_GBps) | TX: rx_*_pause_time(상대가 우리 TX 를 멈춤), RX: tx_*_pause_time(우리가 상대를 멈춤) |
| NIC PCIe 요청 정체 | 없음(신호만) | — | pcie_stalled_rd·_wr(읽기·쓰기 요청이 크레딧 부족으로 멈춘 비율) |
| 소켓 메모리 | memory dram_read + dram_write (소켓 합) | spec.json `socket:N/dram` | — |
| NVMe 읽기/쓰기 | link read / write | 링크 cap(물리 상한), spec.json `nvme:<BDF>/<방향>` 정격 | 같은 방향 지연 = 큐 깊이 / IOPS(ms) |
| CPU 집합 | 없음 | 작업 배치에서(분석 때) | 압박 단서: psi_cpu_some(노드 전체) |
| GPU 연산 나눔 | gpu sm_active(있으면) | — | 압박 단서: processes(연산 프로세스 수) |

행 이름은 사람이 보는 장치 이름(GPU0, nvme0, 소켓0)을 쓰고, 행 id·열·spec.json 키는 BDF·socket:N 그대로다.

CPU 와 GPU 연산 행은 수요를 더할 수 없고(additive=False), 그 신호는 공유 근거가 아니라 압박 단서다(pressure=True).
열이 없는 자원은 행을 만들지 않고 unobserved 에 이유를 남긴다. 사양이 없으면 행은 두고 spec 값만 None.

spec.json(관리자가 준 사양, 선택): {"node": 이름, "source": 출처, "resources": {"socket:0/dram": {"GBps": 85.3,
"kind": "physical_upper_bound"}, "nvme:0000:98:00.0/read": {"GBps": 3.0, "kind": "rated", "condition": "..."}}}.
node 가 실행의 노드와 다르면 쓰지 않는다.
"""
import json
from typing import List, NamedTuple, Optional

from .summary import line_GBps
from .topology import device_names

LOCATIONS = {"net": "네트워크 쪽", "pcie": "PCIe 쪽", "node": "노드 내부"}


class Signal(NamedTuple):
    name: str               # 사람용
    cols: tuple             # 열 사전들(여럿이면 칸마다 최댓값)
    rule: str               # abs(문턱 이상) | rel(피해 혼자 기준의 배수 이상) | gt_base(기준보다 큼)
    threshold: float        # abs: 열 단위의 값, rel: 배수
    minimum: float = 0.0    # rel: 절대 최소
    derive: Optional[str] = None   # "latency_ms": cols = (큐 깊이, IOPS) → 큐 깊이 / IOPS × 1000


class Resource(NamedTuple):
    id: str
    kind: str
    name: str
    location: str
    direction: str
    cols: tuple             # 분자 열(더한다)
    scope: str
    spec_GBps: Optional[float]
    spec_source: Optional[str]
    spec_kind: Optional[str]
    rated_GBps: Optional[float]
    signals: tuple
    neighbors: tuple
    additive: bool
    background: bool
    pressure: bool          # 신호가 압박 단서일 뿐(공유 근거 아님)
    borrow: tuple           # 사용·공유를 빌려 오는 행 id(NIC PCIe ← NIC 회선)
    notes: tuple
    context: tuple          # 근거에 곁들일 열(예: NVMe 온도)


def load_spec(path, node):
    """→ (자원별 사양 dict, 주석). path 가 없으면 ({}, None)."""
    if not path:
        return {}, None
    with open(path, encoding="utf-8") as f:
        spec = json.load(f)
    if spec.get("node") not in (None, node):
        return {}, f"사양 파일의 노드({spec.get('node')})가 실행의 노드({node})와 달라 쓰지 않았다"
    return spec.get("resources") or {}, None


def _pct_threshold(col, pct):
    """문턱을 열 단위로: pct 열은 그대로, ratio 단위(0~1)면 /100."""
    return pct / 100 if col.get("unit") == "ratio" else pct


def build(run, spec=None, cfg=None):
    """RunIn → (자원 행 목록, 관측 없음 [(자원, 이유)])."""
    cfg = cfg or {}
    spec = spec or {}
    topo, node = run.topo or {}, run.node
    links = {l["id"]: l for l in topo.get("links") or []}
    devices = topo.get("devices") or []
    names = device_names(topo)            # GPU0, nvme0 (표시용, id 는 BDF)
    out: List[Resource] = []
    unobserved = []

    def rid(kind, phys, direction=""):
        return f"{node}/{kind}:{phys}" + (f"/{direction}" if direction else "")

    def link_cap(dev):
        l = links.get(dev.get("link") or "")
        return (l or {}).get("cap_GBps")

    stall_pct = cfg.get("nic_stall_pct", 10.0)
    pause_pct = cfg.get("pause_time_pct", 1.0)
    nvme_rel = cfg.get("nvme_latency_rel", 1.5)
    psi_pct, psi_rel = cfg.get("psi_cpu_pct", 5.0), cfg.get("psi_cpu_rel", 3.0)

    # GPU 링크와 GPU 연산
    for d in devices:
        if d.get("kind") != "gpu":
            continue
        bdf, cap = d["id"], link_cap(d)
        gname = names.get(bdf) or f"GPU {bdf}"
        for direction, metric, label in (("out", "pcie_to_host", "TX"), ("in", "pcie_from_host", "RX")):
            cols = tuple(c for c in run.find(metric, target=bdf, channel="gpu") if c.get("unit") == "GBps")
            if not cols:
                unobserved.append((f"{gname} PCIe 링크 {label}", f"열 {metric} 없음"))
                continue
            out.append(Resource(rid("gpu_link", bdf, direction), "gpu_link", f"{gname} PCIe 링크 {label}", "pcie",
                                direction, cols, cols[0].get("scope") or "", cap,
                                "topology link cap_GBps" if cap else None,
                                "physical_upper_bound" if cap else None, None, (), (), True, False, False, (),
                                ("GPU 가 센 몫(헤더 포함, 목적지 구분 없음: GPU ↔ 메모리와 GPU ↔ NIC 를 함께 센다), 같은 링크의 다른 기능은 안 보인다",), ()))
        procs = run.find("processes", target=bdf, channel="gpu")
        sm = tuple(run.find("sm_active", target=bdf, channel="gpu"))
        if procs:
            out.append(Resource(rid("gpu_compute", bdf), "gpu_compute", f"{gname} 연산 나눔", "node", "", sm,
                                "", None, None, None, None, (Signal("연산 프로세스 수", tuple(procs), "gt_base", 0.0),),
                                (), False, False, True, (), ("5초 주기, MIG 구분 없음",), ()))

    # NIC 회선과 NIC PCIe
    for nd in topo.get("netdevs") or []:
        target = nd["id"]
        line = line_GBps(topo, target)
        tx_id, rx_id, pcie_id = rid("nic_line", target, "tx"), rid("nic_line", target, "rx"), rid("nic_pcie", target)
        stall = [c for m in ("pcie_stalled_rd", "pcie_stalled_wr") for c in run.find(m, target=target)]
        made = []
        for direction, phy, net, pause_dir in (("tx", "tx_phy", "tx", "rx"), ("rx", "rx_phy", "rx", "tx")):
            cols = tuple(c for c in run.find(phy, target=target) if c.get("scope") == "phy_port_frames")
            notes = []
            if not cols:
                cols = tuple(c for c in run.find(net, target=target, channel="link") if c.get("unit") == "GBps")
                if cols:
                    notes.append("netdev 바이트(커널 스택 범위): RDMA 트래픽이 거의 빠진다")
            if not cols:
                continue
            pcols = tuple(c for c in run.columns if c.get("target") == target and c.get("channel") == "pause"
                          and (c.get("metric") or "").startswith(f"{pause_dir}_")
                          and (c.get("metric") or "").endswith("_pause_time"))
            prios = sorted({c["metric"].split("_")[1] for c in pcols})
            scope_note = "" if prios == ["global"] else " · 우선순위 " + "/".join(p.replace("prio", "") for p in prios) + \
                " 중 최댓값(피해 흐름의 우선순위를 몰라 포트 단서)"
            sigs = (Signal("흐름 제어로 멈춘 시간 %" + (" (상대가 우리 TX 를 멈춤)" if direction == "tx" else " (우리가 상대를 멈춤)")
                           + scope_note, pcols, "abs", _pct_threshold(pcols[0], pause_pct)),) if pcols else ()
            name = f"NIC {target.split(':', 1)[1]} 회선 {direction.upper()}"
            out.append(Resource(tx_id if direction == "tx" else rx_id, "nic_line", name, "net", direction, cols,
                                cols[0].get("scope") or "", line, "netdev line_GBps" if line else None,
                                "physical_upper_bound" if line else None, None, sigs,
                                (pcie_id,) if stall else (), True, False, False, (), tuple(notes), ()))
            made.append(tx_id if direction == "tx" else rx_id)
        if stall and made:
            sig = Signal("NIC PCIe 요청 정체 %(읽기·쓰기 중 큰 쪽)", tuple(stall), "abs", _pct_threshold(stall[0], stall_pct))
            out.append(Resource(pcie_id, "nic_pcie", f"NIC {target.split(':', 1)[1]} PCIe 요청 정체", "pcie", "", (), "",
                                None, None, None, None, (sig,), tuple(made), False, False, False, tuple(made),
                                ("신호만(회선 바이트를 PCIe 사용률로 쓰지 않는다). rd·wr 는 요청 종류이지 TX·RX 방향이 아니다",), ()))
        if not made:
            unobserved.append((f"NIC {target} 회선", "물리 포트·netdev 바이트 열 없음"))

    # 소켓 메모리
    for s in topo.get("sockets") or []:
        sid = s["id"]
        sname = f"소켓{sid.split(':', 1)[1]}" if sid.startswith("socket:") else sid
        cols = tuple(c for m in ("dram_read", "dram_write") for c in run.find(m, target=sid, channel="memory"))
        if len(cols) < 2:
            unobserved.append((f"{sname} 메모리", "IMC 열 없음(지원 안 되는 CPU 이거나 권한)"))
            continue
        sp = spec.get(f"{sid}/dram") or {}
        out.append(Resource(rid("dram", sid), "dram", f"{sname} 메모리", "node", "", cols, cols[0].get("scope") or "",
                            sp.get("GBps"), "spec.json" if sp.get("GBps") else None, sp.get("kind"), None, (), (), True,
                            True, False, (), ("소켓 합. LLC 에서 끝난 장치 DMA(DDIO)는 안 보인다",), ()))

    # NVMe
    for d in devices:
        if d.get("kind") != "nvme":
            continue
        bdf, cap = d["id"], link_cap(d)
        temp = tuple(run.find("temperature", target=bdf))
        for direction, label in (("read", "읽기"), ("write", "쓰기")):
            cols = tuple(c for c in run.find(direction, target=bdf, channel="link") if c.get("unit") == "GBps")
            if not cols:
                continue
            qd, io = run.find(f"{direction}_qdepth", target=bdf), run.find(f"{direction}_iops", target=bdf)
            sigs = (Signal("지연 ms(큐 깊이/IOPS)", (qd[0], io[0]), "rel", nvme_rel, 0.0, "latency_ms"),) if qd and io else ()
            rated = (spec.get(f"nvme:{bdf}/{direction}") or {}).get("GBps")
            other = rid("nvme", bdf, "write" if direction == "read" else "read")
            out.append(Resource(rid("nvme", bdf, direction), "nvme", f"{names.get(bdf) or 'NVMe ' + bdf} {label}", "node", direction, cols,
                                cols[0].get("scope") or "", cap, "topology link cap_GBps" if cap else None,
                                "physical_upper_bound" if cap else None, rated, sigs, (other,), True, False, False, (),
                                ("반대 방향 부하도 컨트롤러 안에서 겨룰 수 있다",), temp))

    # CPU 집합(분석 때 피해의 일한 집합으로 정한다)
    psi = tuple(run.find("psi_cpu_some", target="node"))
    if psi:
        out.append(Resource(rid("cpu", "task_set"), "cpu", "CPU 집합(피해 작업)", "node", "", (), "", None, None, None,
                            None, (Signal("PSI cpu some %", psi, "rel", psi_rel, _pct_threshold(psi[0], psi_pct)),), (),
                            False, False, True, (), ("PSI 는 노드 전체다. 집합 겹침은 배치상 공유 가능성",), ()))
    else:
        unobserved.append(("CPU 압박", "psi_cpu_some 열 없음"))
    return out, unobserved


def numerator(idx, res, a, b, step=1000):
    """자원 행의 분자 칸 목록(Cell). 분자가 없으면 None."""
    from .regrid import regrid_sum
    return regrid_sum(idx, list(res.cols), a, b, step) if res.cols else None


def signal_values(idx, sig, a, b, step=1000):
    """위치 신호의 칸별 값. 열이 여럿이면 칸마다 값이 있는 것 중 최댓값, latency_ms 는 큐 깊이 / IOPS × 1000
    (IOPS 가 0 이거나 없으면 None: 지연을 정의할 수 없다)."""
    from .regrid import regrid
    parts = [[c.value for c in regrid(idx, col, a, b, step)] for col in sig.cols]
    if sig.derive == "latency_ms":
        qd, io = parts
        return [q / i * 1000 if q is not None and i else None for q, i in zip(qd, io)]
    out = []
    for xs in zip(*parts):
        v = [x for x in xs if x is not None]
        out.append(max(v) if v else None)
    return out


SET_SIG = "CPU 집합 사용률 %"


def cpuset_busy(idx, run, cpus, a, b, step=1000):
    """CPU 집합의 칸별 평균 사용률(%) — kernel 채널 cpu_each(CPU 하나하나의 busy 코어 0~1)에서. 집합의 CPU 가운데
    90% 이상에 값이 있는 칸만. 열이 없으면 None."""
    from .regrid import regrid
    cols = [c for c in run.find("cpu_busy_each") if c.get("target", "").startswith("cpu:")
            and int(c["target"][4:]) in cpus]
    if not cols:
        return None
    parts = [[x.value for x in regrid(idx, c, a, b, step)] for c in cols]
    out = []
    for xs in zip(*parts):
        v = [x for x in xs if x is not None]
        out.append(100 * sum(v) / len(v) if len(v) >= 0.9 * len(cols) else None)
    return out
