# Copyright 2026 ACRYL Inc. and the JONATHAN GPUBASE Fabric contributors
# SPDX-License-Identifier: MPL-2.0
#
# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""통합 수집: 틱 격자에 맞춰 묶음별로 읽고 실행 폴더에 남긴다.

실행 폴더(DIR)
  .lock          실행 중 점유 표시(O_EXCL 로 만든다)
  run.json       gpubase-fabric.observation-run/v1alpha1: 설정, 가용성, 열 사전, 상태
  topology.json  gpubase-fabric.topology/v1alpha1
  series.csv     한 줄 = 한 틱. 고정 열, 묶음별 창·상태·실패 열, 값 열
  events.jsonl   사람이 읽는 실패·복구 기록(상한 있음, 계약 밖)
  marks.csv      (명령을 감쌀 때) 작업이 PROF_MARK 로 남기는 구간 표시(marks.py)

규칙
- 틱은 UTC 간격 배수(clock.TickGrid). 첫 틱은 기준 스냅샷만 읽고 줄을 쓰지 않는다.
- 모든 묶음은 첫 틱에 기준 스냅샷을 잡는다. 주기가 간격보다 긴 묶음은 그 뒤 격자점 번호가 주기의 배수일
  때만 읽는다(노드가 달라도 같은 틱에 읽는다). 그래서 첫 창은 주기보다 짧을 수 있다. 읽지 않은 줄은
  status=skip, 값·창 열은 빈 칸이다.
- 묶음의 창 = 직전 성공 읽기 ~ 이번 읽기(스냅샷 읽기 중앙 시각). 읽기가 실패하면 창이 비고, 다음 성공
  읽기의 창이 그만큼 길다.
- 줄 하나를 한 번에 쓰고 flush 한다(store.RowStore). 끝낼 때 CSV 닫기 → (프로파일·작업) summary.json → run.json
  최종 상태 → (--html) 마지막 페이지 → .lock 삭제.
- --html: 수집 중에는 페이지를 별도 프로세스(page.spawn)가 실행 폴더를 읽어 그린다. 수집 프로세스는 그리지
  않는다(GIL 을 나누면 0.1초 간격에서 틱을 놓친다). 명령을 감싼 실행(작업 프로파일)은 사후에 보는 것이라 수집
  중 페이지를 그리지 않고 끝날 때 보고서 한 장만 쓴다.
- 보관 한도(--keep, 기본 1800초): 명령을 감싸지 않은 실행은 디스크에 최근 그만큼만 남긴다(약 5분마다 앞을
  잘라 낸다). 오래 보관하는 일은 실행 폴더가 아니라 외부 시계열 저장소가 맡는다.
- 구간 표시: 감싼 작업이 PROF_MARK 로 start 를 처음 남기면 그때부터 표시한 구간(앞뒤 --pre·--post 여유)만
  series.csv 에 남는다. 그 전에 쓴 줄은 작업 전 기준 구간(--pre)만 남기고 지운다. 표시가 없으면 작업 전체가
  남는다(store.py). 감싸지 않은 실행도 marks.csv 를 만들어 경로를 알려 준다. 같이 도는 작업들이 그 파일에
  구간·진행량을 남겨도 저장 방식(최근 --keep)은 바뀌지 않는다(marks.py).
- run.json 의 clock.wall_minus_series_ms: 쓸 때의 벽시계 − 행 시각(단조 시계 기준). 표시는 벽시계로 적으므로
  NTP 가 벽시계를 옮겼으면 이만큼 어긋난다.
- `-- 명령`(task.Task): 기준 구간(pre) → 작업 → 끝난 뒤 꼬리 구간(post) 만큼 모으고 끝낸다. 작업의 시작·끝·
  종료 코드는 run.json 의 task 에. 수집이 먼저 끝나면(SIGTERM, Ctrl-C) 작업을 끝낸다. 작업이 쓸 수 있었던
  CPU·메모리 노드(스레드 친화성 합집합, cgroup 제한)는 task.placement 에(placement.py).
