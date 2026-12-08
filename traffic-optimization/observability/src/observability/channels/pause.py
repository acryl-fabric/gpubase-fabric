# Copyright 2026 ACRYL Inc. and the JONATHAN GPUBASE Fabric contributors
# SPDX-License-Identifier: MPL-2.0
#
# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""NIC 드라이버 통계에서 흐름 제어(pause·PFC), 물리 포트 바이트(mlx5, 전체와 우선순위별), NIC 의 PCIe·수신 버퍼 정체(mlx5).

PCIe·버퍼 정체(mlx5, 드라이버 문서 기준, 시험 노드 두 곳에서 이름 확인): NIC 가 호스트(PCIe)로 내보내는 요청이
크레딧이 없어 멈춘 비율과 수신 버퍼 압박이다. 외부 네트워크가 아니라 노드 안 PCIe 쪽이 NIC 를 막는지 가른다.
- outbound_pci_stalled_rd·_wr: 최근 1초 동안 읽기(non-posted)·쓰기(posted) 요청이 크레딧 부족으로 멈춘 시간
  비율(%). 누적이 아니라 NIC 가 매초 갱신하는 수준값이라 gauge 로 그 순간 값을 낸다(읽기 주기도 1초라 빠지는 초가
  거의 없다).
- outbound_pci_stalled_rd_events·_wr_events: 위 비율이 30% 를 넘은 초의 수(증가량).
- outbound_pci_buffer_overflow: PCIe 버퍼가 넘쳐 버린 패킷(펌웨어에 따라 없다).
- rx_buffer_passed_thres_phy: 포트 수신 버퍼가 85% 를 넘은 횟수, rx_discards_phy·tx_discards_phy: 버퍼가 없어 버린
  패킷(증가량). RDMA 수신 WQE 부족(out_of_buffer)은 rnic 채널이 따로 낸다.

`ethtool -S` 와 같은 값을 ioctl 로 읽는다(HostEnv.ethtool_stats). 드라이버마다 이름이 달라 표로
정규화한다: 방향(rx/tx), 범위(전역 global / 우선순위 N / PHY 의 모든 제어 프레임 all), 종류(frames /
transitions / events), xon·xoff. 표에 없는 이름은 버린다. mlx5·ixgbe 행은 드라이버 문서와 두 시험 노드의 실제
이름으로 맞췄고, igc 행은 녹화한 이름으로만 맞췄다(미검증).

흐름 제어로 멈춘 시간(mlx5 `*_pause_duration`, µs 누적): 창 동안 늘어난 µs / 경과 초 → 멈춘 시간의 비율(%)로 낸다
(지표 `<방향>_global_pause_time`, `<방향>_prio<N>_pause_time`). rx 는 상대가 보낸 pause 로 우리 송신이 멈춘 시간,
tx 는 우리가 상대를 멈추게 한 시간이다. 단위는 드라이버 문서(µs)를 따르고, 시험 노드 두 대에서 보낸 쪽 tx 와 받은
쪽 rx 의 증가량이 같고 한 번 멈춤이 약 18 µs 로 그럴듯한 것을 확인했다(독립 기준과의 대조는 없음).

비용: mlx5 는 큐별 통계까지 수천 개를 모아 한 번 읽는 데 약 11 ms 가 걸린다(시험 노드 실측, 5779 개). 켜진
인터페이스마다 코어 하나의 약 1% 다. 상시·프로파일 모두 1초마다 읽는다(정체 게이지가 최근 1초 값이라 5초마다 읽으면
5초 중 4초를 못 본다). 링크가 꺼진(operstate=down) 인터페이스는 읽지 않는다.

