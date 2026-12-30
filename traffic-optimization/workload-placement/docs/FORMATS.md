# 출력·입력 형식 (v1alpha1)

`v1alpha1`은 호환을 보장하지 않는다. 모든 JSON은 엄격하다(유한하지 않은 수 없음). 관측 툴 파일(`topology.json`, `prediction.json`)의 형식은 [`observability/docs/FORMATS.md`](../../observability/docs/FORMATS.md)가 정본이다.

## `state.json` (입력: 적용된 배치)

`gpubase-fabric.placement-state/v1alpha1`. 지금 돌고 있는 작업의 **적용이 확인된** 배치. `plan`의 `target`과 같은 구조다.

| 키 | 뜻 |
|---|---|
| `node` | 토폴로지의 `node`와 같아야 한다 |
| `taken_ms` | 배치를 확인한 시각(사람이 채움) |
| `jobs` | 작업 → `gpus`(BDF 또는 토폴로지의 GPU 이름 `GPU0` 목록, 출력은 BDF), `cpus`(CPU 목록 문자열), `mem`(`node` = numactl 번호, `policy` = `bind`·`preferred`·`default`) |

작업 이름은 `prediction.json`의 작업 이름과 같아야 한다(수요를 거기서 읽는다). `cpus`가 NUMA 노드 CPU의 일부면 독점으로 보고 새 작업의 노드 전체 마스크에서 뺀다. `policy`가 `default`면 메모리 위치를 모르는 것으로 보고 프로파일의 소켓을 그대로 쓴다. 값의 형식이 위와 다르거나 `policy`가 셋 밖이면 입력 오류다.

## `jobs.json` (입력: 작업별 값, 선택)

작업 이름 → 객체. 모두 선택.

| 키 | 뜻 |
|---|---|
| `gpus` | 필요한 GPU 수. 없으면 프로파일에서 쓴 GPU 수(주석이 붙는다) |

다른 키는 입력 오류다.

## `apps.json` (입력: `fairness`의 응용 목록)

`gpubase-fabric.fairness-apps/v1alpha1`(`schema`는 생략할 수 있다). `apps`: 응용 이름 → 객체. 둘 이상.

| 키 | 뜻 |
|---|---|
| `path` | 주 경로 하나. `gpu:<BDF 또는 GPU0>`(GPU PCIe 링크, 양방향 합, 헤더 포함), `port:<netdev>`(포트 양방향 합), `nvme:<BDF 또는 nvme0>`(읽기+쓰기), `progress:<이름>`(응용이 `marks.csv`에 적은 누적 진행량). 두 응용이 같은 경로를 쓰면 입력 오류다 |
| `priority` | (`port`만) 0~7 정수. 그 우선순위의 바이트만 쓴다(응용이 트래픽 클래스를 달 때, mlx5) |
| `alone` | 혼자 구간 이름(같은 실행 폴더의 `marks.csv`) 또는 혼자 대역(0보다 큰 수, 경로의 단위) |

## `fairness`의 출력 (`fairness.json`)

`gpubase-fabric.fairness/v1alpha1`.

| 키 | 뜻 |
|---|---|
| `inputs` | `apps`, `run`(실행 폴더), `mark` |
| `window` | 함께 구간(`from_ms`·`to_ms`, 행 시각) |
| `wmmr` | min(r_i) / max(r_i), r_i = 함께 / 혼자. 4자리. 모든 r_i가 0이면 `null` |
| `min_retention`, `worst_app` | 가장 낮은 유지율과 그 응용(모두 똑같이 느려지면 WMMR은 1이므로 함께 본다) |
| `apps` | 응용 → `path`, `unit`(`GB/s` 또는 `<진행 단위>/s`), `together`, `alone`, `alone_from`(구간 이름 또는 `given`), `retention`, `relative`(최대 유지율 대비) |
| `notes` | 시계 어긋남 모름, 짧은 구간(줄·점 3개 미만), 함께가 혼자의 1.1배 넘음 |

구간: `--mark`와 `alone`의 구간 이름은 `marks.csv`의 start·end를 관측 툴과 같이 짝짓고(같은 이름 두 번째부터 `이름 (2)`) 행 시각으로 옮긴 뒤(`run.json`의 `clock.wall_minus_series_ms`를 뺀다) 앞 `--skip-start`(5)초·뒤 `--skip-end`(2)초를 뺀다. `--from`·`--to`는 행 시각(ms)이다. 장치 경로의 값은 읽기 창(`win.<묶음>.start_ms`·`end_ms`)이 구간 안에 온전히 든 줄만 쓰고 창 길이로 가중 평균한다. 진행량은 구간 안 점들의 증가 합 / 시간이다(줄어든 곳은 리셋으로 보고 뺀다).

