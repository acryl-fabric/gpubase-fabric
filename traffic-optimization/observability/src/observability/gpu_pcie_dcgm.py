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

전제: DCGM 설치, nv-hostengine 실행 중. 연결하지 못하면 안내를 내고 종료 코드 2 로 끝난다.
      A100 지원, 일부 신형 GPU N/A.

⚠️ DCGM PROF_PCIE_*_BYTES 값은 **bytes/초(rate)**다(디스플레이 -d 와 무관하게 일정).
   → MB/s = raw/1e6.  (display interval 로 나누면 안 됨 — 실측 검증 2026-08-05.)
⚠️ 시간해상도: -d 로 10ms 표시는 되나 PROF 지표의 **실효 해상도는 ~200-300ms**
   (트랜지언트 상승/하강이 ~2-3 샘플에 걸침). nvidia-smi(1s 하한)보단 훨씬 낫지만 진짜 10ms는 아님.

출력 CSV: ts,gpu,bus,rxpci_MBps,txpci_MBps   (gpu_pcie.py 와 동일 스키마 → merge_timeseries 호환)
  ts  = ms 해상도 ISO8601 (%Y-%m-%dT%H:%M:%S.mmm)

용법: python -m observability.gpu_pcie_dcgm --csv out.csv --ms 100 --secs 20
"""
import argparse, subprocess, sys, time

from .nvidia import dcgm_rates, gpu_bus_map
from .timestamps import ts_ms


HOST_ENGINE_HINT = ("DCGM 호스트 엔진(nv-hostengine)에서 값을 받지 못했다. 실행 중인지 확인한다:\n"
                    "  systemctl status nvidia-dcgm    (시작: sudo systemctl start nvidia-dcgm)")


def _watch(lines, seen):
    """dcgmi 출력을 그대로 넘기면서 GPU 줄 수와 오류 줄을 기록한다.
    dcgmi 는 연결 실패를 표준출력에 "Error: ..." 로 쓰고 끝난다."""
    for line in lines:
        s = line.strip()
        if s.startswith("Error"):
            seen["errors"].append(s)
        elif s.startswith("GPU "):
            seen["gpu"] += 1
        yield line


def main():
    ap = argparse.ArgumentParser(prog="python -m observability.gpu_pcie_dcgm",
                                 description="DCGM GPU PCIe 수집기(서브초)")
    ap.add_argument("--csv")
    ap.add_argument("--ms", type=int, default=100, help="샘플 간격(ms). DCGM 하한 확인용")
    ap.add_argument("--secs", type=float, default=30)
    ap.add_argument("--skip-first", type=int, default=1, help="누적 첫 샘플 스킵(GPU당)")
    args = ap.parse_args()

    busmap = gpu_bus_map()
    try:
        # -e 1009,1010 → 출력 열: PCITX(1009), PCIRX(1010) (실측 헤더 순서)
        p = subprocess.Popen(["dcgmi", "dmon", "-e", "1009,1010", "-d", str(args.ms)],
                             stdout=subprocess.PIPE, text=True)
    except FileNotFoundError:
        print("dcgmi 를 찾을 수 없다. NVIDIA DCGM(datacenter-gpu-manager)을 설치한다.", file=sys.stderr)
        sys.exit(2)
    f = None        # 첫 값이 올 때 연다: 값을 하나도 못 받으면 헤더뿐인 파일을 남기지 않는다
    seen = {"gpu": 0, "errors": []}
    t0 = time.time()
    try:
        for g, rx, tx in dcgm_rates(_watch(p.stdout, seen), args.skip_first):   # MB/s, 첫 누적·N/A 제외
            if f is None:
                f = open(args.csv, "w") if args.csv else sys.stdout
                f.write("ts,gpu,bus,rxpci_MBps,txpci_MBps\n")
            f.write(f"{ts_ms()},{g},{busmap.get(g,'?')},{rx:.1f},{tx:.1f}\n")
            f.flush()
            if time.time() - t0 > args.secs:
                break
    finally:
        p.terminate()
        if f is not None and args.csv:
            f.close()
    if seen["errors"] or not seen["gpu"]:
        for e in seen["errors"]:
            print(f"dcgmi: {e}", file=sys.stderr)
        print(HOST_ENGINE_HINT, file=sys.stderr)
        sys.exit(2)


if __name__ == "__main__":
    main()
