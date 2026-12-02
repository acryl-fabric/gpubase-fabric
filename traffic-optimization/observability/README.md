# observability

> 네트워크–PCIe 통합 관측 모니터링 툴과 병목 원인 분류 모듈

| 항목 | 내용 |
|---|---|
| 계층 (Layer) | `traffic-optimization` |
| 담당 기관 (Owner) | 아주대학교 산학협력단 (`@acryl-fabric/fabric-ajou`) |
| 개발 연차 (Year) | 1차 |
| 계획서상 산출물명 (Deliverable) | 통합 관측 모니터링 툴 소스코드 (1차), 병목 원인 분류 모듈 소스코드 (1차) |
| 상태 (Status) | 1차년도 개발 중. 통합 관측 모니터링 툴은 반입됨, 병목 원인 분류 모듈은 반입 예정 (12월 제출) |

## 개요 (Overview)

GPU 노드 한 대에서 **노드 안쪽(PCIe 경로, 메모리, 소켓 간 링크)과 바깥쪽(RNIC, 패브릭)의 지표를 같은 시간축으로** 모으는 도구 모음이다.

RDMA 학습·추론이 느려졌을 때 원인은 노드 안(GPU와 NIC이 함께 쓰는 PCIe 경로, 메모리, 소켓 간 링크)에 있을 수도 있고 패브릭(혼잡, 역압)에 있을 수도 있다. 패브릭 카운터만 봐서는 둘을 가를 수 없어서, 장치별 PCIe 링크 사용률과 패브릭 카운터를 한 시점에 나란히 놓는 것이 이 도구의 목적이다. 같은 폴더에 들어올 병목 원인 분류 모듈이 이 출력을 입력으로 쓴다.

- 노드에서 실행하는 도구이고 배포 대상 서비스가 아니다(`Dockerfile`, `chart/` 없음).
- 읽기 전용이다. 장치나 스위치의 설정을 바꾸지 않는다.
- 다른 컴포넌트를 import하지 않는다. 결과는 CSV 파일과 Prometheus 지표로 내보낸다. `api/` 계약은 아직 없다.

### 도구

| 실행 | 하는 일 |
|---|---|
| `python -m observability.pcie_pathmon` | PCIe 장치(GPU, NIC, NVMe)를 CPU의 IIO stack에 대응시키고, 경로별 대역폭과 링크 용량 대비 사용률을 보여 준다. 토폴로지 트리, CSV, Prometheus 내보내기 |
| `python -m observability.lib_spine` | 한 시간 창에 맞춘 통합 행을 수집한다: PCIe 경로, 메모리, 소켓 간(UPI) 대역폭과 그 창 동안 늘어난 RNIC·pause 카운터 |
| `python -m observability.gpu_pcie_dcgm` | DCGM으로 GPU별 PCIe 송수신량을 1초보다 짧은 간격으로 수집한다 |
| `python -m observability.gpu_pcie` | 같은 값을 `nvidia-smi dmon`으로 1초 간격으로 수집한다 |
| `python -m observability.merge_timeseries` | 위 수집기들의 CSV를 벽시계 버킷으로 합친다 |
| `python -m observability.mon_watch` | 위 지표를 터미널에서 실시간으로 본다 |
| `scripts/check_deps.sh` | 필요한 도구와 권한을 점검한다. 필수 항목이 빠지면 종료 코드 1 |
| `scripts/env_check.sh` | 노드 사양과 장치 배치를 Markdown으로 낸다. 호스트명이 들어가므로 결과를 저장소에 올리지 않는다 |

### 무엇을 어디서 읽는가

| 관측 대상 | 읽는 곳 | 도구 | 단위 |
|---|---|---|---|
| 장치 → 호스트 방향 PCIe 대역폭 (NIC 수신, NVMe 읽기, GPU → 호스트 복사) | Intel IIO free-running 카운터 `bw_in` (`perf stat`) | `pcie_pathmon`, `lib_spine` | GB/s |
| GPU의 PCIe 송수신 | DCGM 프로파일링 필드 1009·1010 (`dcgmi dmon`), 또는 `nvidia-smi dmon -s t` | `gpu_pcie_dcgm`, `gpu_pcie`, `mon_watch` | MB/s |
| 메모리 대역폭 | Intel IMC `cas_count_read`·`cas_count_write` | `lib_spine` | GB/s |
| 소켓 간 링크 | Intel UPI 송신 flit 수 × 7.111 B | `lib_spine`, `pcie_pathmon --topo` | GB/s (상대값) |
| RNIC | `/sys/class/infiniband/<장치>/ports/<포트>/hw_counters`의 `out_of_buffer`, CNP·ECN, 재전송 계열 | `lib_spine` | 창 동안의 증가량 |
| pause 프레임 | `ethtool -S` 출력 중 이름에 `pause`가 들어간 카운터 | `lib_spine` | 창 동안의 증가량 |
| 링크 용량, NUMA, 장치 배치 | sysfs (`max_link_speed`, `max_link_width`, `numa_node`) | `pcie_pathmon` | GB/s |

