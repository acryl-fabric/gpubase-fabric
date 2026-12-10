# observability

> 네트워크–PCIe 통합 관측 모니터링 툴과 병목 원인 분류 모듈

| 항목 | 내용 |
|---|---|
| 계층 (Layer) | `traffic-optimization` |
| 담당 기관 (Owner) | 아주대학교 산학협력단 (`@acryl-fabric/fabric-ajou`) |
| 개발 연차 (Year) | 1차 |
| 계획서상 산출물명 (Deliverable) | 통합 관측 모니터링 툴 소스코드 (1차), 병목 원인 분류 모듈 소스코드 (1차) |
| 상태 (Status) | 1차년도 개발 중. 통합 관측 모니터링 툴과 병목 원인 분류 모듈(`predict`·`rank`)은 단일 명령 구조(`python -m observability`)로 개발 중 (12월 제출) |

## 개요 (Overview)

GPU 노드 한 대에서 **노드 안쪽(GPU·NIC·NVMe의 PCIe 링크, 소켓 메모리, CPU)과 바깥쪽(RDMA 포트, 흐름 제어, 혼잡 신호)의 지표를 같은 시간 격자로** 모은다.

RDMA 학습·추론이나 데이터 적재가 느려졌을 때 원인은 노드 안(GPU와 NIC이 함께 쓰는 PCIe 링크, 메모리, CPU)에 있을 수도 있고 패브릭에 있을 수도 있다. 겉 지표(처리량, GPU 사용률)만으로는 여러 원인이 같아 보인다. 그래서 PCIe 토폴로지 위에 장치별 링크 사용률과 패브릭 카운터를 한 시점에 나란히 놓는다. 병목 원인 분류 모듈(`predict`·`rank`)은 이 출력으로, 작업이 어떤 자원을 언제 얼마나 쓰는지와 같이 돌 때 먼저 볼 자원을 보인다.

- 노드에서 실행하는 도구이고 배포 대상 서비스가 아니다(`Dockerfile`, `chart/` 없음).
- 읽기 전용이다. 장치나 스위치의 설정을 바꾸지 않는다. 기본 채널은 root 없이 읽힌다.
- 표준 라이브러리만 쓴다. 다른 컴포넌트를 import하지 않는다. 결과는 실행 폴더(CSV·JSON)와 Prometheus 지표로 낸다. `api/` 계약은 아직 없다(출력 형식은 이 도구의 `v1alpha1`).

### 명령

모두 `python -m observability <명령>`이다.

| 명령 | 하는 일 |
|---|---|
| `topo` | sysfs PCI 트리로 PCIe 토폴로지를 만든다: 장치·브리지·링크(양 끝 최대 속도·폭과 용량), NUMA, 장치 쌍 관계(공유 링크, 소켓 간), 장치 이름(GPU는 `GPU0`처럼 nvidia-smi 번호, 없으면 bus 순서. NVMe는 커널 이름 `nvme0`. 화면에는 이름과 bus ID를 함께 쓰고, 키는 bus ID). 텍스트 트리, `--json`, `--html` |
| `probe` | 이 노드에서 수집할 수 있는 것을 점검한다. 채널마다 대상을 찾아 한 번 읽어 보고, 쓸 수 있는 것과 없는 이유(권한, 장치 없음, 링크 꺼짐)를 보인다 |
| `collect` | 틱 격자에 맞춰 채널들을 읽어 실행 폴더에 남긴다. 상시 모니터링(`always`)과 작업 프로파일(`profile`, `-- 명령`을 감쌈) 두 모드 |
| `watch` | `collect`와 같은 수집을 파일 없이 돌리며 터미널에 장치별 최근 값을 보인다 |
| `page` | 실행 폴더로 페이지를 그린다: 위에 토폴로지와 용량, 아래에 장치별 타임라인. 작업 프로파일은 표시한 구간마다 요약 표와 타임라인 |
| `summarize` | 실행 폴더의 열마다 구간 통계(평균·p50·p95·최대, 증가량, 관측 비율)와 링크 사용률을 `summary.json`으로 |
| `merge` | 여러 실행 폴더(보통 노드마다 하나)를 `tick_ms`로 맞대어 한 CSV로. 재집계는 하지 않는다 |
| `mark` | 작업 안에서 구간 표시(start·end·mark)와 누적 진행량(progress)을 남긴다(`PROF_MARK`) |
| `predict` | (병목 원인 분류) 작업마다 혼자 돌린 프로파일로 작업·단계별 자원 사용과, 둘 이상의 작업이 함께 쓰는 자원의 수요 합 / 사양을 `prediction.json`으로. 같이 돌리기 전의 주의 목록 |
| `rank` | (병목 원인 분류) 같이 돌린 상시 실행에서 피해 작업이 먼저 볼 자원 묶음과 근거를 `rank.json`으로. 대조 실행이 있으면 회복분, 두 노드면 상대 노드 흐름 제어 |

