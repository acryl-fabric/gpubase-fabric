# 출력 형식 (v1alpha1)

`collect`·`summarize`·`topo`·`merge`·`predict`·`rank`가 쓰는 파일의 형식이다. 이 컴포넌트의 출력 형식이고 `api/` 계약은 아니다(다른 컴포넌트와의 계약은 검증 뒤 `api/`에 등록한다). `v1alpha1`이라 바뀔 수 있고, 바뀌면 `schema` 문자열을 올린다.

예제 실행 폴더 세 벌이 [tests/examples/](../tests/examples/)에 있다(합성 데이터): `normal`(정상), `partial`(한 대상이 도중에 사라짐), `idle`(아무 일도 없는 노드). 표준 `csv`·`json` 모듈만으로 읽힌다.

## 공통 규칙

- **시각**: UTC epoch 밀리초(정수). 사람용으로 ISO 8601(`2026-12-02T01:19:14.123Z`)을 곁들인다.
- **빈 값**: CSV는 빈 칸, JSON은 `null`. "읽지 못했다 / 이 창에 값이 없다"는 뜻이다. **0은 "셌는데 0"**이다. 둘을 섞지 않는다.
- **못 쓰는 채널·대상**: 열이 없고 `run.json`의 `availability`에 상태와 이유가 남는다.
- **격자**: 행은 간격의 배수인 UTC 격자점(`tick_ms`)마다 하나다. 노드가 달라도 같은 간격이면 같은 격자점을 쓴다(노드 사이 시계 동기는 보장하지 않는다).
- **창**: 값은 그 값을 만든 두 번의 읽기 사이(창) 동안의 것이다. 읽기 묶음마다 주기가 달라서 창을 묶음별 열(`win.<묶음>.start_ms`, `.end_ms`)로 남긴다.

## 실행 폴더

| 파일 | 내용 |
|---|---|
| `topology.json` | 시작 때의 PCIe 토폴로지(`gpubase-fabric.topology/v1alpha1`) |
| `run.json` | 실행 정보와 열 사전(`gpubase-fabric.observation-run/v1alpha1`). 끝날 때 최종 상태로 다시 쓴다(원자적 교체) |
| `series.csv` | 틱마다 한 줄 |
| `events.jsonl` | 한 줄에 사건 하나 |
| `marks.csv` | 작업이 남긴 구간 표시·진행량 |
| `summary.json` | 작업 프로파일이 끝날 때, 또는 `summarize`가 쓴 구간 통계(`gpubase-fabric.observation-summary/v1alpha1`) |
| `.lock` | 수집 중에만 있다. 남아 있으면 수집이 아직 돌거나 비정상 종료한 것이다 |

### `run.json`

| 키 | 뜻 |
|---|---|
| `schema`, `run_id`, `node`, `tool_version`, `argv` | 식별 정보. `argv`의 감싼 명령은 `--redact-cmd`면 `<redacted>` |
| `mode`, `interval_ms` | `always` 또는 `profile`, 틱 간격 |
| `mono0`, `wall0_ms`, `started_ms`, `ended_ms` | 시작 때 함께 잡은 단조 시계와 UTC, 시작·끝 시각 |
| `status` | `running` → `finished` / `interrupted` / `failed` |
| `rows`, `store` | 지금 `series.csv`에 있는 줄 수, 저장 방식(`keep_s`, `segments_only`, 만든 줄 수, 잘라 낸 횟수) |
| `groups` | 읽기 묶음 → 채널과 실제 주기(`period_ms`) |
| `availability` | `[{channel, target, status, reason}]`. 상태: `ok`, `unsupported`, `denied`, `disabled` 등 |
| `columns` | 열 사전(아래). `series.csv` 머리줄과 순서까지 같다 |
| `events_dropped` | 상한(1만 줄)을 넘어 버린 사건 수(종류별) |
| `marks` | 표시 파일 이름, 환경 변수(`PROF_MARK`), 깨진 줄 수, 구간 모드 저장 여부 |
| `clock.wall_minus_series_ms` | 쓸 때의 벽시계 − 행 시각. 표시(벽시계)와 행을 맞출 때 쓴다 |
| `task` | (`-- 명령`) 명령, pid, 상태, 시작·끝 시각, 종료 코드·신호, `placement`(작업이 쓸 수 있었던 CPU·메모리 노드, 친화성 집합별 CPU 시간, cgroup 제한, 프로세스 나무의 상주 메모리 최댓값 `rss_gib_max`(익명 + 공유, CUDA 고정 메모리는 공유에 잡힌다)·`rss_anon_gib_max`·`rss_shmem_gib_max`) |
| `pre_s`, `post_s` | (`-- 명령`) 작업 전 기준 구간과 끝난 뒤 꼬리 구간 |

