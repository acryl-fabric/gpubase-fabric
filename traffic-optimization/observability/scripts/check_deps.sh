#!/usr/bin/env bash
# Copyright 2026 ACRYL Inc. and the JONATHAN GPUBASE Fabric contributors
# SPDX-License-Identifier: MPL-2.0
#
# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

# 관측 툴이 쓰는 도구와 권한을 점검한다. sudo 는 쓰지 않는다.
# 용법: check_deps.sh
#   필수 항목이 모두 있으면 종료 코드 0, 하나라도 빠지면 1.
#   채널 항목은 없어도 0 이다(그 채널의 값만 수집하지 못한다).
#   PYTHON=<인터프리터> 로 점검할 Python 을 바꾼다(기본: 컴포넌트의 .venv, 없으면 python3).
# 점검 대상이 아닌 외부 명령(cat, grep 등)에 기대지 않도록 bash 내장 기능만 쓴다.
set -uo pipefail

ROOT="${CHECK_DEPS_ROOT:-}"          # 테스트용: /proc 과 /sys 앞에 붙는 경로
case "${BASH_SOURCE[0]}" in
  */*) HERE="${BASH_SOURCE[0]%/*}" ;;
  *)   HERE="." ;;
esac

PY="${PYTHON:-}"
if [ -z "$PY" ]; then
  if [ -x "$HERE/../.venv/bin/python" ]; then PY="$HERE/../.venv/bin/python"; else PY=python3; fi
fi

req_ok=0; req_miss=0; ch_ok=0; ch_miss=0

# 이름 칸을 화면 폭 18칸으로 채운다. printf 의 %-18s 는 바이트로 세서, 한글(1글자 3바이트,
# 화면 2칸)이 든 이름 줄은 설명이 앞으로 밀린다. 바이트 값으로 글자의 폭을 센다(locale 무관).
pad() { # pad <변수 이름> <글자열> <칸>
  local LC_ALL=C s=$2 w=0 i b
  for ((i = 0; i < ${#s}; i++)); do
    printf -v b '%d' "'${s:i:1}"
    ((b < 0)) && b=$((b + 256))
    if ((b < 0x80)); then w=$((w + 1))        # ASCII
    elif ((b >= 0xE0)); then w=$((w + 2))     # 3·4바이트 글자의 첫 바이트(한글 등 넓은 글자)
    elif ((b >= 0xC0)); then w=$((w + 1))     # 2바이트 글자의 첫 바이트
    fi                                        # 이어지는 바이트(0x80~0xBF)는 폭이 없다
  done
  printf -v "$1" '%s%*s' "$s" $(($3 > w ? $3 - w : 0)) ''
}

need() { # need <이름> <검사 명령> <용도> <없을 때 할 일>
  local name; pad name "$1" 18
  if eval "$2" >/dev/null 2>&1; then
    printf '  \033[32m✓\033[0m %s %s\n' "$name" "$3"; req_ok=$((req_ok+1))
  else
    printf '  \033[31m✗\033[0m %s %s\n' "$name" "$3"
    printf '      %s\n' "$4"; req_miss=$((req_miss+1))
  fi
}

channel() { # channel <이름> <검사 명령> <수집하는 것> <없을 때 빠지는 것>
  local name; pad name "$1" 18
  if eval "$2" >/dev/null 2>&1; then
    printf '  \033[32m✓\033[0m %s %s\n' "$name" "$3"; ch_ok=$((ch_ok+1))
  else
    printf '  \033[33m-\033[0m %s %s\n' "$name" "$3"
    printf '      %s\n' "$4"; ch_miss=$((ch_miss+1))
  fi
}

python_ok() { "$PY" -c 'import sys; raise SystemExit(sys.version_info < (3, 10))'; }

# 시스템 전체 perf 이벤트(uncore 포함)는 root, perf_event_paranoid<=0, 또는 perf 에 준
# CAP_PERFMON 중 하나가 있어야 열린다. 마지막 경우는 설정값으로 알 수 없어 짧게 실행해 본다.
perf_allowed() {
  [ "$EUID" -eq 0 ] && return 0
  local p=""
  [ -r "$ROOT/proc/sys/kernel/perf_event_paranoid" ] && p=$(<"$ROOT/proc/sys/kernel/perf_event_paranoid")
  [ -n "$p" ] && [ "$p" -le 0 ] && return 0
  perf stat -a -e cpu-clock --timeout 50
}

echo "== 필수 =="
need "Python >= 3.10"  "python_ok"               "패키지 실행 ($PY)" \
     "Python 3.10 이상으로 빌드한다: make PYTHON=<python3.10 이상의 경로> build"
need "perf"            "command -v perf"         "uncore 카운터(PCIe 경로, 메모리, UPI) 읽기" \
     "apt install linux-tools-\$(uname -r) (배포판의 perf 패키지)"
need "perf 권한"       "perf_allowed"            "시스템 전체 이벤트를 열 수 있는 권한" \
     "perf 실행 파일(Ubuntu: /usr/lib/linux-tools/\$(uname -r)/perf)에 sudo setcap cap_perfmon+ep, 또는 sudo sysctl kernel.perf_event_paranoid=-1(모든 사용자에게 적용)"
need "lspci"           "command -v lspci"        "장치 이름" \
     "apt install pciutils"
need "nvidia-smi"      "command -v nvidia-smi"   "GPU 목록과 PCI 버스 주소" \
     "NVIDIA 드라이버 설치"
need "dcgmi"           "command -v dcgmi"        "GPU PCIe 송수신량(서브초)" \
     "NVIDIA DCGM 설치 (datacenter-gpu-manager)"
need "DCGM 호스트 엔진" "dcgmi discovery -l"      "dcgmi 가 nv-hostengine 에 연결되는지" \
     "nv-hostengine 을 켠다: sudo systemctl start nvidia-dcgm"

echo
echo "== 채널 (없으면 그 값만 수집하지 못한다) =="
channel "IIO PMU"      "compgen -G '$ROOT/sys/devices/uncore_iio_free_running_*'" \
        "PCIe 경로별 대역폭" \
        "Intel Xeon(Skylake-SP 이후) 전용. 없으면 pcie_pathmon·lib_spine 이 경로를 찾지 못한다"
channel "IMC PMU"      "compgen -G '$ROOT/sys/devices/uncore_imc_[0-9]*'" \
        "메모리 대역폭" \
        "Intel 서버 CPU 전용. 없으면 mem.read/mem.write 가 0 으로 나온다"
channel "UPI PMU"      "compgen -G '$ROOT/sys/devices/uncore_upi_*'" \
        "소켓 간(UPI) 대역폭" \
        "2소켓 이상의 Intel 서버 CPU 전용. 없으면 upi.tx 가 0 으로 나온다"
channel "RDMA 카운터"  "compgen -G '$ROOT/sys/class/infiniband/*/ports/*/hw_counters'" \
        "RNIC 의 out_of_buffer, CNP, ECN, 재전송 카운터" \
        "RDMA 장치가 없거나 드라이버가 hw_counters 를 내지 않는다. mlx.* 열이 빠진다"
channel "ethtool"      "command -v ethtool"      "pause 프레임 카운터" \
        "apt install ethtool. 없으면 pfc.* 열이 빠진다"
channel "prometheus_client" "'$PY' -c 'import prometheus_client'" \
        "pcie_pathmon --prometheus 내보내기" \
        "pip install '.[prometheus]'. 없으면 --prometheus 만 쓸 수 없다"

echo
echo "----"
echo "필수 $req_ok/$((req_ok+req_miss)) · 채널 $ch_ok/$((ch_ok+ch_miss))"
if [ "$req_miss" -gt 0 ]; then
  echo "필수 항목이 빠져 있다. 위 안내대로 준비한 뒤 다시 실행한다."
  exit 1
fi
exit 0