방향 표기는 두 가지가 섞여 있으니 주의한다.

- PCIe 경로의 `in`은 **장치 → 호스트**(NIC 수신, NVMe 읽기), `out`은 호스트 → 장치다.
- GPU의 `rxpci`·`txpci`는 **GPU 쪽에서 본** 값이다. `txpci`가 GPU → 호스트, `rxpci`가 호스트 → GPU다.

링크 용량은 카드와 슬롯 중 느린 쪽의 최대 속도로 계산한다(예: Gen4 x16은 31.5 GB/s). 유휴 상태에서 낮아진 현재 속도는 쓰지 않는다.

## 빌드·실행 (Build & Run)

### 준비

- Linux, Python 3.10 이상
- `perf`와 시스템 전체 이벤트를 열 수 있는 권한: root, `kernel.perf_event_paranoid` ≤ 0, 또는 `perf` 실행 파일의 `CAP_PERFMON`
- `lspci`(pciutils), `nvidia-smi`
- NVIDIA DCGM: `dcgmi`가 있고 `nv-hostengine`이 실행 중이어야 한다. DCGM이 없는 경우는 지원하지 않는다
- 채널별로 더 필요한 것: Intel Xeon의 uncore PMU(IIO, IMC, UPI), RDMA 장치, `ethtool`

`scripts/check_deps.sh`가 위 항목을 한 번에 점검한다.

### 빌드와 테스트

```bash
make build   # .venv 를 만들고 패키지를 설치한다
make test    # 하드웨어 없이 도는 테스트 (tests/)
```

기본 `python3`가 3.10보다 낮으면 인터프리터를 지정한다.

```bash
make PYTHON=/path/to/python3.12 build test
```

### 실행

```bash
scripts/check_deps.sh

# 장치와 IIO stack 대응, 링크 용량 (perf 권한 없이 된다)
.venv/bin/python -m observability.pcie_pathmon --discover
# 토폴로지 트리에 현재 대역폭을 겹쳐 본다
.venv/bin/python -m observability.pcie_pathmon --topo --once
# 1초마다 경로별 대역폭
.venv/bin/python -m observability.pcie_pathmon --watch -i 1

# 통합 행을 30초 동안 CSV 로 (RDMA 장치는 자동으로 찾는다)
.venv/bin/python -m observability.lib_spine --csv spine.csv -i 0.5 --duration 30
# GPU PCIe 송수신을 100 ms 간격으로 30초
.venv/bin/python -m observability.gpu_pcie_dcgm --csv gpu.csv --ms 100 --secs 30
# 두 CSV 를 0.5초 버킷으로 합친다
.venv/bin/python -m observability.merge_timeseries --spine spine.csv --gpu gpu.csv --out merged.csv --bucket 0.5

# 터미널에서 실시간으로 보기 (Ctrl-C 로 종료)
.venv/bin/python -m observability.mon_watch --mode all
```

Prometheus로 내보내려면 `prometheus_client`를 설치한 뒤 포트를 준다. 지표는 `gpubase_fabric_pcie_path_bw_in_gbps`, `gpubase_fabric_pcie_path_bw_out_gbps`(라벨 `label`, `bdf`), `gpubase_fabric_pcie_path_util_pct`(라벨 `label`, `bdf`, `dir`)이고 장치 경로마다 한 계열이다. 서버는 인증이 없어서 기본으로 이 노드 안(`127.0.0.1`)에서만 열린다. 다른 노드의 Prometheus가 가져가게 하려면 `--prometheus-addr 0.0.0.0`처럼 주소를 주고, 방화벽으로 접근 범위를 제한한다.

```bash
.venv/bin/python -m pip install -e '.[prometheus]'
.venv/bin/python -m observability.pcie_pathmon --prometheus 9105
```

### 환경변수