인터페이스마다 따로 스레드에서 읽고 틱 공통 마감(deadline_s)을 둔다. 마감을 넘긴 인터페이스는 그 틱의
값이 비고(timeout), 그 읽기가 돌아올 때까지 건너뛴다(멈춘 ioctl 은 취소할 수 없다).
"""
import re
import threading

from .base import Availability, Channel, Field, Snapshot

GB = 1e9
MAX_PARALLEL = 4

# (드라이버, 정규식, 지표 이름 틀, 종류, 우선순위 틀, 검증 상태)
TABLE = [
    ("mlx5_core", r"^(rx|tx)_pause_ctrl_phy$", "{0}_pause_frames_all", "frames", "all", "documented"),
    ("mlx5_core", r"^(rx|tx)_global_pause$", "{0}_global_pause_frames", "frames", "global", "documented"),
    ("mlx5_core", r"^(rx|tx)_global_pause_transition$", "{0}_global_pause_transitions", "transitions", "global", "documented"),
    ("mlx5_core", r"^(rx|tx)_prio(\d)_pause$", "{0}_prio{1}_pause_frames", "frames", "{1}", "documented"),
    ("mlx5_core", r"^(rx|tx)_prio(\d)_pause_transition$", "{0}_prio{1}_pause_transitions", "transitions", "{1}", "documented"),
    ("mlx5_core", r"^(tx)_pause_storm_(warning|error)_events$", "{0}_pause_storm_{1}_events", "events", "all", "documented"),
    ("ixgbe", r"^(rx|tx)_flow_control_(xon|xoff)$", "{0}_global_{1}_frames", "frames", "global", "documented"),
    ("igc", r"^(rx|tx)_flow_control_(xon|xoff)$", "{0}_global_{1}_frames", "frames", "global", "unverified"),
    ("ixgbe", r"^(rx|tx)_pb_(\d)_(pxon|pxoff)$", "{0}_prio{1}_{2}_frames", "frames", "{1}", "documented"),
]
PHY_BYTES = {"mlx5_core": {"rx_bytes_phy": ("rx_phy", "to_host"), "tx_bytes_phy": ("tx_phy", "from_host")}}
# 우선순위별 포트 바이트(같은 읽기): 응용마다 트래픽 클래스(DSCP → 우선순위)를 달면 응용별 대역을 NIC 쪽에서 센다
PRIO_BYTES = {"mlx5_core": r"^(rx|tx)_prio(\d)_bytes$"}
# 흐름 제어로 멈춘 시간(µs 누적) → 창 동안 멈춘 비율(%): (드라이버, 정규식, 지표 틀, 우선순위 틀)
PAUSE_TIME = [("mlx5_core", r"^(rx|tx)_global_pause_duration$", "{0}_global_pause_time", "global"),
              ("mlx5_core", r"^(rx|tx)_prio(\d)_pause_duration$", "{0}_prio{1}_pause_time", "{1}")]
US_PER_S_TO_PCT = 1e-4        # µs/s → %(1e6 µs/s = 100%)


def classify_pause_time(driver, name):
    """pause 지속시간 이름 → (지표, dims) 또는 None."""
    for drv, pat, tmpl, prio in PAUSE_TIME:
        m = re.match(pat, name) if drv == driver else None
        if m:
            g = m.groups()
            return tmpl.format(*g), {"direction": g[0], "priority": prio.format(*g), "measure": "time"}
    return None
# NIC 의 PCIe·수신 버퍼 정체: 이름 → (지표, 단위, 종류)
NIC_HEALTH = {"mlx5_core": {
    "outbound_pci_stalled_rd": ("pcie_stalled_rd", "pct", "gauge"),
    "outbound_pci_stalled_wr": ("pcie_stalled_wr", "pct", "gauge"),
    "outbound_pci_stalled_rd_events": ("pcie_stalled_rd_events", "count", "increment"),
    "outbound_pci_stalled_wr_events": ("pcie_stalled_wr_events", "count", "increment"),
    "outbound_pci_buffer_overflow": ("pcie_buffer_overflow", "count", "increment"),
    "rx_buffer_passed_thres_phy": ("rx_buffer_over_85pct", "count", "increment"),
    "rx_discards_phy": ("rx_discards", "count", "increment"),
    "tx_discards_phy": ("tx_discards", "count", "increment"),
}}


def classify(driver, name):
    """드라이버 통계 이름 → (지표, dims, 검증 상태) 또는 None."""
    for drv, pat, tmpl, measure, prio, verified in TABLE:
        if drv != driver:
            continue
        m = re.match(pat, name)
        if m:
            g = m.groups()
            dims = {"direction": g[0], "priority": prio.format(*g), "measure": measure}
            if any(x in g for x in ("xon", "xoff", "pxon", "pxoff")):
                dims["xon_xoff"] = next(x for x in g if x in ("xon", "xoff", "pxon", "pxoff")).lstrip("p")
            return tmpl.format(*g), dims, verified
    return None


class PauseChannel(Channel):
    name = "pause"

    def __init__(self, deadline_s=0.5):
        self.deadline_s = deadline_s
        self.nets = []          # (인터페이스, 대상 id, [읽을 이름])
        self.busy = set()
        self._lock = threading.Lock()

    def groups(self, mode):
        return {"ethtool": 1000}

    def probe(self, env, topo, mode):
        fields, avail = [], []
        for d in topo["devices"]:
            if d["kind"] != "nic":
                continue
            drv = d.get("driver") or ""
            for nd in d.get("netdevs") or []:
                ifname = nd.split(":", 1)[1]
                if env.read(f"/sys/class/net/{ifname}/operstate") == "down":
                    avail.append(Availability(self.name, nd, "disabled", "링크가 꺼져 있다(operstate=down)"))
                    continue
                st, stats = env.ethtool_stats(ifname)
                if st != "ok":
                    avail.append(Availability(self.name, nd, "denied" if st == "denied" else "unsupported",
                                              f"ethtool 통계: {st}"))
                    continue
                keys = []
                for name in sorted(stats):
                    c = classify(drv, name)
                    if c:
                        metric, dims, verified = c
                        fields.append(Field("pause", "ethtool", nd, metric, "count", "increment", (f"eth:{ifname}:{name}",),
                                            calc="increment", dims=dims, source=f"{drv} ethtool {name}",
                                            verified=verified, topo_ref=d["link"]))
                        keys.append(name)
                    elif classify_pause_time(drv, name):          # 같은 읽기: 흐름 제어로 멈춘 시간(%)
                        metric, dims = classify_pause_time(drv, name)
                        fields.append(Field("pause", "ethtool", nd, metric, "pct", "rate", (f"eth:{ifname}:{name}",),
                                            calc="rate", scale=US_PER_S_TO_PCT, dims=dims,
                                            source=f"{drv} ethtool {name} (µs 누적, 드라이버 문서)",
                                            verified="documented", topo_ref=d["link"]))
                        keys.append(name)
                    elif name in NIC_HEALTH.get(drv, {}):        # 같은 읽기: NIC 의 PCIe·수신 버퍼 정체
                        metric, unit, kind = NIC_HEALTH[drv][name]
                        gauge = kind == "gauge"
                        fields.append(Field("pause", "ethtool", nd, metric, unit, kind, (f"eth:{ifname}:{name}",),
                                            calc="state" if gauge else "increment", scope="nic_pcie_rx_buffer",
                                            source=f"{drv} ethtool {name}", verified="documented", topo_ref=d["link"]))
                        keys.append(name)
                    elif PRIO_BYTES.get(drv) and re.match(PRIO_BYTES[drv], name):
                        direction, prio = re.match(PRIO_BYTES[drv], name).groups()
                        fields.append(Field("link", "ethtool", nd, f"{direction}_prio{prio}", "GBps", "rate",
                                            (f"eth:{ifname}:{name}",), scale=1 / GB, scope="phy_port_priority",
                                            direction="to_host" if direction == "rx" else "from_host",
                                            dims={"priority": prio}, source=f"{drv} ethtool {name}",
                                            verified="documented", topo_ref=d["link"]))
                        keys.append(name)
                    elif name in PHY_BYTES.get(drv, {}):          # 같은 읽기라 상시에도 비용이 없다
                        metric, direction = PHY_BYTES[drv][name]
                        fields.append(Field("link", "ethtool", nd, metric, "GBps", "rate", (f"eth:{ifname}:{name}",),
                                            scale=1 / GB, scope="phy_port_frames", direction=direction,
                                            source=f"{drv} ethtool {name}", verified="documented", topo_ref=d["link"]))
                        keys.append(name)
                if keys:
                    self.nets.append((ifname, nd, keys))
                avail.append(Availability(self.name, nd, "ok" if keys else "unsupported",
                                          "" if keys else f"드라이버 {drv or '?'} 의 흐름 제어 이름표가 없다"))
        return fields, avail

    def read(self, env, group, clock):
        t0 = clock.now()
        values, fail, results, threads = {}, {}, {}, {}
        sem = threading.Semaphore(MAX_PARALLEL)

        def work(ifname):
            with sem:
                try:
                    r = env.ethtool_stats(ifname)
                except Exception:      # 읽기 스레드가 죽어도 수집은 계속한다
                    r = ("error", {})
            results[ifname] = r
            with self._lock:
                self.busy.discard(ifname)

        for ifname, target, _ in self.nets:
            with self._lock:
                if ifname in self.busy:
                    fail[target] = "timeout"        # 지난 읽기가 아직 돌아오지 않았다
                    continue
                self.busy.add(ifname)
            th = threading.Thread(target=work, args=(ifname,), daemon=True)
            th.start()
            threads[ifname] = th
        end = t0 + self.deadline_s
        for ifname, th in threads.items():
            th.join(max(0.0, end - clock.now()))
        for ifname, target, keys in self.nets:
            if ifname not in threads:
                continue
            r = results.get(ifname)
            if r is None:
                fail[target] = "timeout"
                continue
            st, stats = r
            if st != "ok":
                fail[target] = "denied" if st == "denied" else "error"
                continue
            for k in keys:
                if k in stats:
                    values[f"eth:{ifname}:{k}"] = stats[k]
        return Snapshot(t0, clock.now(), values, fail)
