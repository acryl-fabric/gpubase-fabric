# Copyright 2026 ACRYL Inc. and the JONATHAN GPUBASE Fabric contributors
# SPDX-License-Identifier: MPL-2.0
#
# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""장치 쪽 바이트 카운터(제조사 중립, root 불필요).

- NVMe: /sys/block/<이름공간>/stat 의 읽은·쓴 섹터 × 512. 블록 계층이 처리한 데이터만 센다
  (명령·메타데이터는 빠진다, 범위 block_payload). 읽기 = 장치 → 호스트.
  같은 파일의 요청 칸(범위 block_requests, iostat 와 같은 원천):
  - read_iops·write_iops: 끝난 요청 수(초당).
  - read_qdepth·write_qdepth: 끝난 요청들의 처리 시간 합(ms)의 증가 / 경과 시간 = 평균 처리 중 요청 수(리틀의
    법칙). 처리 시간은 요청이 블록 계층에 들어온 때부터 끝날 때까지다(커널 큐 대기 + 장치). 요청이 끝날 때
    더해지므로 창보다 긴 요청은 끝난 창에 몰린다.
  - 평균 지연(ms) = qdepth / iops × 1000 (iostat r_await·w_await). 열로 두지 않고 페이지·요약이 계산한다.
    요청이 없는 창은 지연이 없다(빈 값).
  처리 시간 칸은 커널이 32비트로 내보내 2^32 ms 마다 감긴다(큐 깊이 32 면 약 1.5일). 읽을 때 풀어 쓴다.
- NIC: /sys/class/net/<인터페이스>/statistics/{rx,tx}_bytes. 커널 네트워크 스택을 지난 프레임 바이트
  (범위 netdev_frames). RDMA 트래픽은 대부분 여기에 잡히지 않는다(rnic 채널). 수신 = 장치 → 호스트.

같은 장치의 이름공간은 합하고, 다기능 장치의 기능별 값이나 PF·VF 는 합하지 않는다.

