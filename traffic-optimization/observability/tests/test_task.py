# Copyright 2026 ACRYL Inc. and the JONATHAN GPUBASE Fabric contributors
# SPDX-License-Identifier: MPL-2.0
#
# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""collect -- 명령: 감독 프로세스, 기준·꼬리 구간, 종료 코드, exec 실패, 중간에 끝내기. 가짜 호스트 + 실제 sh 작업."""
import csv
import json
import os
import threading
import time

from observability.__main__ import main
from observability.clock import Clock
from observability.collect import Collector
from observability.task import Task

from test_collect import host        # noqa: F401  (fixture)

FAST = ["-i", "0.05", "--channels", "link", "--no-tools", "--pre", "0.2", "--post", "0.2"]


def load(out):
    run = json.load(open(out / "run.json"))
    rows = list(csv.DictReader(open(out / "series.csv")))
    return run, rows


def test_a_wrapped_command_runs_between_a_baseline_and_a_tail(host, tmp_path, capfd):
    h, env, stats = host
    out = tmp_path / "r"
    rc = main(["collect", "--out", str(out), *FAST, "--", "sh", "-c", "echo hello-from-job; sleep 0.3; exit 3"], env=env)
    assert rc == 3                                                  # 작업의 종료 코드를 그대로
    assert "hello-from-job" in capfd.readouterr().out               # 작업 출력은 그대로 나온다
    run, rows = load(out)
    t = run["task"]
    assert run["status"] == "finished" and run["mode"] == "profile"   # 명령을 감싸면 기본이 profile
    assert t["status"] == "finished" and t["exit_code"] == 3 and t["signal"] is None
    assert t["argv"] == ["sh", "-c", "echo hello-from-job; sleep 0.3; exit 3"]
    assert 250 <= t["end_ms"] - t["start_ms"] <= 1500
    ticks = [int(r["tick_ms"]) for r in rows]
    assert min(ticks) < t["start_ms"] - 100 and max(ticks) > t["end_ms"] + 100   # 앞뒤 구간이 있다
    kinds = [json.loads(x)["kind"] for x in open(out / "events.jsonl")]
    assert "task_start" in kinds and "task_end" in kinds


def test_a_command_that_cannot_start_is_reported_as_127(host, tmp_path):
    h, env, stats = host
    out = tmp_path / "r"
    assert main(["collect", "--out", str(out), *FAST, "--", "no-such-command-xyz"], env=env) == 127
    run, rows = load(out)
    assert run["task"]["status"] == "exec_failed" and run["task"]["error"].startswith("2 ")    # ENOENT
    assert run["status"] == "finished"


def test_duration_and_a_command_do_not_mix(host, tmp_path):
    h, env, stats = host
    assert main(["collect", "--out", str(tmp_path / "r"), "--duration", "1", "--", "true"], env=env) == 2
    assert not (tmp_path / "r").exists()


def test_redacted_commands_leave_no_trace_in_run_json(host, tmp_path):
    h, env, stats = host
    out = tmp_path / "r"
    assert main(["collect", "--out", str(out), *FAST, "--redact-cmd", "--", "sh", "-c", "exit 0 # secret-token"],
                env=env) == 0
    text = (out / "run.json").read_text()
    assert "secret-token" not in text and json.loads(text)["task"]["argv"] == ["<redacted>"]


def test_stopping_the_collection_ends_the_job(host, tmp_path):
    h, env, stats = host
    clock = Clock()
    task = Task(["sleep", "30"], clock)
    c = Collector(env, str(tmp_path / "r"), mode="profile", interval_ms=50, channels=["link"], tools=False,
                  clock=clock, task=task, pre_s=0.1, post_s=0.1)
    threading.Timer(0.6, c.stop).start()
    t0 = time.time()
    assert c.run() == "interrupted"
    assert time.time() - t0 < 10
    run = json.load(open(tmp_path / "r" / "run.json"))
    assert run["task"]["status"] == "killed" and run["task"]["signal"] == 15


def test_a_supervisor_that_never_gets_the_signal_runs_nothing(tmp_path):
    marker = tmp_path / "ran"
    task = Task(["sh", "-c", f"touch {marker}"], Clock())
    task.spawn()
    task.terminate()                     # 신호 전에 수집이 끝났다
    assert task.status == "not_started" and task.proc.returncode == 125
    assert not marker.exists()


def test_the_supervisor_does_not_import_from_the_working_directory(host, tmp_path, monkeypatch):
    """감독은 -I -S 로 뜨고 패키지를 import 하지 않는다. 작업 폴더에 같은 이름 패키지가 있어도 섞이지 않는다."""
    h, env, stats = host
    shadow = tmp_path / "work" / "observability"
    shadow.mkdir(parents=True)
    (shadow / "__init__.py").write_text("raise SystemExit('shadow imported')\n")
    monkeypatch.chdir(tmp_path / "work")
    out = tmp_path / "r"
    assert main(["collect", "--out", str(out), *FAST, "--", "sh", "-c", "pwd > where.txt"], env=env) == 0
    assert (tmp_path / "work" / "where.txt").read_text().strip() == os.fspath(tmp_path / "work")   # 작업 폴더는 그대로
