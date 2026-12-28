# Copyright 2026 ACRYL Inc. and the JONATHAN GPUBASE Fabric contributors
# SPDX-License-Identifier: MPL-2.0
#
# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""GPU 채널: DCGM(`dcgmi dmon`) 스트림. NVIDIA DCGM 을 전제로 하고, 없으면 GPU 열을 만들지 않는다.

대응: DCGM GPU 번호 → PCI 주소는 `dcgmi discovery -l` 로 맺는다(nvidia-smi 번호와 같다고 가정하지 않는다).
대응이 안 된 GPU 는 대상 gpu-dcgm:<번호> 로 기록한다.

필드(상시·프로파일 같음)
- 1009 PCITX(장치→호스트), 1010 PCIRX(호스트→장치): PCIe 헤더까지 센 B/s.
- GPU 안쪽 활동 비율(0~1): 1001 GRACT(그래픽·연산 엔진이 일한 시간), 1002 SMACT(SM 이 일한 비율), 1003 SMOCC
  (SM 에 올라간 워프 비율), 1004 TENSO(텐서 코어), 1005 DRAMA(GPU 메모리). 한 GPU 를 여러 작업이 나눠 쓸 때의
  간섭은 PCIe 가 아니라 여기에 나타난다.
- 장치 상태(gauge, 창 안 샘플 평균): 150 TMPTR(온도 °C), 155 POWER(전력 W), 100 SMCLK·101 MMCLK(SM·메모리 클럭
  MHz), 252 FBUSD(GPU 메모리 사용량, MiB → GiB).
- 활성 NVLink 가 있는 GPU 가 있으면 1011·1012(NVLink 송수신 B/s).
1001~1012 는 DCGM 프로파일링 필드다. 서로 다른 묶음이라 함께 모을 수 있다(RTX A6000 에서 확인). 다른 프로파일러
(Nsight Compute 등)와 GPU 성능 카운터를 다툴 수 있는데, 이것은 PCIe 필드만 모으던 때도 같았다.

한도(시작 때 한 번): 250 FBTTL(메모리 전체), 164 EPLMT(적용 중인 전력 한도), 113 SMMAX·114 MMMAX(최대 클럭)를
읽어 해당 열의 dims.limit 에 남긴다(페이지 축의 위 끝). 못 읽으면 남기지 않는다.

스트림
- stdout·stderr 를 각각의 스레드가 끝까지 읽는다. 샘플 시각은 도착 시각(단조 시계)이다. DCGM 이 실제로 센
  구간을 복원하지 않는다.
- 유효 값 = 그 필드의 유한한 숫자. 머리줄, `Error:` 줄, N/A 는 어떤 시계도 갱신하지 않는다.
- GPU별 첫 샘플은 누적값이 섞여 버린다(다시 띄울 때도).
- 한 필드만 멎으면 그 필드만 비우고 이유를 남긴다. 모든 필드가 멎거나 프로세스가 끝나면 다시 띄운다.
  다시 띄운 뒤 유효 값을 받으면 연속 실패 수를 0 으로 되돌리고, 연속 3번 실패하면 채널을 끈다.

행 값: 필드마다 이번 창(직전 읽기 ~ 이번 읽기)에 도착한 유효 샘플의 평균. 없으면 빈 칸이고 이전 값을 이어
쓰지 않는다. 필드마다 n 열(평균에 들어간 줄 수)을 함께 낸다. n 은 독립된 하드웨어 측정 횟수가 아니다.