### 두 모드

| | 상시 모니터링 (`always`) | 작업 프로파일 (`profile`) |
|---|---|---|
| 쓰임 | 노드 상태를 계속 본다 | 한 작업을 감싸 실행하는 동안 모으고 나중에 본다 |
| 기본 간격 | 1초 | 0.1초 |
| 저장 | 최근 `--keep`초(기본 1800, 0이면 다)만 | 작업이 `PROF_MARK`로 구간을 표시했으면 표시한 구간(앞뒤 `--pre`·`--post` 여유)과 작업 전 기준 구간만, 아니면 작업 전체 |
| 페이지 | `--html`이면 주기적으로 다시 쓰는 최근 타임라인 | 끝날 때 한 장(구간마다 요약 표·타임라인) |
| 그 밖 | 같이 도는 작업들이 실행 폴더의 `marks.csv`에 구간·진행량을 남길 수 있다(저장 방식은 그대로) | 작업 카운터(task 채널), 작업이 쓴 CPU·메모리 노드(`run.json`의 `task.placement`), 작업 종료 코드를 그대로 돌려준다 |

### 병목 원인 분류 (`predict`·`rank`)

원인을 판정하지 않는다. 근본 원인 분석은 사람이 하고, 도구는 **경합인 자원이 있으면 무엇인가**와 **작업이 어떤 자원을 언제 얼마나 쓰는가**를 근거와 함께 보인다.

