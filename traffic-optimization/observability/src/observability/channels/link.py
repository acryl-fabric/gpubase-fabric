# Copyright 2026 ACRYL Inc. and the JONATHAN GPUBASE Fabric contributors
# SPDX-License-Identifier: MPL-2.0
#
# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""장치 쪽 바이트 카운터(제조사 중립, root 불필요).

- NVMe: /sys/block/<이름공간>/stat 의 읽은·쓴 섹터 × 512. 블록 계층이 처리한 데이터만 센다
  (명령·메타데이터는 빠진다, 범위 block_payload). 읽기 = 장치 → 호스트.
- NIC: /sys/class/net/<인터페이스>/statistics/{rx,tx}_bytes. 커널 네트워크 스택을 지난 프레임 바이트
  (범위 netdev_frames). RDMA 트래픽은 대부분 여기에 잡히지 않는다(rnic 채널). 수신 = 장치 → 호스트.

같은 장치의 이름공간은 합하고, 다기능 장치의 기능별 값이나 PF·VF 는 합하지 않는다.
"""
import re

from .base import Availability, Channel, Field, Snapshot

SECTOR = 512
GB = 1e9


def _namespaces(names):
    """다중 경로의 숨은 경로(nvme0c0n1)는 보이는 이름공간(nvme0n1)이 있으면 쓰지 않는다."""
    plain = [n for n in names if re.match(r"^nvme\d+n\d+$", n)]
    return plain or list(names)


class LinkChannel(Channel):
    name = "link"

    def __init__(self):
        self.ns = []        # (블록 장치, 대상 id)
        self.nets = []      # (인터페이스, 대상 id)

    def groups(self, mode):
        return {"link": 10}

    def probe(self, env, topo, mode):
        fields, avail = [], []
        for d in topo["devices"]:
            if d["kind"] == "nvme":
                ok = []
                for ns in _namespaces(d.get("block_devices") or []):
                    st, text = env.read_status(f"/sys/block/{ns}/stat")
                    if st == "ok" and len(text.split()) >= 7:
                        ok.append(ns)
                    else:
                        avail.append(Availability(self.name, d["id"], "denied" if st == "denied" else "unsupported",
                                                  f"/sys/block/{ns}/stat: {st}"))
                if ok:
                    self.ns += [(n, d["id"]) for n in ok]
                    avail.append(Availability(self.name, d["id"], "ok"))
                    for metric, direction, i in (("read", "to_host", 2), ("write", "from_host", 6)):
                        fields.append(Field(self.name, "link", d["id"], metric, "GBps", "rate",
                                            tuple(f"blk:{n}:{i}" for n in ok), scale=SECTOR / GB,
                                            scope="block_payload", direction=direction, source="sysfs block stat",
                                            verified="measured", topo_ref=d["link"]))
            if d["kind"] == "nic":
                for nd in d.get("netdevs") or []:
                    name = nd.split(":", 1)[1]
                    if env.read(f"/sys/class/net/{name}/operstate") == "down":
                        avail.append(Availability(self.name, nd, "disabled", "링크가 꺼져 있다(operstate=down)"))
                        continue
                    base = f"/sys/class/net/{name}/statistics"
                    sts = {k: env.read_status(f"{base}/{k}_bytes")[0] for k in ("rx", "tx")}
                    if set(sts.values()) != {"ok"}:
                        bad = next(s for s in sts.values() if s != "ok")
                        avail.append(Availability(self.name, nd, "denied" if bad == "denied" else "unsupported",
                                                  f"{base}: {bad}"))
                        continue
                    self.nets.append((name, nd))
                    avail.append(Availability(self.name, nd, "ok"))
                    for metric, direction in (("rx", "to_host"), ("tx", "from_host")):
                        fields.append(Field(self.name, "link", nd, metric, "GBps", "rate", (f"net:{name}:{metric}",),
                                            scale=1 / GB, scope="netdev_frames", direction=direction,
                                            source="sysfs netdev statistics", verified="documented",
                                            topo_ref=d["link"]))
        return fields, avail

    def read(self, env, group, clock):
        t0 = clock.now()
        values, fail = {}, {}
        for ns, target in self.ns:
            st, text = env.read_status(f"/sys/block/{ns}/stat")
            parts = text.split() if st == "ok" else []
            if len(parts) >= 7:
                values[f"blk:{ns}:2"] = int(parts[2])
                values[f"blk:{ns}:6"] = int(parts[6])
            else:
                fail[target] = "denied" if st == "denied" else "error"
        for name, target in self.nets:
            for k in ("rx", "tx"):
                st, text = env.read_status(f"/sys/class/net/{name}/statistics/{k}_bytes")
                try:
                    values[f"net:{name}:{k}"] = int(text)
                except (TypeError, ValueError):
                    fail[target] = "denied" if st == "denied" else "error"
        return Snapshot(t0, clock.now(), values, fail)