GPU 를 쓰는 연산 프로세스 수(묶음 gpu_procs, 두 모드 모두 5초): 한 GPU 를 여러 작업이 시간 분할로 나눠 쓰면 둘 다
느려지지만 활동 지표는 "바쁜 GPU" 하나로만 보인다(실험에서 학습·추론을 같은 GPU 에 두자 둘 다 약 절반). 그래서
`nvidia-smi --query-compute-apps` 로 GPU별 연산 프로세스 수를 센다(그래픽 프로세스와 MIG 인스턴스 구분은 없다,
같은 GPU 의 MIG 인스턴스 프로세스는 그 GPU 에 센다). 한 번에 수십 ms 가 걸려 0.1초 틱을 밀지 않게 별도 스레드가
5초마다 읽고, 틱은 마지막 결과를 가져간다. 마지막 결과가 15초보다 오래되면 빈 칸(timeout).
"""
import math
import re
import threading
from collections import deque

from .base import Availability, Channel, Field, Snapshot

FIELDS = {  # 필드 id: (dmon 머리줄 이름, 지표, 방향, 단위, 배율, 범위)
    1009: ("PCITX", "pcie_to_host", "to_host", "GBps", 1e-9, "pcie_tlp_with_headers"),
    1010: ("PCIRX", "pcie_from_host", "from_host", "GBps", 1e-9, "pcie_tlp_with_headers"),
    1011: ("NVLTX", "nvlink_tx", "tx", "GBps", 1e-9, "nvlink_total"),
    1012: ("NVLRX", "nvlink_rx", "rx", "GBps", 1e-9, "nvlink_total"),
    1005: ("DRAMA", "dram_active", None, "ratio", 1.0, None),
    1001: ("GRACT", "gr_engine_active", None, "ratio", 1.0, None),
    1002: ("SMACT", "sm_active", None, "ratio", 1.0, None),
    1003: ("SMOCC", "sm_occupancy", None, "ratio", 1.0, None),
    1004: ("TENSO", "tensor_active", None, "ratio", 1.0, None),
    150: ("TMPTR", "temperature", None, "degC", 1.0, None),
    155: ("POWER", "power", None, "W", 1.0, None),
    100: ("SMCLK", "sm_clock", None, "MHz", 1.0, None),
    101: ("MMCLK", "mem_clock", None, "MHz", 1.0, None),
    252: ("FBUSD", "mem_used", None, "GiB", 1 / 1024, None),
}
ACTIVITY = (1001, 1002, 1003, 1004, 1005)
DEVICE_STATE = (150, 155, 100, 101, 252)
# 시작 때 한 번 읽는 한도: 필드 id → (dmon 머리줄 이름, 한도를 붙일 필드, 배율)
LIMITS = {250: ("FBTTL", 252, 1 / 1024), 164: ("EPLMT", 155, 1.0), 113: ("SMMAX", 100, 1.0), 114: ("MMMAX", 101, 1.0)}
HEADER = {**{f: v[0] for f, v in FIELDS.items()}, **{f: v[0] for f, v in LIMITS.items()}}
# 시험 노드에서 다른 도구와 대조한 필드(PCIe: 페이로드 대비, 장치 상태: nvidia-smi 와 같은 값)
MEASURED = {1009, 1010, 150, 155, 100, 101, 252}
PROBE_TIMEOUT = 10.0
PROCS_MS = 5000
PROCS_CMD = ["nvidia-smi", "--query-compute-apps=gpu_bus_id,pid", "--format=csv,noheader"]


def parse_compute_apps(text):
    """nvidia-smi --query-compute-apps=gpu_bus_id,pid 출력 → {정규화한 BDF: 프로세스 수}."""
    from ..topology import normalize_bdf
    out = {}
    for line in (text or "").splitlines():
        parts = [p.strip() for p in line.split(",")]
        b = normalize_bdf(parts[0]) if parts and parts[0] else None
        if b and len(parts) >= 2 and parts[1].isdigit():
            out[b] = out.get(b, 0) + 1
    return out
MAX_FAILURES = 3


def parse_discovery(text):
    """`dcgmi discovery -l` → {DCGM GPU 번호: PCI 주소 문자열}."""
    out, cur = {}, None
    for line in (text or "").splitlines():
        m = re.match(r"^\|\s*(\d+)\s*\|", line)
        if m:
            cur = int(m.group(1))
        m = re.search(r"PCI Bus ID:\s*([0-9A-Fa-f]{4,8}:[0-9A-Fa-f]{2}:[0-9A-Fa-f]{2}\.[0-7])", line)
        if m and cur is not None:
            out[cur] = m.group(1)
    return out


class DmonParser:
    """dmon 출력 한 줄씩 → (GPU 번호, {필드 id: 값 또는 None}) 또는 None."""

    def __init__(self, fids):
        self.by_name = {HEADER[f]: f for f in fids}
        self.cols = None

    def feed(self, line):
        tok = line.split()
        if not tok:
            return None
        if tok[0] == "#Entity":
            self.cols = [self.by_name.get(t) for t in tok[1:]]
            return None
        if tok[0] != "GPU" or len(tok) < 3 or not tok[1].isdigit() or self.cols is None:
            return None
        vals = {}
        for fid, v in zip(self.cols, tok[2:]):
            if fid is None:
                continue
            try:
                x = float(v)
            except ValueError:
                x = None
            vals[fid] = x if x is not None and math.isfinite(x) else None
        return int(tok[1]), vals


class GpuChannel(Channel):
    name = "gpu"

    def __init__(self, dcgm_ms=500):
        self.dcgm_ms = dcgm_ms
        self.targets = {}           # DCGM 번호 → 대상 id
        self.fids = []
        self.want = {}              # (DCGM 번호, 필드) → 열을 만든 것만
        self.samples = {}           # (번호, 필드) → deque[(도착 시각, 값)]
        self.last_valid = {}        # (번호, 필드) → 마지막 유효 도착 시각
        self.lock = threading.Lock()
        self.proc = None
        self.threads = []
        self.failures = 0
        self.disabled = False
        self.last_read = None
        self.events = []            # (종류, 내용) — collect 가 가져가 events.jsonl 에 쓴다
        self.procs_targets = []     # 프로세스 수를 낼 GPU 대상 id
        self.procs = None           # (단조 시각, {BDF: 수}) 마지막 nvidia-smi 결과
        self.procs_stop = threading.Event()
        self.procs_thread = None

    def groups(self, mode):
        return {"gpu": 100, "gpu_procs": PROCS_MS}

    def _cmd(self, ms, count=None, extra=()):
        cmd = ["dcgmi", "dmon", "-e", ",".join(str(f) for f in [*self.fids, *extra]), "-d", str(ms)]
        return cmd + (["-c", str(count)] if count else [])

    # ------------------------------------------------------------------ 시작 전 확인
    def probe(self, env, topo, mode):
        gpus = [d for d in topo["devices"] if d["kind"] == "gpu"]
        if not gpus:
            return [], []
        r = env.run(["dcgmi", "discovery", "-l"], PROBE_TIMEOUT)
        mapping = parse_discovery(r.stdout) if r.status == "ok" else {}
        if not mapping:
            why = {"missing": "dcgmi 가 없다", "timeout": "dcgmi 가 응답하지 않는다"}.get(
                r.status, "DCGM 호스트 엔진에 연결하지 못했다(sudo systemctl start nvidia-dcgm)")
            return [], [Availability(self.name, d["id"], "unsupported", why) for d in gpus]
        from ..topology import normalize_bdf
        known = {d["id"] for d in gpus}
        for gid, bus in sorted(mapping.items()):
            b = normalize_bdf(bus)
            self.targets[gid] = b if b in known else f"gpu-dcgm:{gid}"
        links = {d["id"]: d["link"] for d in gpus}
        nvlink = any((d.get("gpu") or {}).get("nvlink_active") for d in gpus)
        self.fids = [1009, 1010, *ACTIVITY, *DEVICE_STATE] + ([1011, 1012] if nvlink else [])
        r = env.run(self._cmd(100, count=4, extra=list(LIMITS)), PROBE_TIMEOUT)
        seen, limit = {}, {}
        if r.status == "ok":
            parser = DmonParser(self.fids + list(LIMITS))
            for line in r.stdout.splitlines():
                row = parser.feed(line)
                if row:
                    gid, vals = row
                    for fid, v in vals.items():
                        if fid in LIMITS:
                            if v is not None and v > 0:
                                limit[(gid, LIMITS[fid][1])] = v * LIMITS[fid][2]
                            continue
                        seen[(gid, fid)] = seen.get((gid, fid), False) or v is not None
        fields, avail = [], []
        for gid, target in sorted(self.targets.items()):
            ok_any = False
            for fid in self.fids:
                hdr, metric, direction, unit, scale, scope = FIELDS[fid]
                if not seen.get((gid, fid)):
                    avail.append(Availability(self.name, target, "unsupported" if r.status == "ok" else "error",
                                              f"DCGM 필드 {fid}({hdr}): {'값이 없다(N/A)' if r.status == 'ok' else '시험 수집 실패'}",
                                              metric=metric))
                    continue
                ok_any = True
                self.want[(gid, fid)] = target
                ref = links.get(target)
                kind = "ratio" if unit == "ratio" else "rate" if unit == "GBps" else "gauge"
                dims = {"dcgm_gpu": gid, "dcgm_ms": self.dcgm_ms}
                if (gid, fid) in limit:
                    dims["limit"] = limit[(gid, fid)]
                fields.append(Field(self.name, "gpu", target, metric, unit, kind,
                                    (f"{gid}:{fid}:mean",), calc="state", scale=scale, scope=scope, direction=direction,
                                    source=f"DCGM {fid} {hdr}", verified="measured" if fid in MEASURED else "documented",
                                    dims=dims, topo_ref=ref))
                fields.append(Field(self.name, "gpu", target, f"{metric}_n", "count", "state", (f"{gid}:{fid}:n",),
                                    calc="state", source="창 안 샘플 줄 수", role="quality", quality_of=metric,
                                    dims={"dcgm_gpu": gid}, topo_ref=ref))
            unmapped = target.startswith("gpu-dcgm:")
            avail.append(Availability(self.name, target, "ok" if ok_any else "unsupported",
                                      "PCI 주소 대응 실패(unmapped): 토폴로지에 붙이지 않는다" if unmapped else ""))
        pr = env.run(PROCS_CMD, PROBE_TIMEOUT)          # GPU 를 쓰는 연산 프로세스 수
        for gid, target in sorted(self.targets.items()):
            if target.startswith("gpu-dcgm:"):
                continue
            if pr.status != "ok":
                avail.append(Availability(self.name, target, "unsupported",
                                          f"nvidia-smi --query-compute-apps: {pr.status}", metric="processes"))
                continue
            self.procs_targets.append(target)
            fields.append(Field(self.name, "gpu_procs", target, "processes", "count", "gauge", (f"procs:{target}",),
                                calc="state", source="nvidia-smi --query-compute-apps (연산 프로세스 수)",
                                verified="documented", topo_ref=links.get(target)))
        return fields, avail

    # ------------------------------------------------------------------ 스트림
    def start(self, env, clock):
        self.env, self.clock = env, clock
        self.last_read = clock.now()
        if self.want:
            self._spawn()
        if self.procs_targets:
            self.poll_procs()
            self.procs_thread = threading.Thread(target=self._procs_loop, name="gpu-procs", daemon=True)
            self.procs_thread.start()

    def poll_procs(self):
        """nvidia-smi 한 번 → 마지막 결과를 바꾼다. 실패하면 바꾸지 않는다(오래되면 read 가 빈 칸으로)."""
        r = self.env.run(PROCS_CMD, PROBE_TIMEOUT)
        if r.status == "ok":
            counts = parse_compute_apps(r.stdout)
            with self.lock:
                self.procs = (self.clock.now(), counts)

    def _procs_loop(self):
        while not self.procs_stop.wait(PROCS_MS / 1000):
            try:
                self.poll_procs()
            except Exception as e:           # 한 번 실패해도 다음 주기에 다시
                self.events.append(("gpu_procs_error", f"{type(e).__name__}: {e}"[:200]))

    def _spawn(self):
        with self.lock:
            self.samples = {k: deque() for k in self.want}
            self.seen_gpu = set()
        self.started_at = self.clock.now()
        self.got_valid = False
        try:
            self.proc = self.env.popen(self._cmd(self.dcgm_ms))
        except OSError as e:
            self.proc = None
            self._failed(f"실행 실패: {e}")
            return
        parser = DmonParser(self.fids)
        out = threading.Thread(target=self._read_stdout, args=(self.proc, parser), daemon=True)
        err = threading.Thread(target=self._drain, args=(self.proc.stderr,), daemon=True)
        self.threads = [out, err]
        out.start()
        err.start()

    def _read_stdout(self, proc, parser):
        for line in proc.stdout:
            if line.startswith("Error"):
                self.events.append(("dcgm_error", line.strip()[:200]))
                continue
            row = parser.feed(line)
            if not row:
                continue
            gid, vals = row
            t = self.clock.now()
            with self.lock:
                if gid not in self.seen_gpu:          # 첫 샘플은 누적값이 섞인다
                    self.seen_gpu.add(gid)
                    continue
                for fid, v in vals.items():
                    if v is None or (gid, fid) not in self.samples:
                        continue
                    self.samples[(gid, fid)].append((t, v))
                    self.last_valid[(gid, fid)] = t
                    self.got_valid = True

    @staticmethod
    def _drain(stream):
        for _ in stream:
            pass

    def _failed(self, why):
        self.failures += 1
        self.events.append(("dcgm_restart" if self.failures < MAX_FAILURES else "dcgm_disabled", why))
        if self.failures >= MAX_FAILURES:
            self.disabled = True

    def _kill(self):
        p, self.proc = self.proc, None
        if p is None:
            return
        try:
            p.terminate()
            p.wait(timeout=2)
        except Exception:
            try:
                p.kill()
                p.wait(timeout=2)
            except Exception:
                pass
        for th in self.threads:
            th.join(timeout=1)

    def _supervise(self, now):
        """프로세스가 끝났거나 모든 필드가 멎었으면 다시 띄운다."""
        if self.disabled or not self.want:
            return
        stall = max(5 * self.dcgm_ms / 1000, 2.0)
        first_deadline = 10.0
        if self.got_valid and self.failures:
            self.failures = 0                       # 다시 띄운 뒤 유효 값을 받았다
        dead = self.proc is None or self.proc.poll() is not None
        newest = max((self.last_valid.get(k, 0) for k in self.want), default=0)
        stalled = (newest < self.started_at and now - self.started_at > first_deadline) or \
                  (newest >= self.started_at and now - newest > stall)
        if dead or stalled:
            self._kill()
            self._failed("프로세스가 끝났다" if dead else "유효 값이 오지 않는다")
            if not self.disabled:
                self._spawn()

    def read(self, env, group, clock):
        if group == "gpu_procs":
            t0 = clock.now()
            with self.lock:
                procs = self.procs
            values, fail = {}, {}
            for target in self.procs_targets:
                if procs is None or t0 - procs[0] > 3 * PROCS_MS / 1000:
                    fail[target] = "timeout"
                else:
                    values[f"procs:{target}"] = procs[1].get(target, 0)
            return Snapshot(t0, clock.now(), values, fail)
        t0 = clock.now()
        start, self.last_read = self.last_read, t0
        self._supervise(t0)
        values, fail = {}, {}
        stall = max(5 * self.dcgm_ms / 1000, 2.0)
        with self.lock:
            for (gid, fid), target in self.want.items():
                q = self.samples.get((gid, fid), deque())
                while q and q[0][0] <= start:
                    q.popleft()
                got = [v for t, v in q if t <= t0]
                while q and q[0][0] <= t0:
                    q.popleft()
                values[f"{gid}:{fid}:n"] = len(got)
                if got:
                    values[f"{gid}:{fid}:mean"] = sum(got) / len(got)
                elif self.disabled:
                    fail[target] = "error"
                elif t0 - self.last_valid.get((gid, fid), -math.inf) > stall and t0 - self.started_at > stall:
                    fail[target] = "timeout"
        return Snapshot(t0, clock.now(), values, fail)

    def stop(self):
        self.procs_stop.set()
        if self.procs_thread is not None:
            self.procs_thread.join(timeout=PROBE_TIMEOUT + 1)
        self._kill()
