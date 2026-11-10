# Copyright 2026 ACRYL Inc. and the JONATHAN GPUBASE Fabric contributors
# SPDX-License-Identifier: MPL-2.0
#
# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""
gpu_pcie_dcgm — DCGM 기반 GPU PCIe rx/tx 수집기 (nvidia-smi dmon 완전 대체, 서브초 지원).

왜 DCGM인가:
  nvidia-smi dmon 은 -d 하한이 1초라 서브초 불가. DCGM(dcgmi dmon)은 -d 가 ms 단위라
  10~500ms 샘플링 가능. 프로파일 필드 1009=PCIE_TX_BYTES, 1010=PCIE_RX_BYTES(구간당 바이트).

전제: nv-hostengine 데몬 실행 중(없으면 `nv-hostengine` 로 시작). A100 지원, 일부 신형 GPU N/A.

⚠️ DCGM PROF_PCIE_*_BYTES 값은 **bytes/초(rate)**다(디스플레이 -d 와 무관하게 일정).
   → MB/s = raw/1e6.  (display interval 로 나누면 안 됨 — 실측 검증 2026-08-05.)
⚠️ 시간해상도: -d 로 10ms 표시는 되나 PROF 지표의 **실효 해상도는 ~200-300ms**
   (트랜지언트 상승/하강이 ~2-3 샘플에 걸침). nvidia-smi(1s 하한)보단 훨씬 낫지만 진짜 10ms는 아님.

출력 CSV: ts,gpu,bus,rxpci_MBps,txpci_MBps   (gpu_pcie.py 와 동일 스키마 → merge_timeseries 호환)
  ts  = ms 해상도 ISO8601 (%Y-%m-%dT%H:%M:%S.mmm)

용법: python -m observability.gpu_pcie_dcgm --csv out.csv --ms 100 --secs 20
"""
import argparse, re, subprocess, sys, time


def gpu_bus_map():
    out = subprocess.run(["nvidia-smi", "--query-gpu=index,pci.bus_id",
                          "--format=csv,noheader"], capture_output=True, text=True).stdout
    m = {}
    for line in out.splitlines():
        p = [x.strip() for x in line.split(",")]
        if len(p) == 2:
            m[p[0]] = p[1]
    return m


def ts_ms():
    t = time.time()
    return time.strftime("%Y-%m-%dT%H:%M:%S", time.localtime(t)) + f".{int((t % 1) * 1000):03d}"


def main():
    ap = argparse.ArgumentParser(description="DCGM GPU PCIe 수집기(서브초)")
    ap.add_argument("--csv")
    ap.add_argument("--ms", type=int, default=100, help="샘플 간격(ms). DCGM 하한 확인용")
    ap.add_argument("--secs", type=float, default=30)
    ap.add_argument("--skip-first", type=int, default=1, help="누적 첫 샘플 스킵(GPU당)")
    args = ap.parse_args()

    busmap = gpu_bus_map()
    interval_s = args.ms / 1000.0
    f = open(args.csv, "w") if args.csv else sys.stdout
    f.write("ts,gpu,bus,rxpci_MBps,txpci_MBps\n")

    # -e 1009,1010 → 출력 열: PCITX(1009), PCIRX(1010) (실측 헤더 순서)
    p = subprocess.Popen(["dcgmi", "dmon", "-e", "1009,1010", "-d", str(args.ms)],
                         stdout=subprocess.PIPE, text=True)
    t0 = time.time()
    seen = {}
    try:
        for line in p.stdout:
            s = line.strip()
            if not s or s.startswith("#") or s.startswith("ID"):
                continue
            m = re.match(r"GPU\s+(\d+)\s+(\S+)\s+(\S+)", s)
            if not m:
                continue
            g, tx_s, rx_s = m.group(1), m.group(2), m.group(3)
            n = seen.get(g, 0); seen[g] = n + 1
            if n < args.skip_first:        # 누적 첫 샘플 버림
                continue
            try:
                tx = float(tx_s) / 1e6   # PROF_PCIE_*_BYTES = bytes/초(rate) → MB/s
                rx = float(rx_s) / 1e6
            except ValueError:
                continue                    # N/A (미지원 GPU)
            f.write(f"{ts_ms()},{g},{busmap.get(g,'?')},{rx:.1f},{tx:.1f}\n")
            f.flush()
            if time.time() - t0 > args.secs:
                break
    finally:
        p.terminate()
        if args.csv:
            f.close()


if __name__ == "__main__":
    main()