### 열 사전 (`run.json`의 `columns`)

열마다 `col`(이름), `role`, `type`(`int` / `float` / `str`).

| `role` | 열 |
|---|---|
| `time` | `tick_ms`(격자점, `merge`의 키), `t_end`(ISO), `skipped_ticks`(이 줄 전에 건너뛴 격자점), `window_ok`(읽기 시작이 격자점보다 간격의 20% 넘게 늦으면 0), `read_ms`(이 줄의 읽기 시간) |
| `window` | `win.<묶음>.start_ms`, `win.<묶음>.end_ms`: 이 줄 값의 창. 그 묶음을 이번에 읽지 않았거나 읽지 못했으면 빈 칸 |
| `status` | `status.<묶음>`: `ok` / `partial`(일부 대상만) / `error` / `timeout` / `reset`(카운터가 줄었다) / `skip`(느린 묶음이 이번 틱에는 읽지 않음, 실패가 아니다) |
| `fail` | `fail.<묶음>`: 실패한 대상과 이유(`대상=이유` 공백 구분) |
| `value` | 값. 아래 필드를 함께 적는다 |
| `quality` | 값을 해석하는 보조 열(예: GPU 창 안 샘플 수). `quality_of`가 대상 값 열의 지표 |

값 열(`role=value`)의 필드:

| 필드 | 뜻 |
|---|---|
| `channel`, `group`, `window` | 채널, 읽기 묶음, 창 열 이름의 묶음 |
| `target` | 대상 id(토폴로지 id 형식): PCI 기능 `0000:98:00.0`, `netdev:<이름>`, `rdma:<장치>/<포트>`, `socket:<n>`, `node`, `task` |
| `topo_ref` | 대상이 걸린 토폴로지 링크 id(있으면) |
| `metric`, `unit` | 지표 이름과 단위(`GBps`, `per_s`, `count`, `pct`, `ratio`, `cores`, `degC`, `W`, `MHz`, `GiB`, `reqs` 등) |
| `kind` | `rate`(창 동안의 초당 값), `increment`(창 동안 늘어난 양), `state`(창 끝의 수준값), `ratio`(창 동안의 비율 0~1), `gauge`(온도·전력처럼 창 안 평균이나 그 순간의 수준값) |
| `scope` | 무엇을 센 바이트인지(예: `block_payload` 데이터만, `pcie_tlp_with_headers` 헤더 포함, `phy_port_frames` 물리 포트 프레임, `phy_port_priority` 물리 포트의 한 우선순위 프레임(`dims.priority`), `netdev_frames` 커널 스택을 지난 프레임) |
| `direction` | `to_host`(장치 → 호스트), `from_host`(호스트 → 장치), `tx`, `rx` 등. GPU `pcie_to_host`는 GPU에서 나가는 방향 |
| `dims` | 차원과 설명: 우선순위·방향·종류 같은 차원, `limit`(축의 위 끝: GPU 전력 한도, NVMe 경고 온도, 소켓 CPU 수 등), `meaning` 등 |
| `source`, `verified` | 원천 설명, 검증 상태(`measured` 실장비로 확인, `documented` 문서 기준, `unverified`) |

### `series.csv`

- 머리줄 = 열 사전의 `col` 순서. 줄 하나를 한 번에 쓰므로, 읽는 쪽은 줄바꿈이 없는 마지막 조각을 버린다.
- 첫 틱은 기준 스냅샷만 읽고 줄을 쓰지 않는다.
- 상시 모드는 최근 `--keep`초만 남기려고 약 5분마다 파일을 새 파일로 바꿔친다(`os.replace`). 읽는 쪽은 옛 파일이나 새 파일 하나를 통째로 본다.
- 작업 프로파일에서 작업이 구간을 표시하면, 작업 전 기준 구간과 표시한 구간(앞뒤 여유 포함)의 줄만 남는다. 그래서 줄 사이에 시간이 빌 수 있다.

