# Copyright 2026 ACRYL Inc. and the JONATHAN GPUBASE Fabric contributors
# SPDX-License-Identifier: MPL-2.0
#
# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""NVIDIA 도구(nvidia-smi, dcgmi) 출력 파서 — gpu_pcie, gpu_pcie_dcgm, mon_watch 공용."""
import re
import subprocess

_DCGM_ROW = re.compile(r"GPU\s+(\d+)\s+(\S+)\s+(\S+)")


def parse_bus_map(text):
    """`nvidia-smi --query-gpu=index,pci.bus_id --format=csv,noheader` 출력 → {index: bus_id}."""
    m = {}
    for line in text.splitlines():
        p = [x.strip() for x in line.split(",")]
        if len(p) == 2:
            m[p[0]] = p[1]
    return m


def gpu_bus_map():
    out = subprocess.run(["nvidia-smi", "--query-gpu=index,pci.bus_id",
                          "--format=csv,noheader"], capture_output=True, text=True).stdout
    return parse_bus_map(out)


def dcgm_rates(lines, skip_first=1):
    """`dcgmi dmon -e 1009,1010` 출력 줄들 → (gpu, rx_MBps, tx_MBps) 를 차례로 낸다.

    열 순서는 PCITX(1009), PCIRX(1010) (실측 헤더 순서). PROF_PCIE_*_BYTES 값은
    bytes/초(rate)라 MB/s = raw/1e6 (display 간격 -d 로 나누지 않는다).
    GPU별 첫 skip_first 개(누적값)는 버리고, N/A(미지원 GPU)는 건너뛴다.
    """
    seen = {}
    for line in lines:
        s = line.strip()
        if not s or s.startswith("#") or s.startswith("ID"):
            continue
        m = _DCGM_ROW.match(s)
        if not m:
            continue
        g, tx_s, rx_s = m.groups()
        n = seen.get(g, 0)
        seen[g] = n + 1
        if n < skip_first:
            continue
        try:
            tx = float(tx_s) / 1e6
            rx = float(rx_s) / 1e6
        except ValueError:
            continue
        yield g, rx, tx


def parse_dmon_line(line):
    """`nvidia-smi dmon -s t` 한 줄 → (gpu, rx_MBps, tx_MBps). 헤더·형식이 다른 줄은 None."""
    if line.startswith("#"):
        return None
    parts = line.split()
    if len(parts) < 3:
        return None
    try:
        return parts[0], float(parts[1]), float(parts[2])
    except ValueError:
        return None
