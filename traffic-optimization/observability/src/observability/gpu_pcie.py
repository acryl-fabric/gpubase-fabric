# Copyright 2026 ACRYL Inc. and the JONATHAN GPUBASE Fabric contributors
# SPDX-License-Identifier: MPL-2.0
#
# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""
gpu_pcie — per-GPU PCIe rx/tx(MB/s) 수집기 (nvidia-smi dmon 기반).

왜 nvidia-smi dmon 인가:
  GPU 의 PCIe 송수신을 양방향으로 주는 채널이다. *2 실측(2026-08-02): NVML
  nvmlDeviceGetPcieThroughput 은 ~0 을 반환(불안정)했고, `nvidia-smi dmon -s t` 의 rxpci/txpci 는
  로더(28.6 GB/s)와 일치(32000 MB/s)했다. (*1 은 nvidia-smi 도 불신 — 노드별 이식성 결과.)
  당시에는 uncore IIO free-running 이 GPU D2H 를 못 잡는다고 봤지만, 현재 버전의 pcie_pathmon 으로
  다시 재면(2026-11, *2) bw_in 이 GPU→호스트 복사량과 맞는다. IIO 로는 그 한 방향만 보인다.

용법:  python -m observability.gpu_pcie --csv results/gpu_pcie.csv --secs 30 [-i 1]
       spine(lib_spine) 과 병렬로 돌려 ts 로 merge → 토폴로지 GPU 노드 오버레이.
"""
import argparse, subprocess, sys, time

from .nvidia import gpu_bus_map, parse_dmon_line

def main():
    ap = argparse.ArgumentParser(prog="python -m observability.gpu_pcie",
                                 description="nvidia-smi 기반 GPU PCIe 수집기(1초 단위)")
    ap.add_argument("--csv")
    ap.add_argument("--secs", type=float, default=30)
    ap.add_argument("-i", "--interval", type=int, default=1)  # dmon -d, 초(최소 1)
    args = ap.parse_args()

    busmap = gpu_bus_map()
    f = open(args.csv, "w") if args.csv else sys.stdout
    f.write("ts,gpu,bus,rxpci_MBps,txpci_MBps\n")
    p = subprocess.Popen(["nvidia-smi", "dmon", "-s", "t", "-d", str(args.interval)],
                         stdout=subprocess.PIPE, text=True)
    t0 = time.time()
    try:
        for line in p.stdout:
            r = parse_dmon_line(line)
            if r is None:
                continue
            g, rx, tx = r
            f.write(f"{time.strftime('%Y-%m-%dT%H:%M:%S')},{g},{busmap.get(g,'?')},{rx},{tx}\n")
            f.flush()
            if time.time() - t0 > args.secs:
                break
    finally:
        p.terminate()
        if args.csv:
            f.close()

if __name__ == "__main__":
    main()