NVMe 온도(묶음 nvme_temp, 두 모드 모두 5초): 컨트롤러 hwmon 의 temp1(Composite, °C, root 불필요). 장치가 뜨거워져
스스로 속도를 낮추는지 볼 단서다(실험에서 같은 NVMe 가 실행 도중 지연이 두 배로 오른 적이 있다). 읽을 때마다
드라이버가 장치에 SMART 로그를 묻는 관리 명령을 보내므로 0.1초마다 읽지 않는다. 경고 온도(temp1_max)는 시작 때
dims.limit 에 남긴다.
"""
import re

from .base import Availability, Channel, Field, Snapshot

PCI_DEVICES = "/sys/bus/pci/devices"
TEMP_MS = 5000

SECTOR = 512
GB = 1e9
# stat 칸(0부터): 0 읽기 완료, 2 읽은 섹터, 3 읽기 처리 시간(ms), 4 쓰기 완료, 6 쓴 섹터, 7 쓰기 처리 시간(ms)
BLK_FIELDS = (0, 2, 3, 4, 6, 7)
TICKS = (3, 7)
WRAP = 1 << 32
# (지표, 칸, 단위, scale, 방향, 범위, 설명)
NVME = (("read", 2, "GBps", SECTOR / GB, "to_host", "block_payload", "읽은 섹터"),
        ("write", 6, "GBps", SECTOR / GB, "from_host", "block_payload", "쓴 섹터"),
        ("read_iops", 0, "per_s", 1.0, "to_host", "block_requests", "읽기 완료 수"),
        ("write_iops", 4, "per_s", 1.0, "from_host", "block_requests", "쓰기 완료 수"),
        ("read_qdepth", 3, "reqs", 1e-3, "to_host", "block_requests", "읽기 처리 시간 합(ms)"),
        ("write_qdepth", 7, "reqs", 1e-3, "from_host", "block_requests", "쓰기 처리 시간 합(ms)"))


def _namespaces(names):
    """다중 경로의 숨은 경로(nvme0c0n1)는 보이는 이름공간(nvme0n1)이 있으면 쓰지 않는다."""
    plain = [n for n in names if re.match(r"^nvme\d+n\d+$", n)]
    return plain or list(names)


class LinkChannel(Channel):
    name = "link"

    def __init__(self):
        self.ns = []        # (블록 장치, 대상 id)
        self.nets = []      # (인터페이스, 대상 id)
        self.temps = []     # (hwmon temp1_input 경로, 대상 id)
        self._wrap = {}     # (블록 장치, 칸) → (마지막 원본 값, 더할 값): 32비트 처리 시간 풀기

    def groups(self, mode):
        return {"link": 10, "nvme_temp": TEMP_MS}

    def _temp_probe(self, env, d):
        """NVMe 장치 → (temp1_input 경로, 경고 온도 °C 또는 None) 또는 (None, 이유)."""
        for ctrl in env.listdir(f"{PCI_DEVICES}/{d['id']}/nvme") or []:
            base = f"{PCI_DEVICES}/{d['id']}/nvme/{ctrl}"
            for hw in [h for h in env.listdir(base) or [] if h.startswith("hwmon")]:
                path = f"{base}/{hw}/temp1_input"
                st, text = env.read_status(path)
                if st == "ok" and text.lstrip("-").isdigit():
                    warn = env.read_int(f"{base}/{hw}/temp1_max")
                    return path, (warn / 1000 if warn and 0 < warn < 200_000 else None)
                return None, f"{path}: {st}"
        return None, "hwmon 없음(커널 NVMe hwmon 미지원)"

    def probe(self, env, topo, mode):
        fields, avail = [], []
        for d in topo["devices"]:
            if d["kind"] == "nvme":
                ok = []
                for ns in _namespaces(d.get("block_devices") or []):
                    st, text = env.read_status(f"/sys/block/{ns}/stat")
                    if st == "ok" and len(text.split()) >= 8:
                        ok.append(ns)
                    else:
                        avail.append(Availability(self.name, d["id"], "denied" if st == "denied" else "unsupported",
                                                  f"/sys/block/{ns}/stat: {st}"))
                path, info = self._temp_probe(env, d)
                if path:
                    self.temps.append((path, d["id"]))
                    fields.append(Field(self.name, "nvme_temp", d["id"], "temperature", "degC", "gauge", (f"hwmon:{path}",),
                                        calc="state", scale=1e-3, scope="nvme_composite",
                                        dims={"limit": info} if info else {}, source="NVMe hwmon temp1(Composite)",
                                        verified="documented", topo_ref=d["link"]))
                else:
                    avail.append(Availability(self.name, f"{d['id']}/temperature", "unsupported", info))
                if ok:
                    self.ns += [(n, d["id"]) for n in ok]
                    avail.append(Availability(self.name, d["id"], "ok"))
                    for metric, i, unit, scale, direction, scope, what in NVME:
                        fields.append(Field(self.name, "link", d["id"], metric, unit, "rate",
                                            tuple(f"blk:{n}:{i}" for n in ok), scale=scale, scope=scope,
                                            direction=direction, source=f"sysfs block stat {what}",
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
        if group == "nvme_temp":
            for path, target in self.temps:
                st, text = env.read_status(path)
                try:
                    values[f"hwmon:{path}"] = int(text)
                except (TypeError, ValueError):
                    fail[target] = "denied" if st == "denied" else "error"
            return Snapshot(t0, clock.now(), values, fail)
        for ns, target in self.ns:
            st, text = env.read_status(f"/sys/block/{ns}/stat")
            parts = text.split() if st == "ok" else []
            if len(parts) >= 8:
                for i in BLK_FIELDS:
                    v = int(parts[i])
                    if i in TICKS:
                        v = self._unwrap((ns, i), v)
                    values[f"blk:{ns}:{i}"] = v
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

    def _unwrap(self, key, raw):
        """32비트로 감기는 처리 시간 칸 → 줄지 않는 값. 절반 넘게 줄었을 때만 감긴 것으로 본다(그 밖은 리셋)."""
        last, add = self._wrap.get(key, (raw, 0))
        if raw < last and last - raw > WRAP // 2:
            add += WRAP
        self._wrap[key] = (raw, add)
        return raw + add
