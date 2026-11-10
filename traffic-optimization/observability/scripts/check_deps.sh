#!/usr/bin/env bash
# Copyright 2026 ACRYL Inc. and the JONATHAN GPUBASE Fabric contributors
# SPDX-License-Identifier: MPL-2.0
#
# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

# 1단계(전량 수집)에 필요한 도구가 있는지 확인하고, 없는 것의 설치 방법을 알려준다.
set -uo pipefail

ok=0; miss=0
chk() { # chk <표시명> <검사커맨드> <용도> <설치힌트>
  if eval "$2" >/dev/null 2>&1; then
    printf '  \033[32m✓\033[0m %-18s %s\n' "$1" "$3"; ok=$((ok+1))
  else
    printf '  \033[31m✗\033[0m %-18s %s\n' "$1" "$3"
    printf '      %s\n' "$4"; miss=$((miss+1))
  fi
}

echo "== 노드 외부 관측 =="
chk "ethtool"      "command -v ethtool"      "NIC pause/discard 카운터" \
    "apt install ethtool"
chk "mlx5 sysfs"   "ls /sys/class/infiniband/*/ports/1/hw_counters" "RoCE ECN/CNP/재전송 카운터" \
    "MLNX_OFED 또는 inbox mlx5_core 필요"
chk "perftest"     "command -v ib_write_bw" "RDMA 대역폭/지연 능동 측정" \
    "apt install perftest  (GDR은 --use_cuda 지원 빌드 필요)"
chk "mlxlink"      "command -v mlxlink"     "물리계층 BER/FEC (L1 배제용)" \
    "NVIDIA MFT 설치"

echo
echo "== 노드 내부 관측 =="
chk "Intel PCM"    "command -v pcm-iio || command -v pcm"  "IIO stack별 PCIe 대역폭" \
    "github.com/intel/pcm 빌드. Intel 서버 CPU 전용"
chk "IIO uncore"   "ls /sys/bus/event_source/devices/ | grep -q uncore_iio" "perf로 PCIe 대역폭" \
    "Intel ICX/SPR 이상 필요. perf_event_paranoid 조정 필요할 수 있음"
chk "lspci"        "command -v lspci"       "링크 폭/속도, MPS/MRRS, ACS" \
    "apt install pciutils"
chk "hwloc"        "command -v lstopo"      "노드 내부 토폴로지" \
    "apt install hwloc"
chk "numactl"      "command -v numactl"     "NUMA 바인딩 (경합 주입에 필요)" \
    "apt install numactl"

echo
echo "== GPU =="
chk "nvidia-smi"   "command -v nvidia-smi"  "GPU 상태, 토폴로지" \
    "NVIDIA 드라이버"
chk "DCGM"         "command -v dcgmi"       "PCIe/NVLink 프로파일링 지표" \
    "NVIDIA DCGM 설치 (datacenter-gpu-manager)"
chk "dcgm-exporter" "command -v dcgm-exporter" "Prometheus 연동" \
    "github.com/NVIDIA/dcgm-exporter"

echo
echo "== 통신 / 워크로드 =="
chk "nccl-tests"   "command -v all_reduce_perf || ls ./nccl-tests/build/all_reduce_perf" \
    "집합통신 벤치마크" "github.com/NVIDIA/nccl-tests 빌드"
chk "NCCL Inspector" "ls /usr/lib/x86_64-linux-gnu/libnccl-profiler*.so 2>/dev/null || ls ./libnccl-profiler*.so" \
    "communicator별 통신 프로파일" "NCCL 2.23+ 의 plugins/profiler/inspector 빌드"

echo
echo "== 경합 주입 =="
chk "fio"          "command -v fio"         "NVMe I/O 부하 생성" \
    "apt install fio"
chk "stress-ng"    "command -v stress-ng"   "메모리/CPU 부하 생성" \
    "apt install stress-ng"

echo
echo "----"
echo "가용 $ok개 / 누락 $miss개"
[ "$miss" -gt 0 ] && echo "누락 도구는 위 설치 힌트 참조. 전부 없어도 단계적으로 진행 가능하다."
exit 0
