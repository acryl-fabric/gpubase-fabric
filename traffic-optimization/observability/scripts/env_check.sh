#!/usr/bin/env bash
# Copyright 2026 ACRYL Inc. and the JONATHAN GPUBASE Fabric contributors
# SPDX-License-Identifier: MPL-2.0
#
# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

# 노드 스펙·토폴로지 실측 리포트(Markdown).
# 용법: env_check.sh [-o 출력파일]   (기본: 표준출력)
# sudo 불필요. 없는 도구는 건너뛴다.
set -uo pipefail

OUT=/dev/stdout
while getopts "o:h" opt; do
  case "$opt" in
    o) OUT="$OPTARG" ;;
    *) echo "용법: $0 [-o 출력파일]" >&2; exit 2 ;;
  esac
done

have() { command -v "$1" >/dev/null 2>&1; }

{
echo "# 하드웨어 실측 — $(hostname)"
echo
echo "- 측정 시각: $(date -Is)"
echo "- 커널: $(uname -r)"
echo "- 스크립트: \`scripts/env_check.sh\`"
echo

echo "## CPU / NUMA"
echo '```'
if have lscpu; then
  lscpu | grep -Ei "vendor id|model name|^cpu\(s\)|core\(s\) per socket|socket\(s\)|numa node|thread"
fi
echo '```'
echo
if have numactl; then
  echo '```'
  numactl -H 2>/dev/null | head -20
  echo '```'
  echo
fi

echo "## GPU"
if have nvidia-smi; then
  echo '```'
  nvidia-smi --query-gpu=index,name,pci.bus_id,pcie.link.gen.current,pcie.link.gen.max,pcie.link.width.current,pcie.link.width.max,memory.total \
    --format=csv 2>/dev/null
  echo '```'
  echo
  echo "### GPU-NIC 토폴로지"
  echo '```'
  nvidia-smi topo -m 2>/dev/null
  echo '```'
  echo
  echo "### NVLink"
  echo '```'
  nvidia-smi nvlink -s 2>/dev/null | head -20 || echo "(nvlink 조회 실패)"
  echo '```'
else
  echo "(nvidia-smi 없음)"
fi
echo

echo "## RDMA / RNIC"
if [ -d /sys/class/infiniband ]; then
  for ib in /sys/class/infiniband/*; do
    [ -e "$ib" ] || continue
    dev=$(basename "$ib")
    ll=$(cat "$ib/ports/1/link_layer" 2>/dev/null)
    rate=$(cat "$ib/ports/1/rate" 2>/dev/null)
    state=$(cat "$ib/ports/1/state" 2>/dev/null)
    fw=$(cat "$ib/fw_ver" 2>/dev/null)
    pci=$(basename "$(readlink -f "$ib/device")" 2>/dev/null)
    numa=$(cat "$ib/device/numa_node" 2>/dev/null)
    echo "- **$dev** — link_layer=\`$ll\` rate=\`$rate\` state=\`$state\` fw=\`$fw\` pci=\`$pci\` numa=\`$numa\`"
    for nd in "$ib"/device/net/*; do
      [ -e "$nd" ] || continue
      n=$(basename "$nd")
      if have ethtool; then
        sp=$(ethtool "$n" 2>/dev/null | grep -E "Speed|Link detected" | tr -d '\t' | tr '\n' ' ')
        echo "    - netdev \`$n\` — $sp"
      else
        echo "    - netdev \`$n\`"
      fi
    done
  done
else
  echo "(infiniband 장치 없음)"
fi
echo

echo "## PCI 장치 NUMA 배치 (GPU / NIC / NVMe)"
echo '```'
if have lspci; then
  for d in $(lspci -D 2>/dev/null | cut -d' ' -f1); do
    cls=$(lspci -s "${d#0000:}" 2>/dev/null | cut -d' ' -f2-)
    case "$cls" in
      *3D*|*VGA\ compatible*|*Ethernet*|*Infiniband*|*Non-Volatile*)
        nn=$(cat "/sys/bus/pci/devices/$d/numa_node" 2>/dev/null)
        echo "$d  numa=$nn  $cls" ;;
    esac
  done
fi
echo '```'
echo

echo "## 측정 인터페이스 가용성"
iio=$(ls /sys/bus/event_source/devices/ 2>/dev/null | grep -c "^uncore_iio" || true)
echo "- Intel IIO uncore PMU: **${iio:-0}개** \`(uncore_iio*)\` — 0이면 \`pcm-iio\`/\`perf uncore_iio\` 사용 불가"
amd=$(ls /sys/bus/event_source/devices/ 2>/dev/null | grep -c "amd_" || true)
echo "- AMD uncore PMU: ${amd:-0}개"
echo "- perf_event_paranoid: \`$(cat /proc/sys/kernel/perf_event_paranoid 2>/dev/null)\` (uncore 읽기에는 보통 -1 또는 CAP_PERFMON 필요)"
echo

echo "## 파생 판단"
# GPU가 붙은 NUMA 집합
gpu_numa=$(for d in $(lspci -D 2>/dev/null | grep -Ei "3D controller|VGA compatible" | cut -d' ' -f1); do
             cat "/sys/bus/pci/devices/$d/numa_node" 2>/dev/null; done | sort -u | tr '\n' ' ')
nic_numa=$(for ib in /sys/class/infiniband/*; do
             [ -e "$ib" ] && cat "$ib/device/numa_node" 2>/dev/null; done | sort -u | tr '\n' ' ')
nvme_numa=$(for d in $(lspci -D 2>/dev/null | grep -i "Non-Volatile" | cut -d' ' -f1); do
             cat "/sys/bus/pci/devices/$d/numa_node" 2>/dev/null; done | sort -u | tr '\n' ' ')
echo "- GPU NUMA: \`${gpu_numa:-?}\` / RNIC NUMA: \`${nic_numa:-?}\` / NVMe NUMA: \`${nvme_numa:-?}\`"
if [ -n "${gpu_numa// /}" ] && [ -n "${nic_numa// /}" ]; then
  if [ "${gpu_numa// /}" = "${nic_numa// /}" ]; then
    echo "- → GPU와 RNIC이 **같은 NUMA**. 크로스소켓 경로가 기본이 아니다."
  else
    echo "- → GPU와 RNIC이 **다른 NUMA**. 모든 GPUDirect RDMA가 크로스소켓(UPI/xGMI)을 건넌다."
  fi
fi
if [ -n "${nvme_numa// /}" ] && [ "${nvme_numa// /}" = "${nic_numa// /}" ]; then
  echo "- → NVMe가 RNIC과 같은 NUMA. **NVMe I/O로 노드 내 경합을 주입할 수 있다.**"
fi
echo
echo "## 경합 주입 수단 체크리스트 (수동 판단)"
echo
echo "- [ ] 노드 내: GPU H2D/D2H 부하"
echo "- [ ] 노드 내: NVMe I/O 부하 (RNIC과 같은 NUMA일 때 유효)"
echo "- [ ] 노드 내: RNIC 다중 포트 동시 부하 (포트들이 PIX일 때 유효)"
echo "- [ ] 노드 내: 크로스소켓 강제 (GPU/NIC이 다른 NUMA일 때 자동 성립)"
echo "- [ ] 노드 외: 링크 속도 하향 (\`ethtool -s\`)"
echo "- [ ] 노드 외: 다중 QP incast"
echo "- [ ] 노드 외: 스위치 포트 shaping (스위치 경유 시에만)"
} > "$OUT"

[ "$OUT" = /dev/stdout ] || echo "완료 → $OUT" >&2
