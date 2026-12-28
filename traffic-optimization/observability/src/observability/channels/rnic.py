# Copyright 2026 ACRYL Inc. and the JONATHAN GPUBASE Fabric contributors
# SPDX-License-Identifier: MPL-2.0
#
# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""RDMA 포트 카운터.

- IB 표준 카운터 /sys/class/infiniband/<장치>/ports/<포트>/counters: port_{rcv,xmit}_{data,packets}.
  data 는 4바이트 단위라 ×4 가 바이트다. RoCE 에서 어떤 트래픽이 여기에 들어가는지는 실장비로 확인하기
  전까지 미검증이다(범위 rdma_port_data). 32비트 카운터가 꽉 차면(2^32−1) 값을 비운다.
- hw_counters: 뜻·방향이 문서로 확인된 항목만 공통 이름으로 낸다(지금은 mlx5 표만). 프로파일 모드에서는
  표에 없는 항목도 원본 이름(hw.<이름>)으로 낸다(미검증). hw_counters/lifespan 은 카운터가 아니라 값을
  캐시하는 시간(ms)이라 읽지 않고, 각 hw 필드의 dims.cache_ms 로 남긴다. 그보다 자주 읽으면 같은 값이 나온다.
- 표에 없는 원본 카운터(프로파일)는 따로 묶어(rnic_raw) 1초마다 읽는다. 카운터 하나를 읽을 때마다 펌웨어에
  묻기 때문이다(시험 노드: 카운터 72개에 약 6 ms). ACTIVE 가 아닌 포트는 읽지 않는다.
"""
from .base import Availability, Channel, Field, Snapshot

SYS_IB = "/sys/class/infiniband"
GB = 1e9
SATURATED = 2 ** 32 - 1
NOT_COUNTERS = {"lifespan"}

# 공통 이름 → (mlx5 원본, 뜻)
MLX5_HW = {
    "cnp_sent": ("np_cnp_sent", "수신 측(NP)으로서 보낸 CNP"),
    "cnp_handled": ("rp_cnp_handled", "송신 측(RP)으로서 처리한 CNP"),
    "ecn_marked_rx": ("np_ecn_marked_roce_packets", "받은 ECN 표시 RoCE 패킷"),
    "rx_no_buffer": ("out_of_buffer", "수신 WQE 부족으로 버린 패킷"),
    "rx_out_of_sequence": ("out_of_sequence", "순서가 어긋난 수신 패킷"),
    "ack_timeout": ("local_ack_timeout_err", "ACK 타임아웃(재전송 유발)"),
    "rx_write_requests": ("rx_write_requests", "받은 RDMA WRITE 요청"),
    "rx_read_requests": ("rx_read_requests", "받은 RDMA READ 요청"),
    "rx_atomic_requests": ("rx_atomic_requests", "받은 RDMA ATOMIC 요청"),
}
STANDARD = (("rx", "port_rcv_data", "to_host", "GBps", 4 / GB), ("tx", "port_xmit_data", "from_host", "GBps", 4 / GB),
            ("rx_packets", "port_rcv_packets", "to_host", "per_s", 1.0),
            ("tx_packets", "port_xmit_packets", "from_host", "per_s", 1.0))


class RnicChannel(Channel):
    name = "rnic"

    def __init__(self):
        self.reads = []     # (묶음, 대상 id, 경로, 키)

    def groups(self, mode):
        return {"rnic": 10, "rnic_raw": 1000}

    def probe(self, env, topo, mode):
        fields, avail = [], []
        funcs = {d["id"]: d for d in topo["devices"]}
        for p in topo.get("rdma_ports", []):
            target, base = p["id"], f"{SYS_IB}/{p['device']}/ports/{p['port']}"
            d = funcs.get(p["function"], {})
            state = env.read(f"{base}/state") or ""
            if state and "ACTIVE" not in state:
                avail.append(Availability(self.name, target, "disabled", f"포트가 활성이 아니다({state})"))
                continue
            ref = d.get("link")
            got = 0
            for metric, name, direction, unit, scale in STANDARD:
                if env.read_int(f"{base}/counters/{name}") is None:
                    continue
                key = f"{target}:{name}"
                self.reads.append(("rnic", target, f"{base}/counters/{name}", key))
                fields.append(Field(self.name, "rnic", target, metric, unit, "rate", (key,), scale=scale,
                                    scope="rdma_port_data" if unit == "GBps" else None, direction=direction,
                                    source=f"IB counters/{name}", verified="unverified", topo_ref=ref))
                got += 1
            hw = set(env.listdir(f"{base}/hw_counters") or []) - NOT_COUNTERS
            cache = env.read_int(f"{base}/hw_counters/lifespan")
            cache_dims = {"cache_ms": cache} if cache is not None else {}
            mapped = set()
            if d.get("driver") == "mlx5_core":
                for common, (orig, meaning) in MLX5_HW.items():
                    if orig in hw:
                        key = f"{target}:hw:{orig}"
                        self.reads.append(("rnic", target, f"{base}/hw_counters/{orig}", key))
                        fields.append(Field(self.name, "rnic", target, common, "count", "increment", (key,),
                                            calc="increment", source=f"mlx5 hw_counters/{orig}", verified="documented",
                                            dims={"meaning": meaning, **cache_dims}, topo_ref=ref))
                        mapped.add(orig)
                        got += 1
            if mode == "profile":
                for orig in sorted(hw - mapped):
                    key = f"{target}:hw:{orig}"
                    self.reads.append(("rnic_raw", target, f"{base}/hw_counters/{orig}", key))
                    fields.append(Field(self.name, "rnic_raw", target, f"hw.{orig}", "count", "increment", (key,),
                                        calc="increment", source=f"hw_counters/{orig}", verified="unverified",
                                        dims=dict(cache_dims), topo_ref=ref))
                    got += 1
            avail.append(Availability(self.name, target, "ok" if got else "unsupported",
                                      "" if got else f"{base}: 읽을 카운터가 없다"))
        return fields, avail

    def read(self, env, group, clock):
        t0 = clock.now()
        values, fail = {}, {}
        for g, target, path, key in self.reads:
            if g != group:
                continue
            st, text = env.read_status(path)
            try:
                v = int(text)
            except (TypeError, ValueError):
                fail[target] = "denied" if st == "denied" else "error"
                continue
            if v == SATURATED and "/counters/" in path:
                fail[target] = "error"      # 32비트 표준 카운터가 꽉 찼다
                continue
            values[key] = v
        return Snapshot(t0, clock.now(), values, fail)