## `plan`의 출력 (`plan.json`)

`gpubase-fabric.placement-plan/v1alpha1`.

| 키 | 뜻 |
|---|---|
| `inputs`, `node`, `config` | 입력 경로, 노드, 실제로 쓴 설정 |
| `jobs` | 놓을 작업마다 요약: `gpus_needed`, `profile_gpus`(SM 활동 p50, 링크 in/out p50), `dram_p50_GBps`·`dram_p95_GBps`, `cores_p50`·`cores_mean`, `rss_gib`, `nvme`, `nic`, `ratios`(역할 → 사양 대비 p50 비율), `main`·`main_name`(가장 큰 역할), `denominators_GBps`(비율의 분모), `progress`, `notes` |
| `fixed` | `--running`의 고정 작업 요약 |
| `search` | `candidates`(조합 수), `evaluated`, `feasible`(전수일 때), `exhaustive`(거짓이면 탐욕 탐색 — 불완전), `infeasible`(불가 사유 → 후보 수) |
| `result` | `선택` 또는 `배치 불가` |
| `chosen`, `runner_up` | 배치(아래). 없으면 `null` |
| `diff` | 선택과 차선: `jobs_differ`, `decided_by`(`사용률`, `B1 에서 바꾼 항목 수`, `배정 문자열(점수 같음)`). `사용률`이면 `position`(벡터의 몇 번째)과 `chosen`·`runner_up`(그 자리의 `resource`, `name`, `ratio`), `B1 에서 바꾼 항목 수`면 `chosen`·`runner_up`(수) |
| `alternatives` | 그다음 후보들(요약: `usage` 없이 `busiest`, `vector`) |
| `baselines` | `B1`(GPU 번호 순 + 그 GPU 소켓 CPU·메모리 preferred), `B2`(B1의 GPU + 작업을 NUMA 노드에 번갈아). 배치 + `hard`(어긴 제약) |
| `target` | 선택의 `state.json` 형식(`taken_ms`는 `null`: 적용 확인 뒤 채움) |
| `notes` | GPU 수를 프로파일에서 씀, 짝 묶음 없음(소켓 CPU 분모를 CPU 수로), 바쁜 코어·상주 메모리 모름, 탐색 불완전 등 |

`search.infeasible`의 사유: `GPU 나눔`, `CPU·메모리 다른 소켓`, `메모리 용량`, `CPU 없음`(고정 작업이 NUMA 노드 CPU를 다 가짐).

배치: `jobs`(작업 → `gpus`, `gpu_index`, `gpu_names`, `cpu_numa`, `cpu_mode` = `whole`·`given`(고정), `cpus`, `cpu_count`, `mem_numa`, `mem_policy`, `hints`(`command`, `notes`)), `busiest`(가장 붐비는 자원, 아래 항목 하나), `vector`(예상 사용률을 큰 것부터, 0 뺌, 정렬 열쇠), `moved_from_B1`, `usage`(예상 사용률이 0보다 큰 자원마다 항목, 큰 것부터), `unknown_spec`(사양을 몰라 점수에서 뺀 자원: `resource`, `name`, `total`, `jobs`).

항목: `resource`(자원 id: `dram:socket:N`, `cpu:socket:N`, `gpu_link:<BDF>/in|out`, `nvme:<BDF>/read|write`, `nic_line:<netdev>/tx|rx`), `name`, `ratio`(예상 사용률), `total`(작업별 값 합 + 배경), `spec`, `spec_source`, `background`, `unit`(`GB/s p95` 또는 `바쁜 코어`), `jobs`(작업 → 혼자 값, 큰 것부터). 소켓 CPU의 혼자 값은 바쁜 코어 max(코어 p50, 코어 평균)이고 `spec`은 소켓의 물리 코어다.

실행 힌트: `CUDA_DEVICE_ORDER=PCI_BUS_ID CUDA_VISIBLE_DEVICES=<번호>`, `NCCL_IB_HCA=<장치>:<포트>`, `numactl --physcpubind=<마스크> --preferred|--membind=<노드>`.