1. 작업마다 깨끗한 노드에서 혼자 프로파일을 남긴다(`collect -- 작업`, 작업은 `PROF_MARK`로 단계와 진행량을 표시).
2. `predict`: 작업·단계별 자원 사용(1초 칸 p50·p95·활동 시간, 배경 뺌)과 경합 자원 목록(같은 자원을 쓰는 작업들의 **단독 분위수의 합** / 사양, 동시 최악치). 용량은 측정하지 않고 사양만 쓴다: PCIe 링크·회선은 토폴로지, 소켓 메모리와 NVMe 정격은 관리자가 주는 `spec.json`(없으면 사용률 대신 수요 미달만).
3. 작업들을 같이 돌리며 상시 수집하고(작업들이 같은 실행 폴더의 `marks.csv`에 구간·진행량을 남김) `rank`로 본다. 자원 행은 (노드, 물리 자원, 방향)이고 위치 묶음은 네트워크 쪽(NIC 회선·흐름 제어) / PCIe 쪽(GPU 링크, NIC PCIe 요청 정체) / 노드 내부(소켓 메모리, NVMe, CPU 집합, GPU 연산 나눔)다.
   - 1초 칸마다 붐빔을 충족·미충족·미상으로 센다: 사용률 70% 이상이고 다른 쪽 몫이 있음, 위치 신호(NIC PCIe 정체 10%, 흐름 제어로 멈춘 시간 1%, NVMe 지연 1.5배, PSI, 피해 작업 CPU 집합의 사용률이 혼자 때의 3배 이상이고 20% 이상), 혼자 수요 합 대비 미달.
   - `predict`는 같은 NUMA 노드에 놓일 작업들의 상주 메모리 합이 노드 메모리를 넘으면 `capacity`로 알린다(묶이면 메모리 부족으로 종료). `rank`는 피해 GPU의 SM 활동이 크게 줄었는데 GPU 쪽 공유 근거가 없으면 증상 줄을 낸다(호스트 쪽 대기일 수 있음).
   - **노출도** = 충족 칸 / 판독 칸. 원인별 기여도 지표로 쓰지만 저하량을 쪼갠 값이 아니다.
   - "쓴다"의 기준은 노드의 유휴 잡음이다: 작업 없이 돌린 상시 실행(`predict --idle`, 여러 번 재면 그 중앙값)이나, 없으면 각 프로파일의 작업 전 기준 구간에서 잰 잡음(p99 − 중앙값)의 2배를 넘으면 쓴다. 사양 비율로 거르지 않으므로 조금이라도 쓰는 자원은 모두 후보다.
   - 피해 작업이 쓰고, 다른 작업도 쓴다는 근거(아는 작업의 혼자 프로파일, 또는 미설명 잔차)가 있는 자원만 **먼저 볼 묶음**에 든다. 근거가 비슷하면 여러 자원이 공동 우선이고, 상한 아래에서 수요 미달인 자원은 같은 경로 이웃과 함께 나온다. 근거가 "혼자 수요보다 덜 썼다(수요 미달)"뿐이고 용량의 절반도 안 쓰인 자원은, 직접 근거(위치 신호·사용률)가 있는 자원이 묶음에 있으면 빼고 "앞단 영향 가능"으로 적는다(앞단 병목으로 덜 쓴 결과일 수 있다). 묶음이 비면 참고 줄(압박 단서 등)을 보이고, 마지막 줄 "관측 자원으로 설명 안 됨"은 늘 둔다.
   - 확률 숫자와 저하 문턱은 쓰지 않는다. 혼자 대비 저하는 참고값이다.
   - 창마다 **작업별 표**를 함께 낸다. 피해와 함께 돈 아는 작업마다 혼자 프로파일의 자원 사용(쓰는 자원과 사양 대비 비율, 바쁜 코어, 상주 메모리), 이 창에서의 진행 변화(작업이 진행량을 남겼을 때), 먼저 볼 자원에서 그 작업의 혼자 몫(CPU는 피해 CPU 집합과 겹치는 작업만)이다. 옮길 작업과 자리는 이 표를 보고 관리자가 정한다.
4. 원인을 확정하려면 사람이 묶음의 자원 하나만 떼고 다시 돌린 대조 실행을 `--control`로 준다. 처리량·지연 회복분이 나온다.

```bash
$PY -m observability collect --mode profile --pre 10 --out runs/A -- python a.py   # 작업마다 혼자
$PY -m observability collect --mode profile --pre 10 --out runs/B -- python b.py
$PY -m observability collect --out runs/idle --duration 600                          # 작업 없이 10분(유휴 잡음)
$PY -m observability predict runs/A runs/B --spec spec.json --idle runs/idle        # → prediction.json
$PY -m observability collect --out runs/AB &                                         # 같이 돌리며 상시 수집
PROF_MARK=runs/AB/marks.csv python a.py & PROF_MARK=runs/AB/marks.csv python b.py
$PY -m observability rank prediction.json runs/AB --victim A                         # → rank.json
```

### 채널: 무엇을 어디서 읽는가