### `events.jsonl`

한 줄에 `{"t_ms", "kind", ...}`. 종류: `fail`(묶음의 대상별 실패), `read_error`(묶음 읽기 예외), `skipped_ticks`, `task_start`, `task_exec_failed`, `task_end`(종료 코드·신호), `marks`(새 표시를 읽음), `html_error`·`html_timeout`(페이지 프로세스), 채널이 알리는 사건(예: DCGM 재시작).

### `marks.csv`

머리줄 `t_ms,kind,name,value,unit`. 세 칸 줄(`t_ms,kind,name`)도 받는다.

| `kind` | 뜻 |
|---|---|
| `start`, `end` | 같은 이름끼리 구간의 시작·끝. 닫히지 않은 구간은 작업(없으면 실행) 끝에서 닫고 열린 구간으로 표시한다. 같은 이름이 다시 나오면 `이름 (2)` |
| `mark` | 한 시점 |
| `progress` | 그 이름의 누적 진행량(`value`, 단위 `unit`). 두 줄의 차이 / 시간이 처리 속도 |

- `t_ms`는 작업이 적은 벽시계다. 이름에 쉼표·따옴표·줄바꿈을 쓰지 않는다. 작업이 여럿이면 `작업/단계`(분산 작업은 `작업.r<rank>/단계`).
- 같은 호스트의 로컬 파일에 줄 하나를 한 번의 `write`로 덧붙인다(`O_APPEND`). 형식에 맞지 않는 줄은 버리고 `run.json`의 `marks.bad_lines`에 센다.

### `summary.json`

| 키 | 뜻 |
|---|---|
| `intervals` | 구간마다 `name`, `from_ms`, `to_ms`, `duration_s`, `columns`(열마다 통계), `utilization`(링크 사용률), `nvme`(평균 지연), `task`(작업 CPU 초·IPC) |
| `segments`, `points` | (표시가 있으면) 작업이 표시한 구간과 점 |
| `task` | `run.json`의 작업 정보 |

열 통계: 모든 열에 `n`, `missing`, `partial_windows`(구간 경계에 걸친 창), `degraded_windows`(`window_ok=0`), `observed_fraction`(창이 구간을 덮은 비율). `rate`·`ratio`·`gauge`는 `mean`(창 길이 가중), `max`, `p50`, `p95`(구간 안에 온전히 든 창), `increment`는 `sum`, `per_s`, `state`는 `first`, `last`, `changes`.

사용률 항목: `kind`(`gpu_pcie_share` GPU가 본 PCIe 몫, `util_est` 장치 바이트로 추정), `column`, `target`, `device`, `link`, `direction`, `cap_GBps`와 `basis`(`pcie` 또는 `ethernet`: 회선과 PCIe 중 작은 쪽), `mean_pct`, `p95_pct`, `max_pct`, 계산하지 못하면 `reason`. 링크 전체 사용률(`link_util_pct`)은 링크를 지나는 모든 바이트를 보지 못하므로 `null`이고 이유를 적는다.

## `topology.json`

`schema`, `node`, `sources`(무엇으로 만들었나), `sockets`, `numa`(CPU 목록, `smt` = 하이퍼스레드 짝 묶음 목록(sysfs `thread_siblings_list`, 하나라도 못 읽으면 `null`)), `host_bridges`, `bridges`(역할: 루트 포트, 스위치 상·하향 포트, PCI 브리지), `devices`(종류, 링크, NUMA, netdev·RDMA 포트·블록 장치, GPU 세부, `label`·`label_source` = 사람이 보는 이름과 출처: GPU는 `GPU<n>`(`nvidia-smi` 번호, 모든 GPU에 번호가 없으면 BDF 순서 `bus_order`), NVMe는 커널 컨트롤러 이름 `nvme<n>`(`kernel`), 그 밖의 장치와 VF는 `null`. 이름은 표시에만 쓰고 id·열·자원 키는 BDF 그대로다), `links`(양 끝 최대 속도·폭, `cap_GBps` = 방향당 용량, 현재 속도·폭), `netdevs`(협상 속도, `line_GBps`), `rdma_ports`(링크 계층, 그 포트의 netdev와 출처), `pairs`(장치 쌍 관계와 공유 링크).