| 변수 | 뜻 | 기본값 |
|---|---|---|
| `GPUBASE_FABRIC_IB_DEV` | RNIC 카운터를 읽을 RDMA 장치. 빈 값이면 읽지 않는다 | 자동 탐지(포트가 ACTIVE인 장치 우선) |
| `GPUBASE_FABRIC_IB_PORT` | RDMA 포트 번호 | `1` |
| `GPUBASE_FABRIC_NETDEV` | pause 카운터를 읽을 네트워크 인터페이스. 빈 값이면 읽지 않는다 | RDMA 장치의 인터페이스 |
| `GPUBASE_FABRIC_INTERVAL` | `lib_spine`의 수집 간격(초) | `0.2` |
| `GPUBASE_FABRIC_UPI_MULT` | UPI flit 하나를 몇 바이트로 볼지 | `7.111` |
| `GPUBASE_FABRIC_IIO_SCALE_FIX` | IIO scale 보정 계수. `1`이면 보정하지 않는다 | `8` |

### 출력 형식

타임스탬프는 노드의 로컬 시각이다(`2026-08-05T12:00:00` 또는 ms까지 `…:00.123`).

| 출력 | 열 |
|---|---|
| `pcie_pathmon --csv` | `ts, label, bdf, stack, port, in_gbps, out_gbps, cap_gbps` (장치마다 한 행) |
| `lib_spine --csv` | `ts, tag`, 장치마다 `pcie.<label>.<bdf>.in`·`.out`(GB/s), `mem.read`, `mem.write`, `upi.tx`(GB/s), `mlx.<카운터>`, `pfc.<카운터>`(창 동안의 증가량). 이미 있는 파일에 덧붙일 때는 그 파일의 헤더 순서를 따른다 |
| `gpu_pcie_dcgm --csv`, `gpu_pcie --csv` | `ts, gpu, bus, rxpci_MBps, txpci_MBps` |
| `merge_timeseries --out` | 버킷 시작 시각 `ts`, `lib_spine`의 수치 열(버킷 안 중앙값 또는 평균), GPU마다 `gpu.<bus>.rx_GBps`·`tx_GBps` |

## IIO scale 보정

Ice Lake·Sapphire Rapids 계열 CPU의 IIO `bw_in` 카운터는 32바이트마다 1씩 오른다. 리눅스 커널은 2025년 4월 수정(`perf/x86/intel/uncore: Fix the scale of IIO free running counters on SNR/ICX/SPR`) 전까지 이 CPU에도 단위를 4바이트로 알려 줬고, 그런 커널에서는 `perf` 값이 실제의 1/8로 나온다.

이 도구는 CPU 모델이 해당 계열이고 커널이 알려 주는 scale이 4바이트 값일 때만 `in` 값에 8을 곱한다. 수정된 커널과 Skylake-SP 계열(4바이트가 맞는 값)에서는 곱하지 않는다. 보정이 적용되면 `pcie_pathmon`의 머리줄, `lib_spine`의 표준오류, `mon_watch` 화면에 `IIO scale 보정 ×8`이 표시된다.

수정 전 커널(5.15)의 Ice Lake 2소켓 노드에서 NVMe를 직접 읽으며 확인한 값이다.

| 값의 출처 | 읽기 속도 |
|---|---|
| `fio`가 보고한 속도 | 2.552 GB/s |
| 블록 계층 통계 | 2.553 GB/s |
| 이 도구(IIO `bw_in`, 보정 적용) | 2.552 GB/s |
| 4바이트 단위로 세는 프로그래머블 IIO 이벤트 | 2.552 GB/s |

같은 노드에서 GPU → 호스트로 26.3 GB/s를 복사할 때도 보정된 값은 26.4 GB/s였다.

## 알려진 한계 (Known limits)

**지원 범위**