| 채널 | 관측 대상 | 읽는 곳 | 상시 / 프로파일 주기 |
|---|---|---|---|
| `link` | NVMe 읽기·쓰기 바이트, 초당 요청, 평균 처리 중 요청(큐 깊이, 지연 = 큐 깊이 / 초당 요청) | `/sys/block/<이름공간>/stat` | 1초 / 0.1초 |
| | NVMe 온도(경고 온도를 축으로) | 컨트롤러 hwmon `temp1` | 5초 / 5초 |
| | NIC netdev 바이트(커널 스택을 지난 프레임) | `/sys/class/net/<if>/statistics` | 1초 / 0.1초 |
| | NIC 물리 포트 바이트(mlx5, 모든 트래픽) | `ethtool -S`(ioctl) | 1초 / 1초 |
| | NIC 물리 포트 우선순위별 바이트(mlx5, 송수신 우선순위 0~7: 응용마다 트래픽 클래스를 달면 응용별 대역) | `ethtool -S`(ioctl, 같은 읽기) | 1초 / 1초 |
| `rnic` | RDMA 포트 바이트·패킷, CNP·ECN, 수신 버퍼 부족, 재전송 계열 | `/sys/class/infiniband/<장치>/ports/<포트>/(hw_)counters` | 1초 / 0.1초 |
| `pause` | pause·PFC 프레임(우선순위별, 드라이버별 이름 표), 흐름 제어로 멈춘 시간(%, mlx5: 받아서 멈춘 시간·보내서 멈추게 한 시간), mlx5 NIC의 PCIe 정체(최근 1초 %)·수신 버퍼 압박 | `ethtool -S`(ioctl) | 1초 / 1초 |
| `kernel` | PSI(cpu·memory·io), NUMA 할당, 소켓별 CPU 사용(코어 수), CPU 하나하나의 사용, 소켓별 CPU 클럭, NUMA 노드별 남은·쓴 메모리, NUMA별 장치 인터럽트, PCIe 링크 상태(현재 속도·폭, AER 오류) | `/proc`, `/sys` | 1초(클럭·노드 메모리 1초, 인터럽트·링크 30초) / 0.1초(클럭·노드 메모리 1초, 인터럽트 1초, 링크 5초) |
| `memory` | 소켓별 DRAM 읽기·쓰기 | Intel IMC free-running uncore(perf 이벤트) | 1초 / 0.1초 |
| `mbm` | L3 도메인별 메모리 대역(로컬·전체, 코어 요청만) | resctrl MBM(마운트돼 있을 때) | 1초 / 0.1초 |
| `gpu` | PCIe 송수신(헤더 포함), NVLink, SM·텐서·메모리 활동, 온도·전력·클럭·메모리 사용량(한도를 축으로) | DCGM(`dcgmi dmon`) | 0.5초 창 / 0.1초 창 |
| | GPU를 쓰는 연산 프로세스 수(같은 GPU를 나눠 쓰는 작업은 활동 지표로 잘 안 보인다) | `nvidia-smi --query-compute-apps` | 5초 / 5초 |
| `task` | 감싼 작업과 그 자식·스레드의 CPU 코어, 명령어·사이클, LLC 미스, 문맥 전환 | perf 이벤트(상속) | `-- 명령`일 때만 |

- 방향: 장치 쪽 값의 `to_host`는 장치 → 호스트(NIC 수신, NVMe 읽기), `from_host`는 호스트 → 장치다. GPU의 `pcie_to_host`는 **GPU에서 나가는** 방향이다(GPUDirect RDMA면 목적지가 NIC일 수 있다).
- 링크 용량은 양 끝 중 느린 쪽의 최대 속도·폭으로 계산한다(예: Gen4 x16은 방향당 31.5 GB/s). 유휴 상태에서 낮아진 현재 속도는 쓰지 않는다. NIC 바이트의 사용률 분모는 이더넷 회선 속도와 PCIe 용량 중 작은 쪽이다.
- 읽을 수 없는 채널·대상은 열이 없고 `run.json`의 `availability`에 이유가 남는다. 읽지 못한 창은 빈 칸이다(0으로 채우지 않는다).

## 빌드·실행 (Build & Run)

### 준비

- Linux, Python 3.10 이상
- GPU 채널: NVIDIA DCGM(`dcgmi`와 실행 중인 `nv-hostengine`). DCGM이 없는 경우는 지원하지 않는다
- `memory`·`task` 채널: perf 이벤트를 열 권한. root, `kernel.perf_event_paranoid`(task는 2 이하, 시스템 전체 uncore는 0 이하), 또는 실행 파일의 `CAP_PERFMON`
- 선택: `lspci`(장치 이름), `nvidia-smi`(GPU 세부), resctrl 마운트(`mbm`)

`probe`가 이 노드에서 무엇이 되는지 한 번에 보여 준다.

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
PY=.venv/bin/python
$PY -m observability probe                         # 무엇을 모을 수 있나
$PY -m observability topo --html topo.html          # PCIe 토폴로지

# 상시 모니터링: 1초 간격, 최근 30분만 남기고 페이지를 10초마다 다시 쓴다
$PY -m observability collect --out runs/mon --html mon.html