## `predict`의 출력 (`prediction.json`)

`gpubase-fabric.contention-prediction/v1alpha1`. 작업마다 혼자 돌린 실행 폴더로 만든 작업·단계별 자원 사용과 경합 자원 목록이다. 같이 돌리기 전의 주의 목록이지 판정이 아니다. 유한하지 않은 수는 `null`로 쓴다(엄격한 JSON).

| 키 | 뜻 |
|---|---|
| `schema`, `tool_version`, `created_ms` | 식별 |
| `config` | 실제로 쓴 문턱(기본값 + `--config`) |
| `spec` | `--spec` 파일 경로와 주석(다른 노드의 사양이라 쓰지 않음 등) |
| `runs` | 입력 실행마다 `path`, `run_id`, `node`, `mode`, `interval_ms`, `skew_known`(표시 시각 보정 가능), `live`(수집 중), `bad_marks`, `jobs` |
| `idle` | (`--idle`) 유휴 상시 실행마다 `path`, `node`, 잡음을 잰 자원 수, `noise`(자원마다 그 실행의 `median`·`noise`). 같은 노드의 실행이 여럿이면 판단에는 실행들의 중앙값을 쓴다 |
| `resources` | 자원 행 id → `name`, `kind`(`gpu_link`, `nic_line`, `nic_pcie`, `dram`, `nvme`, `cpu`, `gpu_compute`), `location`(`net`·`pcie`·`node`), `direction`, `additive`(수요를 더하나), `pressure`(신호가 압박 단서일 뿐), `spec_GBps`·`spec_source`·`spec_kind`(물리 상한), `rated_GBps`(조건 붙은 정격), `scope`, `neighbors`(같은 경로), `borrow`(사용·공유를 빌려 오는 행), `notes`, `background`, `signals` |
| `jobs` | 작업 이름 → 단계 목록. 단계마다 `phase`, `instance`(같은 이름의 몇 번째), `start_ms`·`end_ms`(행 시각), `window`(앞뒤를 뺀 분석 창), `open`, `truncated`, `duration_s`, `progress`(`name`, `rate_per_s`, `unit`, `points`, `notes`), `resources`, `cpu` |
| `jobs[].resources[id]` | 1초 칸 값(배경 뺌)의 `p50`·`p95`·`max`·`mean`, `n_bins`·`bins`, `spread`(긴 창을 펼친 칸 포함), `background`·`background_known`, `signal_base`(위치 신호의 칸 중앙값), `columns`(분자 열). **"쓴다"의 기준**: `idle_median`·`noise_GBps`(유휴 칸의 중앙값과 p99 − 중앙값, 해상도 `noise_min_GBps` 아래로 안 내림), `noise_source`(`idle_run` = `--idle` 실행, `pre_window` = 작업 전 기준 구간에서 시작 직전 1초를 뺀 것, `none`), `use_threshold_GBps`(유휴 중앙값(배경을 뺀 자원은 0) + `noise_mult` × 잡음). `p95`가 이 문턱을 넘으면 쓴다. `active` = 문턱을 넘은 칸 비율 |
| `jobs[].cpu` | 실제로 일한 CPU 집합(`sets`: `cpus`, `cores`), `cores_p50`, `set_size`, `notes`(배치 바뀜, 넓은 마스크, cgroup 제한 등). CPU 행의 `signal_base`에 `CPU 집합 사용률 %`(그 집합의 CPU 하나하나 사용률 평균, kernel `cpu_each`) |
| `jobs[].memory` | 작업 프로세스 나무의 상주 메모리 최댓값 `rss_gib_max`(익명 + 공유)·`rss_anon_gib_max`·`rss_shmem_gib_max`(`task.placement`에서) |
| `contention` | 둘 이상의 작업이 쓰는(위 기준) 더할 수 있는 자원마다 `jobs`(작업별 가장 큰 단계의 `p50`·`p95`), `background`, `sum_p50`·`sum_p95`(**단독 분위수의 합**, 동시 최악치), `ratio_p50`·`ratio_p95`(기준 대비), `basis`(`rated` 또는 `physical_upper_bound`), `grade`(`candidate`·`below_threshold`·`spec_unknown`) |
| `not_additive` | 더할 수 없는 공유(CPU 집합 겹침 = 배치상 공유 가능성) |
| `capacity` | NUMA 노드마다 그 노드 CPU에서 일한 작업들의 상주 메모리 최댓값 합(`rss_sum_gib`, 작업별 `jobs`)과 노드 메모리(`node_gib`, kernel `numamem`의 MemTotal), `ratio`, `grade`(`capacity` = 합 > `mem_capacity_share` × 노드: 그 노드에 묶이면 메모리 부족으로 종료될 수 있음, 묶지 않으면 다른 노드로 넘침 / `ok`) |
| `unobserved` | 열이 없어 행을 만들지 못한 자원과 이유 |