- PCIe 경로, 메모리, 소켓 간 대역폭은 Intel Xeon Scalable의 uncore PMU가 있어야 읽힌다. IIO PMU가 없는 노드(AMD, 클라이언트 CPU)에서는 `pcie_pathmon`과 `lib_spine`이 종료 코드 2로 끝난다.
- `perf`가 측정 간격보다 10초 넘게 끝나지 않거나 권한 거부가 아닌 이유로 실패하면, 또는 `ethtool -S`가 5초 안에 끝나지 않으면 `pcie_pathmon`과 `lib_spine`은 안내와 함께 종료 코드 2로 끝난다. 0으로 채운 행을 쓰며 계속하지 않는다.
- 실장비로 확인한 환경은 한 가지다: Ice Lake-SP 2소켓, 커널 5.15, perf 5.15, DCGM 4.2.2, NVIDIA A100, ConnectX-6(mlx5), Python 3.12. perf 권한은 `kernel.perf_event_paranoid=-1`로 확인했고 `CAP_PERFMON` 방식은 확인하지 않았다.
- Skylake-SP 계열에서 보정하지 않는 것은 커널 소스의 단위 정의를 따른 것이고 실장비로 확인하지는 않았다.
- PCIe 스위치나 PCI 브리지 아래에 있는 장치는 IIO stack을 찾지 못해 경로 목록에서 빠진다. 확인한 장비에는 PCIe 스위치가 없고, 빠지는 장치는 BMC 화면 장치 하나다.

**값을 읽을 때**

- IIO free-running 카운터에 `bw_out`이 없는 CPU(Ice Lake 등)에서는 호스트 → 장치 방향이 보이지 않는다. 이때 `out` 열의 0은 "트래픽 없음"이 아니라 "볼 수 없음"이다. GPU의 양방향 값은 DCGM에서 온다.
- GPU의 `txpci`·`rxpci`(DCGM)는 PCIe 헤더까지 센 값이고 IIO `in`은 데이터만 센 값이라 서로 다르다. GPU → 호스트로 26.3 GB/s를 복사할 때 IIO `in`은 26.4 GB/s, DCGM `txpci`는 29.7 GB/s였다(약 13% 큼). 작은 전송이 많은 2-GPU 학습 중에는 차이가 약 30%였다. 링크 용량은 헤더를 포함한 전송량의 상한이므로, 용량 대비 사용률은 DCGM 값으로 볼 때 더 높게 나온다.
- IIO 값은 stack 단위의 합이다. 같은 stack에 달린 장치들(예: NIC의 두 포트)은 같은 값을 보이므로 행끼리 더하면 중복된다.
- 링크 용량(`cap`)은 장치 쪽 최대 폭으로만 계산한다. 카드가 그보다 좁은 슬롯에 꽂혀 있으면 용량이 실제보다 크게, 사용률은 작게 나온다.
- perf 권한이 없으면 `lib_spine`은 경고를 내고 PCIe·메모리·UPI 값을 0으로 기록한다. 0과 "수집하지 못함"이 구분되지 않는다.
- `upi.tx`는 flit 수에 보정하지 않은 계수를 곱한 값이라 상대 비교에만 쓴다.
- 장치가 호스트 메모리에 쓴 데이터는 DDIO 때문에 캐시로 먼저 들어가서 `mem.write`에 그만큼 나타나지 않을 수 있다.
- 포트가 전역 pause로 설정돼 있으면 `pfc.*` 열에 잡히는 것은 우선순위별 PFC가 아니라 전역 pause 카운터다.

**시간 해상도**

- `lib_spine`과 `pcie_pathmon`은 샘플마다 `perf`를 새로 실행한다. 행 간격은 `-i`보다 길다(`-i 0.5`에서 약 0.77초).
- DCGM은 `--ms 10`도 받지만 프로파일링 값이 실제로 바뀌는 간격은 200~300 ms 정도다.
- `nvidia-smi dmon`은 첫 값이 나오기까지 10초쯤 걸린다. `gpu_pcie`를 다른 수집기와 함께 쓸 때는 먼저 띄워 둔다.
- DCGM의 GPU별 첫 샘플은 누적값이다. `gpu_pcie_dcgm`은 버리지만 `mon_watch`는 시작 직후 한 번 그대로 보여 준다.
- 타임스탬프가 로컬 시각이라, 여러 노드의 CSV를 합치려면 시계와 시간대가 맞아 있어야 한다.

## 테스트 (Tests)

`make test`는 GPU, RDMA NIC, uncore PMU가 없는 러너에서 돈다. sysfs는 임시 폴더의 가짜 트리로, `perf`·`lspci`·`ethtool`·`nvidia-smi`·`dcgmi` 출력은 기록해 둔 텍스트로 대신한다. 자세한 내용은 [tests/README.md](tests/README.md).

## 라이선스 (License)

[MPL-2.0](https://github.com/acryl-fabric/gpubase-fabric/blob/main/LICENSE).
모든 소스 파일 상단에 MPL-2.0 헤더가 필요합니다 ([hack/boilerplate](https://github.com/acryl-fabric/gpubase-fabric/tree/main/hack/boilerplate)).