# 작업 프로파일: 0.1초 간격으로 작업을 감싸 실행하고, 끝나면 보고서 한 장
$PY -m observability collect --out runs/train --html train.html -- python train.py
#   작업 안에서 단계와 진행량을 표시하면 표시한 구간만 저장·요약한다
#   python -m observability mark start train
#   python -m observability mark progress train 1200 --unit steps
#   python -m observability mark end train

$PY -m observability summarize runs/train --from 2026-12-02T10:00:00Z --to 2026-12-02T10:05:00Z
$PY -m observability page runs/mon --html again.html
$PY -m observability merge runs/node1 runs/node2 --out both.csv
$PY -m observability watch                          # 터미널 실시간 화면
```

Prometheus로 내보내려면 `collect`에 포트를 준다. 최신 행의 값 열마다 `gpubase_fabric_<채널>_<지표>_<단위>` 게이지(라벨 `target`과 우선순위·방향 같은 차원)와 계열별 마지막 관측 시각 `gpubase_fabric_last_observed_timestamp_seconds`를 `/metrics`로 낸다. 서버는 인증이 없어서 기본으로 이 노드 안(`127.0.0.1`)에서만 열린다. 다른 노드의 Prometheus가 가져가게 하려면 `--prometheus-addr`로 주소를 주고 방화벽으로 접근 범위를 제한한다.

```bash
$PY -m observability collect --out runs/mon --prometheus 9105
```

### 실행 폴더

`collect --out DIR`은 `DIR`에 다음을 쓴다. 시각은 모두 UTC epoch ms이고, 노드가 달라도 같은 간격이면 같은 격자점(`tick_ms`)을 쓴다(노드 사이 시계 동기는 보장하지 않는다).

| 파일 | 내용 |
|---|---|
| `topology.json` | 시작 때의 토폴로지 |
| `run.json` | 실행 정보, 묶음별 주기, 가용성, 열 사전(열마다 채널·대상·지표·단위·종류·범위·방향·출처), 작업 정보 |
| `series.csv` | 틱마다 한 줄: 격자점, 묶음별 실제 창(`win.<묶음>.start_ms/end_ms`)·상태·실패 이유, 값 열 |
| `events.jsonl` | 읽기 실패, 리셋, 건너뛴 틱, 작업 시작·끝 |
| `marks.csv` | 작업이 남긴 구간 표시·진행량(`t_ms,kind,name,value,unit`) |
| `summary.json` | (작업 프로파일) 실행 전체와 구간별 통계 |

열 사전, 빈 값 규칙, 묶음별 창, 각 파일의 키는 [docs/FORMATS.md](docs/FORMATS.md)(출력 형식 v1alpha1)에 있다. 합성 데이터로 만든 예제 실행 폴더 세 벌(정상, 일부 누락, 유휴)이 [tests/examples/](tests/examples/)에 있다.

## 알려진 한계 (Known limits)

- 소켓 간 링크(UPI)와 Intel IIO 경로 카운터는 이 버전에서 모으지 않는다(다음 버전의 uncore 채널). PCIe 경로 바이트는 장치 쪽 값(DCGM, 블록 통계, 포트 카운터)으로 본다.
- `memory` 채널은 Intel Xeon의 IMC uncore PMU가 있어야 한다. 장치가 쓴 데이터는 DDIO 때문에 캐시로 먼저 들어가서 DRAM 쓰기에 다 나타나지 않을 수 있다.
- 실장비로 확인한 환경: Ice Lake-SP 2소켓, 커널 5.15, DCGM 3.3·4.2, NVIDIA A100 PCIe·RTX A6000, ConnectX-6(mlx5), NVMe(PCIe Gen3 x4), Python 3.12. NIC의 PCIe 정체·물리 포트 바이트는 mlx5에서만, pause 이름 표는 mlx5·ixgbe(igc는 미검증)다.
- DCGM의 PCIe 바이트는 헤더를 포함한다. 블록 통계의 NVMe 바이트는 데이터만 센다. NVMe 지연은 블록 계층 기준이라 응용이 본 지연보다 짧을 수 있다(응용 스레드가 바쁠 때).
- DCGM 프로파일링 필드를 켜 두면 쉬는 GPU의 전력이 몇 W 오른다(확인한 GPU에서 약 9 W).
- 수집이 작업에 주는 간섭은 단일 GPU 학습·추론에서 1% 안팎으로 측정했다. 0.1초 프로파일은 그보다 클 수 있다.
- 0.1초보다 짧은 폭주는 창 평균에 묻힌다. 상시 모드의 NVMe 온도는 5초, 인터럽트·링크 상태는 30초 간격이다.
- `marks.csv`의 시각은 작업의 벽시계, 행 시각은 시작 때 맞춘 단조 시계 기준이다. 둘의 어긋남은 `run.json`의 `clock.wall_minus_series_ms`에 남고 `predict`·`rank`가 맞춘다.
- `rank`는 관측한 자원 안에서만 묶음을 낸다. 캐시, GPU 복사 엔진, 소프트웨어 잠금, 스위치 혼잡은 관측 밖이다. 동시 작업의 프로파일이 없으면(U) 다른 작업의 몫을 잔차로 추정해서, 피해가 진행 비례보다 덜 쓰는 만큼 경쟁이 가려질 수 있다. 상시 모드에는 CPU 집합별 사용률이 없어 CPU 경합은 프로파일 없이는 압박 단서로만 보인다.
- 혼자 프로파일의 자원 행은 잰 자리(GPU, 소켓 메모리, CPU 집합)에 묶여 있다. 같이 돌 때 작업을 다른 GPU나 소켓에 두면 `rank`의 공유 근거와 작업별 표는 실제 자리가 아니라 잰 자리를 따른다. 같이 돌릴 자리에서 혼자 프로파일을 잰다.
- 작업별 표의 자원 사용은 혼자 프로파일 값이다. 같이 돌 때 노드 전체 값을 작업별로 쪼개지 않는다. 작업 진행 변화는 그 작업이 같은 실행 폴더에 진행량을 남겼을 때만 나온다.
- 경합 검증은 간섭 작업이 자원 하나씩만 건드린 실험(14종)과, 작업마다 GPU를 따로 준 실제 학습·추론 쌍(CPU 메모리·NVMe 오프로드 포함)에서 했다. 결과는 **먼저 볼 묶음에 원인이 든 비율**이다. 묶음 크기, 저하가 없을 때의 헛경보율, 처음 보는 작업에서의 성능은 재지 않았다.
- 사용률이 높아도 수요를 다 받은 자원이 묶음에 들 수 있다(헛경보). KV cache를 CPU 메모리에 두는 추론 둘이 소켓 메모리 대역을 75% 썼고 둘 다 느려지지 않았지만, 소켓 메모리가 묶음에 들었다. 트래픽이 들쭉날쭉해 칸 단위 수요 미달도 보였으므로 사용률과 수요 미달만으로는 거를 수 없었다.
- 사용률형 근거(사용률, CPU 집합 사용률)끼리의 순서는 원인의 몫을 따르지 않는다. 주 원인이 소켓 메모리인 오프로드 쌍(코어만 나누면 10~16%만 회복)에서 피해 CPU 집합 사용률이 먼저 충족되어, 소켓 메모리가 묶음에서 밀려났다.
- "앞단 영향 가능" 규칙은 한 경우(NVMe 경합 뒤 소켓 메모리의 수요 미달)의 대조로만 확인했다.

## 테스트 (Tests)

`make test`는 GPU, RDMA NIC, uncore PMU가 없는 러너에서 돈다. sysfs·procfs는 임시 폴더의 가짜 트리로, `ethtool`·`lspci`·`nvidia-smi`·`dcgmi`·perf 출력은 기록해 둔 텍스트로 대신한다. 테스트 중에는 실제 호스트를 읽지 못하게 막는다. 자세한 내용은 [tests/README.md](tests/README.md).

## 라이선스 (License)

[MPL-2.0](https://github.com/acryl-fabric/gpubase-fabric/blob/main/LICENSE).
모든 소스 파일 상단에 MPL-2.0 헤더가 필요합니다 ([hack/boilerplate](https://github.com/acryl-fabric/gpubase-fabric/tree/main/hack/boilerplate)).