## `rank`의 출력 (`rank.json`)

`gpubase-fabric.contention-rank/v1alpha1`. 같이 돌린 상시 실행에서 피해 작업이 먼저 볼 자원 묶음과 근거다. **원인 판정이 아니다.** 근본 원인 분석은 사람이 한다. 유한하지 않은 수는 `null`.

| 키 | 뜻 |
|---|---|
| `victim`, `config` | 피해 작업, 실제로 쓴 문턱(`prediction.json`의 설정 위에 `--config`) |
| `prediction` | 입력 `prediction.json`의 스키마·실행 id·설정 |
| `corun` | 같이 돈 실행의 경로·id·노드, `skew_known`, `live` |
| `notes`, `unobserved` | 맞출 수 없는 노드 등 주의, 열이 없는 자원 |
| `windows` | 창 목록(아래) |
| `merged` | 피해 단계와 활동 조합이 같은 창이 둘 이상이면 칸을 모은 결과(`windows` = 합친 창 수), 키는 창과 같다 |
| `recovery` | (`--control`) 대조 실행 경로·id, 바꾼 자원(`changed`, 사람이 적음), 조합마다 `rate_alone`·`rate_corun`·`rate_control`(진행 단위/초), `throughput_recovery`(대조 − 같이, 늘 낸다), `recovery_share`(회복 / (혼자 − 같이), 혼자 기준이 같은 단위이고 분모가 혼자의 2% 이상일 때만), `latency_corun_ms`·`latency_control_ms`·`latency_recovery_ms`(같이 − 대조, 피해가 `mark <피해>/latency 값 --unit ms`를 남겼을 때만), `notes`(0~1 밖, 분모 작음, 같은 조합 없음) |
| `peer` | (`--peer`) 상대 노드 실행·포트, `aligned`(`--peer-clock-ok`로 사용자가 밝혔을 때만 참), 주석. 창마다 `peer`에 상대가 우리를 멈춘 시간 %(상대의 tx), 우리가 상대를 멈춘 시간 %(상대의 rx), pause 프레임/초. 순위에는 쓰지 않는다 |

창: 피해 구간을 아는 동시 작업(`prediction.json`에 혼자 프로파일이 있는 작업) 구간의 경계로 나눈 조각.