"""
import csv
import io
import json
import os
import signal
import socket
import subprocess
import sys
import time
import uuid

from . import VERSION
from . import topology as tp
from . import topology_enrich
from .channels.base import compute, group_status
from .channels.gpu import GpuChannel
from .channels.kernel import KernelChannel
from .channels.link import LinkChannel
from .channels.mbm import MbmChannel
from .channels.memory import MemoryChannel
from .channels.pause import PauseChannel
from .channels.rnic import RnicChannel
from .channels.task import TaskChannel
from .clock import MIN_INTERVAL_MS, Clock, TickGrid, iso_utc
from . import marks
from . import page
from . import prom
from . import summary
from .placement import PlacementSampler
from .run import ColumnSet, dumps, prepare_out_file, write_atomic
from .store import RowStore
from .task import Task

RUN_SCHEMA = "gpubase-fabric.observation-run/v1alpha1"
DEFAULT_INTERVAL_MS = {"always": 1000, "profile": 100}
DEFAULT_KEEP_S = 1800     # 명령을 감싸지 않은 실행(모니터링)은 디스크에 최근 30분만 남긴다
EVENTS_MAX = 10000
PAGE_WAIT_S = 30          # 끝낼 때 수집 중 페이지 프로세스를 기다리는 상한
CHANNELS = {"link": LinkChannel, "rnic": RnicChannel, "pause": PauseChannel, "kernel": KernelChannel,
            "memory": MemoryChannel, "mbm": MbmChannel, "gpu": GpuChannel, "task": TaskChannel}


class RunFolderError(RuntimeError):
    pass


def claim(out):
    """실행 폴더를 점유한다: 비었는지 보고 → .lock 을 O_EXCL 로 만들고 → 다시 본다."""
    os.makedirs(out, exist_ok=True)
    if [n for n in os.listdir(out) if n != ".lock"]:
        raise RunFolderError(f"{out}: 비어 있지 않다(실행 하나에 폴더 하나)")
    try:
        fd = os.open(os.path.join(out, ".lock"), os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o644)
    except FileExistsError:
        raise RunFolderError(f"{out}: 다른 수집이 쓰고 있다(.lock)") from None
    os.write(fd, f"{os.getpid()}\n".encode())
    os.close(fd)
    if [n for n in os.listdir(out) if n != ".lock"]:
        os.unlink(os.path.join(out, ".lock"))
        raise RunFolderError(f"{out}: 점유하는 사이 다른 파일이 생겼다")


class Events:
    def __init__(self, path):
        self.f = open(path, "a", encoding="utf-8")
        self.n, self.dropped = 0, {}

    def add(self, utc_ms, kind, **kw):
        if self.n >= EVENTS_MAX:
            self.dropped[kind] = self.dropped.get(kind, 0) + 1
            return
        self.f.write(json.dumps({"t_ms": utc_ms, "kind": kind, **kw}, ensure_ascii=False) + "\n")
        self.f.flush()
        self.n += 1

    def close(self):
        self.f.close()


class NullEvents:
    dropped = {}

    def add(self, *a, **kw):
        pass

    def close(self):
        pass


class Collector:
    """out=None 이면 파일을 만들지 않고 줄마다 on_row(줄 dict) 만 부른다(watch). 이때 --html 은 쓰지 않는다.

    render(out, html, window_s, refresh_s) → 프로세스 비슷한 것(poll, wait, kill, returncode, stderr):
    수집 중 페이지를 그린다. 기본은 page.spawn(별도 프로세스). 테스트가 바꿔 넣는다.
    """

    def __init__(self, env, out, mode="always", interval_ms=None, duration_s=None, channels=None, tools=True,
                 node=None, argv=None, clock=None, sleep=time.sleep, html=None, html_every_s=10, html_window_s=1800,
                 on_row=None, max_rows=None, render=None, task=None, pre_s=2.0, post_s=2.0, keep_s=None, prom=None):
        self.env, self.out, self.mode = env, out, mode
        self.interval_ms = int(interval_ms or DEFAULT_INTERVAL_MS[mode])
        self.duration_s = duration_s
        # task 채널은 명령을 감쌀 때만, 그리고 감싸면 늘 켠다(--channels 와 상관없이)
        self.names = [n for n in (channels or CHANNELS) if n != "task"] + (["task"] if task is not None else [])
        self.tools, self.node, self.argv = tools, node, argv or []
        self.clock = clock or Clock()
        self.sleep = sleep
        self.stopping = False
        self.status = "running"
        self.claimed = False
        self.html, self.html_every_ms, self.html_window_s = html, int(html_every_s * 1000), html_window_s
        self.on_row, self.max_rows = on_row, max_rows
        self.render = render or page.spawn
        self.task, self.pre_s, self.post_s = task, pre_s, post_s
        self.keep_s = keep_s
        self.prom = prom             # prom.Exporter: 줄마다 최신 값을 게이지로(collect --prometheus)
        self._render = None          # 수집 중 페이지를 그리는 프로세스

    # ------------------------------------------------------------------ 준비
    def prepare(self):
        if self.out is not None:
            claim(self.out)
            self.claimed = True
        env = self.env
        self.marks = None
        if self.out is not None:          # 작업이 구간 표시·진행량을 남길 파일(머리줄만)
            mp = os.path.abspath(os.path.join(self.out, marks.FILE))
            with open(mp, "w", encoding="utf-8") as f:
                f.write(marks.HEADER)
            self.marks = marks.Reader(mp)
            if self.task is not None:
                self.task.env[marks.ENV] = mp
            else:                         # 상시: 저장 방식은 그대로, 같이 도는 작업이 표시를 남길 수 있다
                print(f"작업 표시 파일: PROF_MARK={mp}", file=sys.stderr)
        if self.task is not None:
            self.task.spawn()          # 작업 카운터를 붙일 수 있게 pid 를 먼저 정한다(신호 전까지 실행하지 않는다)
        self.topo = tp.build(env, node=self.node)
        topology_enrich.enrich(self.topo, env, tools=self.tools)
        self.channels, fields, avail, groups = [], [], [], {}
        for name in self.names:
            ch = CHANNELS[name]()
            if isinstance(ch, PauseChannel):
                ch.deadline_s = self.interval_ms / 2000
            if isinstance(ch, TaskChannel):
                ch.pid = self.task.pid if self.task is not None else None
            if isinstance(ch, GpuChannel):    # 상시: 간격의 절반(1 s → 500 ms), 프로파일: 100 ms
                ch.dcgm_ms = 100 if self.mode == "profile" else max(100, self.interval_ms // 2)
            f, a = ch.probe(env, self.topo, self.mode)
            self.channels.append(ch)
            fields += f
            avail += [x.as_dict() for x in a]
            for g, min_ms in ch.groups(self.mode).items():
                if any(x.group == g for x in f):
                    ticks = max(1, -(-max(min_ms, self.interval_ms) // self.interval_ms))
                    groups[g] = {"channel": ch, "period_ticks": ticks, "period_ms": ticks * self.interval_ms}
        self.groups = groups
        self.columns = ColumnSet(fields, list(groups))
        self.fields_by_group = {g: [f for f in self.columns.fields if f.group == g] for g in groups}
        self.availability = avail
        self.run_id = str(uuid.uuid4())
        self.started_ms = self.clock.utc_ms(self.clock.now())
        self.header = self.columns.header()
        if self.prom is not None:
            self.prom.configure(self.columns.dictionary())
        self.rows = 0
        if self.out is None:
            self.events = NullEvents()
        else:
            write_atomic(os.path.join(self.out, "topology.json"), dumps(self.topo))
            self.write_run_json()
            self.store = RowStore(os.path.join(self.out, "series.csv"), self._line(self.header), self.interval_ms,
                                  keep_ms=round(self.keep_s * 1000) if self.keep_s else None,
                                  pre_ms=round(self.pre_s * 1000), post_ms=round(self.post_s * 1000))
            self.events = Events(os.path.join(self.out, "events.jsonl"))
        for ch in self.channels:
            ch.start(env, self.clock)

    def run_doc(self, ended_ms=None):
        return {
            "schema": RUN_SCHEMA, "run_id": self.run_id, "node": self.node or socket.gethostname(),
            "tool_version": VERSION, "argv": self.argv, "mode": self.mode, "interval_ms": self.interval_ms,
            "mono0": self.clock.mono0, "wall0_ms": round(self.clock.wall0 * 1000),
            "started_ms": self.started_ms, "ended_ms": ended_ms, "status": self.status,
            "rows": self.store.rows if getattr(self, "store", None) else getattr(self, "rows", 0),
            **({"store": self.store.as_dict()} if getattr(self, "store", None) else {}),
            "groups": {g: {"channel": v["channel"].name, "period_ms": v["period_ms"]} for g, v in self.groups.items()},
            "availability": self.availability, "columns": self.columns.dictionary(),
            "events_dropped": getattr(getattr(self, "events", None), "dropped", {}),
            **({"task": {**self.task.as_dict(),
                         **({"placement": self.placement.as_dict()} if getattr(self, "placement", None) else {})},
                "pre_s": self.pre_s, "post_s": self.post_s} if self.task is not None else {}),
            **({"marks": {"file": marks.FILE, "env": marks.ENV, "bad_lines": self.marks.bad,
                          "segments_only_storage": self.task is not None}}
               if getattr(self, "marks", None) is not None else {}),
            "clock": {"wall_minus_series_ms": self.clock.skew_ms()} if hasattr(self.clock, "skew_ms") else {},
        }

    def write_run_json(self, ended_ms=None):
        write_atomic(os.path.join(self.out, "run.json"), dumps(self.run_doc(ended_ms)))

    @staticmethod
    def _line(cells):
        buf = io.StringIO()
        csv.writer(buf, lineterminator="\n").writerow(cells)
        return buf.getvalue()

    # ------------------------------------------------------------------ 한 틱
    def _read(self, g, tick_ms):
        info = self.groups[g]
        try:
            return info["channel"].read(self.env, g, self.clock), "ok"
        except Exception as e:        # 채널 하나가 죽어도 다른 묶음은 계속한다
            self.events.add(tick_ms, "read_error", group=g, error=f"{type(e).__name__}: {e}")
            return None, "error"

    def tick(self, tick_ms, skipped, prev):
        start = self.clock.now()
        index = tick_ms // self.interval_ms
        row = {"tick_ms": tick_ms, "t_end": iso_utc(tick_ms), "skipped_ticks": skipped,
               "window_ok": int(self.clock.utc_ms(start) - tick_ms <= 0.2 * self.interval_ms)}
        for g, info in self.groups.items():
            # 기준 스냅샷은 모든 묶음이 첫 틱에 잡는다. 그 뒤로는 격자점 번호가 주기의 배수일 때만 읽는다
            if g in prev and index % info["period_ticks"]:
                row[f"status.{g}"] = "skip"
                continue
            snap, st = self._read(g, tick_ms)
            evs = getattr(info["channel"], "events", None)
            while evs:
                kind, what = evs.pop(0)
                self.events.add(tick_ms, kind, group=g, detail=what)
            if snap is None:
                row[f"status.{g}"] = st
                continue
            old = prev.get(g)
            values, fail, reset = compute(self.fields_by_group[g], old, snap)
            prev[g] = snap
            if old is None:            # 이 묶음의 첫 스냅샷(기준)
                row[f"status.{g}"] = "skip"
                continue
            row.update(values)
            row[f"status.{g}"] = group_status(values, fail, reset)
            row[f"fail.{g}"] = " ".join(f"{t}={c}" for t, c in sorted(fail.items()))
            row[f"win.{g}.start_ms"] = self.clock.utc_ms(old.t)
            row[f"win.{g}.end_ms"] = self.clock.utc_ms(snap.t)
            if fail:
                self.events.add(tick_ms, "fail", group=g, targets=fail)
        row["read_ms"] = round((self.clock.now() - start) * 1000, 3)
        return row

    def _fmt(self, v):
        if v is None:
            return ""
        if isinstance(v, float):
            return f"{v:.6g}"
        return v

    # ------------------------------------------------------------------ 돌리기
    def run(self):
        try:
            self.prepare()
            grid = TickGrid(self.clock, self.interval_ms)
            first, prev, skipped, end_at = None, {}, 0, None
            while not self.stopping:
                grid.sleep_until_next(self.sleep)
                tick_ms = grid.next_ms
                if first is None:
                    first = tick_ms
                row = self.tick(tick_ms, skipped, prev)
                if self.marks is not None and self.task is not None:     # 상시는 끝날 때 한 번만 읽는다
                    new = self.marks.new()
                    if new:
                        self.store.on_marks(sorted(new))
                        self.events.add(tick_ms, "marks", count=len(new), segments_only=self.store.segments_only)
                if tick_ms != first:
                    cells = [self._fmt(row.get(c)) for c in self.header]
                    if self.out is not None:
                        self.store.add(tick_ms, self._line(cells))
                    self.rows += 1
                    if self.on_row:
                        self.on_row(row)
                    if self.prom is not None:
                        self.prom.update(row)
                    if self.max_rows and self.rows >= self.max_rows:
                        break
                    if (self.html and self.out is not None and self.task is None
                            and tick_ms % self.html_every_ms < self.interval_ms):
                        self.write_html(live=True)     # 작업 프로파일은 사후에 본다(끝날 때 한 장)
                if self.task is not None:
                    end_at = self._step_task(tick_ms, first, end_at)
                    if end_at is not None and self.clock.now() >= end_at:
                        break
                skipped = grid.advance(self.clock.now())
                if skipped:
                    self.events.add(tick_ms, "skipped_ticks", count=skipped)
                if self.duration_s is not None and grid.next_ms - first > self.duration_s * 1000:
                    break
            self.status = "interrupted" if self.stopping else "finished"
        except KeyboardInterrupt:
            self.status = "interrupted"
        except Exception:
            self.status = "failed"
            raise
        finally:
            self.finish()
        return self.status

    def _step_task(self, tick_ms, first, end_at):
        """기준 구간이 지나면 작업을 시작하고, 끝나면 꼬리 구간 뒤의 마감(단조 시각)을 정한다."""
        t = self.task
        if t.status == "pending" and tick_ms - first >= self.pre_s * 1000:
            ok = t.start()
            self.events.add(tick_ms, "task_start" if ok else "task_exec_failed", **({} if ok else {"error": t.error}))
            if getattr(self, "store", None) is not None:
                self.store.base_end_ms = tick_ms      # 이 틱의 줄까지가 작업 전 기준 구간
            if ok:                                     # 작업이 실제로 쓸 수 있는 CPU·메모리 노드(느린 주기)
                self.placement = PlacementSampler(self.env, t.pid)
                self.placement.start()
            if self.out is not None:
                self.write_run_json()
        if end_at is None and t.status != "pending" and t.done:
            self.events.add(self.clock.utc_ms(t.end_mono), "task_end", exit_code=t.exit_code, signal=t.signal)
            end_at = t.end_mono + self.post_s
        return end_at

    def write_summary(self, ended_ms):
        """프로파일(또는 작업을 감싼) 실행이 끝날 때 summary.json(실행 전체 + 작업 구간)."""
        run = self.run_doc(ended_ms)
        rows = page.tail_rows(os.path.join(self.out, "series.csv"))
        segs, points = summary.marks_of(run, self.out)
        doc = summary.build(run, self.topo, rows, summary.intervals_for(run, rows, segs), segs, points)
        write_atomic(os.path.join(self.out, "summary.json"), dumps(doc))

    def _now_ms(self):
        return self.clock.utc_ms(self.clock.now())

    def _reap(self, wait_s=None):
        """앞의 페이지 프로세스가 끝났으면 거둔다(실패면 events 에 남긴다). 아직 돌고 있으면 False.
        wait_s 를 주면 그만큼 기다리고, 그래도 안 끝나면 죽인다(html_timeout)."""
        p = self._render
        if p is None:
            return True
        if wait_s is not None and p.poll() is None:
            try:
                p.wait(timeout=wait_s)
            except subprocess.TimeoutExpired:
                self.events.add(self._now_ms(), "html_timeout", waited_s=wait_s)
                try:
                    p.kill()
                    p.wait(timeout=5)
                except Exception:
                    pass
        if p.poll() is None:
            return False
        err = ""
        f = getattr(p, "errfile", None)
        if f is not None:
            try:
                f.seek(0)
                err = f.read().decode("utf-8", "replace")
            finally:
                f.close()
        if p.returncode:
            self.events.add(self._now_ms(), "html_error", returncode=p.returncode, error=err.strip()[-500:])
        self._render = None
        return True

    def write_html(self, live):
        """모니터링 페이지: 위 토폴로지·용량, 아래 최근 창의 타임라인.

        수집 중(live)에는 별도 프로세스를 띄워 그리고 기다리지 않는다. 앞의 프로세스가 아직 돌고 있으면 이번
        갱신은 건너뛴다. 끝낼 때(finish)는 앞의 프로세스를 먼저 거두고, 최종 run.json 을 쓴 뒤 마지막 판을 이
        프로세스에서 디스크의 실행 폴더로 그린다. 마지막 판을 못 그리면 새로고침하지 않는 짧은 안내 판을 쓴다.
        """
        if live:
            if not self._reap():
                return
            try:
                self._render = self.render(self.out, self.html, self.html_window_s, self.html_every_ms / 1000)
            except OSError as e:
                self.events.add(self._now_ms(), "html_error", error=str(e))
            return
        try:
            text = page.render_run(self.out, None if self.task is not None else self.html_window_s)
        except Exception as e:          # 깨진 파일 등: 마지막 판 대신 안내 판(수집 결과는 그대로)
            self.events.add(self._now_ms(), "html_error", error=f"{type(e).__name__}: {e}")
            text = page.failed_page(self.out, f"{type(e).__name__}: {e}")
        try:
            write_atomic(self.html, text)
        except OSError as e:
            self.events.add(self._now_ms(), "html_error", error=str(e))

    def finish(self):
        """끝내는 순서: 채널 멈춤 → CSV 닫기 → 수집 중 페이지 프로세스 거두기 → 최종 run.json → 마지막 판
        → events 닫기 → .lock 삭제. 한 단계가 실패해도 뒤 단계(특히 .lock 삭제)는 한다. 첫 예외는 다시 낸다."""
        if self.task is not None:
            try:
                self.task.terminate()          # 수집이 먼저 끝났으면 작업도 끝낸다(이미 끝났으면 아무것도 안 한다)
            except Exception:
                pass
        for ch in getattr(self, "channels", []):
            try:
                ch.stop()
            except Exception:
                pass
        if not self.claimed:          # 점유하지 못했으면(또는 watch) 파일은 건드리지 않는다
            return
        errors = []

        def step(fn):
            try:
                fn()
            except Exception as e:
                errors.append(e)
        if getattr(self, "placement", None) is not None:
            step(self.placement.stop)
        if getattr(self, "store", None):
            step(self.store.close)
        if getattr(self, "marks", None) is not None:
            step(self.marks.new)              # 끝에 덧붙은 줄까지 읽어 깨진 줄 수를 맞춘다
        if getattr(self, "events", None):
            step(lambda: self._reap(wait_s=PAGE_WAIT_S))
        if getattr(self, "columns", None) is not None:
            ended = self._now_ms()
            if self.mode == "profile" or self.task is not None:
                step(lambda: self.write_summary(ended))
            step(lambda: self.write_run_json(ended))
            if self.html and getattr(self, "events", None):
                step(lambda: self.write_html(live=False))
        if getattr(self, "events", None):
            step(self.events.close)
        lock = os.path.join(self.out, ".lock")
        if os.path.exists(lock):
            os.unlink(lock)
        if errors:
            raise errors[0]

    def stop(self, *_):
        self.stopping = True


def cmd_collect(args, env=None):
    from .hostenv import HostEnv
    env = env or HostEnv()
    names = args.channels.split(",") if args.channels else None
    for n in names or []:
        if n not in CHANNELS:
            print(f"알 수 없는 채널: {n} (가능: {', '.join(CHANNELS)})", file=sys.stderr)
            return 2
    if args.interval is not None and round(args.interval * 1000) < MIN_INTERVAL_MS:
        print(f"간격은 {MIN_INTERVAL_MS / 1000:g}초 이상이어야 한다: {args.interval:g}", file=sys.stderr)
        return 2         # 실행 폴더를 만들기 전에 거부한다
    command = list(args.command or [])
    if command and command[0] == "--":
        command = command[1:]
    if command and args.duration is not None:
        print("명령을 감싸면 --duration 대신 작업이 끝날 때까지 모은다(--pre, --post)", file=sys.stderr)
        return 2
    if args.pre < 0 or args.post < 0:
        print("--pre, --post 는 0 이상이어야 한다", file=sys.stderr)
        return 2
    if command and args.keep is not None:
        print("명령을 감싸면 --keep 대신 작업이 표시한 구간(PROF_MARK)만, 표시가 없으면 작업 전체를 남긴다", file=sys.stderr)
        return 2
    if args.keep is not None and args.keep < 0:
        print("--keep 은 0 이상이어야 한다(0 = 다 남김)", file=sys.stderr)
        return 2
    keep_s = None if command else (DEFAULT_KEEP_S if args.keep is None else (args.keep or None))
    mode = args.mode or ("profile" if command else "always")
    argv = list(getattr(args, "argv", None) or [])
    if args.redact_cmd and "--" in argv:
        argv = argv[:argv.index("--") + 1] + ["<redacted>"]
    if args.html and not (args.html_every >= 1 and args.html_window > 0):
        print("--html-every 는 1초 이상, --html-window 는 0보다 커야 한다(페이지 새로고침은 초 단위)", file=sys.stderr)
        return 2
    if args.html and page.collides(args.out, args.html):
        print(f"{args.html}: 실행 폴더의 {page.collides(args.out, args.html)} 와 같은 파일이다", file=sys.stderr)
        return 2
    why = prepare_out_file(args.html)          # 수집을 다 하고 나서 페이지를 못 쓰는 일이 없게 미리
    if why:
        print(why, file=sys.stderr)
        return 2
    exporter, server = None, None
    if args.prometheus is not None:        # 수집을 시작하기 전에 포트를 연다(못 열면 바로 끝낸다)
        exporter = prom.Exporter()
        try:
            server = prom.serve(exporter, args.prometheus, args.prometheus_addr)
        except OSError as e:
            print(f"Prometheus 포트를 열 수 없다({args.prometheus_addr}:{args.prometheus}): {e.strerror or e}",
                  file=sys.stderr)
            return 2
    clock = Clock()
    task = Task(command, clock, redact=args.redact_cmd) if command else None
    c = Collector(env, args.out, mode=mode, interval_ms=round(args.interval * 1000) if args.interval else None,
                  duration_s=args.duration, channels=names, tools=not args.no_tools, node=args.node,
                  argv=argv, clock=clock, html=args.html, html_every_s=args.html_every,
                  html_window_s=args.html_window, task=task, pre_s=args.pre, post_s=args.post, keep_s=keep_s,
                  prom=exporter)
    old = {s: signal.signal(s, c.stop) for s in (signal.SIGTERM,)}
    try:
        status = c.run()
    except RunFolderError as e:
        print(e, file=sys.stderr)
        return 2
    except prom.PromError as e:          # Prometheus 계열이 겹친다
        print(e, file=sys.stderr)
        return 2
    finally:
        for s, h in old.items():
            signal.signal(s, h)
        if server is not None:
            server.shutdown()
            server.server_close()
    if task is not None and status != "failed":
        if task.status == "exec_failed":
            return 127
        if task.signal:
            return 128 + task.signal
        if task.exit_code is not None:
            return task.exit_code          # 감싼 작업의 종료 코드를 그대로(스크립트에서 이어 쓰게)
    return 0 if status in ("finished", "interrupted") else 1