| 키 | 뜻 |
|---|---|
| `victim_phase`, `victim_instance`, `start_ms`, `end_ms`, `window` | 피해 단계와 인스턴스, 조각 경계, 앞뒤를 뺀 분석 창 |
| `active` | 함께 돈 아는 작업 `[작업, 단계]`. 비면 동시 작업을 모름 |
| `mode` | `K`(아는 동시 작업 있음) / `U`(모름: 미설명 잔차로만) |
| `open`, `truncated`, `notes` | 열린 구간, 보관 범위 밖으로 잘림, 창 짧음 등 |
| `progress`, `reference_slowdown` | 피해 진행 속도와 혼자 같은 단계 대비 변화(참고값, 문턱 없음) |
| `first` | 먼저 볼 묶음: `resources`(자원 id), `shape`(`단독`·`공동 우선`·`없음`) |
| `hints` | 묶음이 비었을 때 참고 줄: 압박 단서(공유 근거 미확인), 붐빔 없는 최고 사용률 공유 자원. 그리고 묶음과 상관없이 `symptom: true`인 증상 줄: 피해 GPU의 SM 활동이 혼자 때의 `gpu_drop_ratio` 아래로 줄었는데 GPU 쪽 공유 근거가 없음(호스트 쪽 대기일 수 있음) |
| `rows` | 자원 행(아래), 묶음 순서대로 |
| `by_location` | 적격 행의 위치 묶음(네트워크 쪽 / PCIe 쪽 / 노드 내부)별 최고 노출도 |
| `unexplained` | 마지막 줄 "관측 자원으로 설명 안 됨"과 주석 |
| `jobs` | 작업별 표(피해 먼저, 그다음 `active` 순서). 작업마다 `job`, `phase`, `victim`, `profile`(혼자 프로파일 있음), `alone`(혼자 같은 단계: `rate_per_s`·`unit`, `cores_p50`, `cores_mean`(일한 CPU 집합 `cores` 합), `cpus`, `rss_gib_max`, `uses` = 쓰는 자원(유휴 잡음 문턱을 넘음)마다 `resource`·`name`·`unit`(`GBps` 또는 GPU 연산의 `sm_active`)·`p50`·`p95`·`spec_GBps`·`ratio_p50`, 사양 비율 큰 순), `corun`(이 창의 `rate_per_s`·`unit`과 혼자 대비 `change`, 합친 결과는 창 평균, 진행량이 없으면 `null`), `first_share`(먼저 볼 자원 id → `alone` = 혼자 양(GB/s, 바쁜 코어, SM 활동), `share` = 창에 있는 작업들의 혼자 양 합 대비 몫. CPU는 피해 CPU 집합과 겹치는 작업만 세고 나머지는 0, 더할 수 없는 자원은 `null`). 같이 돌 때 작업별로 쪼갠 값이 아니다 |

행: `resource`, `name`, `kind`, `location`·`location_name`, `direction`, `tier`(`사용·공유`, `관측 부족`, `공유 근거 없음`, `사용 미상`, `피해가 거의 안 씀`), `eligible`, `exposure`(충족 칸 / 판독 칸, 노출 기반 기여도 지표, 저하량의 몫이 아님), `readable`(판독 칸 / 전체 칸), `signal_exposure`, `bins`, `met_s`(근거별 충족 초: `util`·`signal`·`squeeze`), `uses`, `victim`(피해 혼자 `p50`·`p95`·`active`), `shared`·`share_reason`, `residual_GBps`·`residual_scaled_GBps`(미설명 잔차 추정, 진행 보정 전·후)·`residual_threshold_GBps`(유휴 잡음의 `noise_mult` 배와 피해 자신의 흔들림 p95 − p50 가운데 큰 쪽, 잔차가 이를 넘으면 공유 근거)·`residual`·`residual_scaled`(사양 대비, 사양이 있을 때)·`scale`, `util`·`util_p95`, `compression`(관측 / 혼자 수요 합, 아는 동시 작업이 쓰는 자원에서만), `signals`(이름·규칙·문턱·혼자 기준·평균·최대), `association`(충족 칸 / 미충족 칸의 피해 진행 속도 비), `spec_GBps`·`spec_source`·`rated_GBps`, `scope`, `columns`, `notes`, `why`(묶음에 든 이유, 상한 아래 수요 미달, 앞단 영향 가능: 근거가 수요 미달뿐이고 사용률이 `downstream_util` 아래라 직접 근거가 있는 행이 묶음에 있을 때 뺀 행).

## `merge`의 출력

`OUT`(CSV): `tick_ms`, `t_end`, 실행마다 `<node>/<원본 열>`. `OUT.merge.json`(`gpubase-fabric.merge/v1alpha1`): `inputs`(실행마다 폴더, `run_id`, 노드, 상태, 줄 수, 첫·끝 격자점, `window_ok=0` 줄 수, 건너뛴 틱), `columns`(출력 열 → 입력 `run_id`, 원본 열, 원본 열 사전 항목), `note`(노드 사이 시계 동기를 보장하지 않는다).

## Prometheus (`collect --prometheus PORT`)

최신 행의 값 열마다 게이지 `gpubase_fabric_<채널>_<지표>_<단위>`, 라벨 `target`과 차원(`priority`, `direction`, `measure`, `xon_xoff`, `op`, `domain`, `numa`). 값이 비고 그 묶음이 `skip`이 아니면 계열을 지우고, `skip`이면 둔다. `gpubase_fabric_last_observed_timestamp_seconds{channel,metric,target,dims}`는 계열마다 마지막 유효 관측 창의 끝 시각이다.
