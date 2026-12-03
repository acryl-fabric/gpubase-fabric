# Copyright 2026 ACRYL Inc. and the JONATHAN GPUBASE Fabric contributors
# SPDX-License-Identifier: MPL-2.0
#
# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""collect: 틱 격자, 묶음 주기와 skip, 창 열, 실행 폴더(점유·끝내는 순서), 실패한 묶음. 가짜 시계·호스트."""
import csv
import json
import os
import time

import pytest

from observability.clock import Clock
from observability.collect import Collector, RunFolderError
from observability.hostenv import HostEnv, Result

from fakehost import FakePerf, dev_node
from test_channel_pause import MLX5

WALL0 = 1_800_000_000.0


class FakeTime:
    """sleep 하면 단조 시계가 가고, 그때마다 on_sleep 으로 카운터를 바꾼다."""

    def __init__(self):
        self.mono = 1000.0
        self.on_sleep = None

    def monotonic(self):
        return self.mono

    def time(self):
        return WALL0 + (self.mono - 1000.0)

    def sleep(self, d):
        self.mono += d
        if self.on_sleep:
            self.on_sleep(self.mono)


@pytest.fixture
def host(tmp_path):
    h = dev_node(tmp_path / "host")
    h.block_stat("nvme0n1")
    for n in ("ens9f0np0", "ens9f1np1"):
        h.netdev_stats(n)
    h.ib_counters("mlx5_0", counters={"port_rcv_data": 0, "port_xmit_data": 0}, hw={"np_cnp_sent": 0})
    for res in ("cpu", "memory", "io"):
        h.psi(res, 0, 0)
    h.vmstat(numa_hit=0, numa_miss=0)
    h.irqs("0000:17:00.0", {200: "3"})
    h.irq_counts(200, [0] * 128)
    stats = {"ens9f0np0": dict(MLX5), "ens9f1np1": dict(MLX5)}
    env = HostEnv(root=h.root, ethtool=lambda i: ("ok", dict(stats[i])) if i in stats else ("missing", {}),
                  runner=lambda cmd, timeout: Result("missing", None, "", ""),       # dcgmi 가 없는 노드
                  perf=FakePerf())
    return h, env, stats


def run(env, out, ft, **kw):
    c = Collector(env, str(out), clock=Clock(ft.monotonic, ft.time), sleep=ft.sleep, tools=False, node="n1", **kw)
    return c, c.run()


def rows(out):
    with open(out / "series.csv", newline="") as f:
        return list(csv.DictReader(f))


def test_always_mode_writes_a_run_folder(host, tmp_path):
    h, env, stats = host
    ft = FakeTime()
    sectors = [0]

    def traffic(mono):                    # 초당 NVMe 2,000,000 섹터(1.024 GB) 읽기
        sectors[0] = int((mono - 1000.0) * 2_000_000)
        h.block_stat("nvme0n1", read_sectors=sectors[0])
    ft.on_sleep = traffic
    out = tmp_path / "run1"
    c, status = run(env, out, ft, duration_s=10)
    assert status == "finished"
    assert sorted(os.listdir(out)) == ["events.jsonl", "marks.csv", "run.json", "series.csv",      # .lock 은 지웠다
                                       "topology.json"]
    r = rows(out)
    assert len(r) == 10
    assert [int(x["tick_ms"]) for x in r] == [1_800_000_002_000 + 1000 * i for i in range(10)]
    nv = [float(x["link__0000_98_00_0__read_GBps"]) for x in r]
    assert nv == pytest.approx([1.024] * 10, rel=1e-3)
    first = r[0]
    assert int(first["win.link.end_ms"]) - int(first["win.link.start_ms"]) == 1000
    # 상시 모드: pause(ethtool)는 매초, irq·pcie_health 는 30초마다. 읽지 않은 줄은 skip 이고 창과 값이 비어 있다
    assert [x["status.ethtool"] for x in r].count("ok") == 10
    assert {x["status.irq"] for x in r} == {"skip"}
    irq = [k for k in r[0] if k.startswith("irq__") or k.startswith("kernel__") and "irq" in k]
    assert r[0]["win.irq.start_ms"] == "" and irq and all(r[0][k] == "" for k in irq)
    doc = json.loads((out / "run.json").read_text())
    assert (doc["schema"], doc["status"], doc["rows"], doc["node"], doc["interval_ms"]) == \
        ("gpubase-fabric.observation-run/v1alpha1", "finished", 10, "n1", 1000)
    assert [c["col"] for c in doc["columns"]] == list(r[0].keys())
    assert {g: doc["groups"][g]["period_ms"] for g in ("ethtool", "irq", "link")} == \
        {"ethtool": 1000, "irq": 30000, "link": 1000}
    assert json.loads((out / "topology.json").read_text())["schema"] == "gpubase-fabric.topology/v1alpha1"


def test_profile_mode_reads_nic_stats_every_second(host, tmp_path):
    """mlx5 드라이버 통계는 한 번에 약 11 ms 라(시험 노드 실측) 프로파일에서도 1초마다 읽는다."""
    h, env, stats = host
    ft = FakeTime()
    c, _ = run(env, tmp_path / "p", ft, mode="profile", duration_s=2)
    r = rows(tmp_path / "p")
    assert len(r) == 20 and int(r[1]["tick_ms"]) - int(r[0]["tick_ms"]) == 100
    assert [x["status.ethtool"] for x in r].count("ok") == 2 and {x["status.link"] for x in r} == {"ok"}
    assert "link__netdev_ens9f0np0__rx_phy_GBps" in r[0]          # 물리 포트 바이트(상시에도 있다)


def test_a_failing_group_is_marked_and_others_continue(host, tmp_path, monkeypatch):
    from observability.channels.rnic import RnicChannel
    h, env, stats = host
    orig, calls = RnicChannel.read, [0]

    def read(self, env, group, clock):
        calls[0] += 1
        if calls[0] > 2:                       # 기준과 첫 줄 뒤로는 펌웨어가 응답하지 않는다
            raise OSError("firmware busy")
        return orig(self, env, group, clock)
    monkeypatch.setattr(RnicChannel, "read", read)
    c, status = run(env, tmp_path / "f", FakeTime(), duration_s=3)
    assert status == "finished"
    r = rows(tmp_path / "f")
    assert r[0]["status.rnic"] == "ok" and {x["status.rnic"] for x in r[1:]} == {"error"}
    assert {x["status.link"] for x in r} == {"ok"}
    assert r[1]["win.rnic.start_ms"] == "" and r[1]["rnic__rdma_mlx5_0_1__rx_GBps"] == ""
    events = [json.loads(l) for l in (tmp_path / "f" / "events.jsonl").read_text().splitlines()]
    assert any(e["kind"] == "read_error" and e["group"] == "rnic" for e in events)


def test_late_pass_skips_ticks_and_the_next_window_is_longer(host, tmp_path):
    h, env, stats = host
    ft = FakeTime()
    c = Collector(env, str(tmp_path / "l"), clock=Clock(ft.monotonic, ft.time), sleep=ft.sleep, tools=False,
                  duration_s=6, channels=["link"])
    orig_tick = c.tick
    n = [0]

    def slow_tick(tick_ms, skipped, prev):
        n[0] += 1
        row = orig_tick(tick_ms, skipped, prev)
        if n[0] == 3:
            ft.mono += 2.5            # 이 패스가 2.5초 걸렸다
        return row
    c.tick = slow_tick
    c.run()
    r = rows(tmp_path / "l")
    ticks = [int(x["tick_ms"]) for x in r]
    i = next(k for k in range(1, len(ticks)) if ticks[k] - ticks[k - 1] > 1000)
    assert int(r[i]["skipped_ticks"]) == 2
    assert int(r[i]["win.link.end_ms"]) - int(r[i]["win.link.start_ms"]) == 3000


def test_folder_must_be_empty_and_a_lock_is_respected(host, tmp_path):
    h, env, stats = host
    used = tmp_path / "used"
    used.mkdir()
    (used / "series.csv").write_text("old\n")
    with pytest.raises(RunFolderError, match="비어 있지 않다"):
        run(env, used, FakeTime(), duration_s=1)
    busy = tmp_path / "busy"
    busy.mkdir()
    (busy / ".lock").write_text("123\n")
    with pytest.raises(RunFolderError, match="다른 수집"):
        run(env, busy, FakeTime(), duration_s=1)
    assert (busy / ".lock").read_text() == "123\n"            # 남의 잠금은 지우지 않는다


def test_cli_collect_returns_2_for_a_busy_folder(host, tmp_path, capsys):
    from observability import __main__ as cli
    h, env, stats = host
    busy = tmp_path / "busy2"
    busy.mkdir()
    (busy / ".lock").write_text("1\n")
    assert cli.main(["collect", "--out", str(busy), "--duration", "1"], env=env) == 2
    assert "다른 수집" in capsys.readouterr().err


@pytest.mark.parametrize("argv,msg", [(["-i", "0.005"], "0.01초 이상"), (["--channels", "link,gpu9"], "알 수 없는 채널")])
def test_cli_rejects_bad_arguments_before_claiming_the_folder(host, tmp_path, capsys, argv, msg):
    from observability import __main__ as cli
    h, env, stats = host
    out = tmp_path / "never"
    assert cli.main(["collect", "--out", str(out), "--duration", "1"] + argv, env=env) == 2
    assert msg in capsys.readouterr().err and not out.exists()


def test_gpu_columns_come_from_the_dcgm_stream(host, tmp_path):
    from test_channel_gpu import DISCOVERY, DMON2, FakeProc
    h, _, stats = host
    procs = []

    def popen(cmd):
        procs.append(FakeProc())
        procs[-1].feed("#Entity PCITX PCIRX", "GPU 0 9 9", "GPU 1 9 9")          # 첫 샘플은 버린다
        return procs[-1]

    def run_cmd(cmd, timeout):
        if cmd[:2] == ["dcgmi", "discovery"]:
            return Result("ok", 0, DISCOVERY, "")
        if cmd[:2] == ["dcgmi", "dmon"]:
            return Result("ok", 0, DMON2, "")
        return Result("missing", None, "", "")
    env = HostEnv(root=h.root, runner=run_cmd, popen=popen,
                  ethtool=lambda i: ("ok", dict(stats[i])) if i in stats else ("missing", {}))
    ft = FakeTime()

    def feed(mono):                     # 틱마다 한 줄씩. 읽기 스레드가 처리할 때까지 기다린다
        if procs:
            procs[-1].feed("GPU 0 26300000000 400000000", "GPU 1 3000000000 2900000000")
            for _ in range(200):
                if procs[-1].q.empty():
                    break
                time.sleep(0.002)
            time.sleep(0.01)
    ft.on_sleep = feed
    out = tmp_path / "g"
    c, status = run(env, out, ft, duration_s=3, channels=["gpu"])
    r = rows(out)
    assert len(r) == 3 and {x["status.gpu"] for x in r} == {"ok"}
    assert [float(x["gpu__0000_31_00_0__pcie_to_host_GBps"]) for x in r] == pytest.approx([26.3] * 3)
    assert {x["gpu__0000_4b_00_0__pcie_to_host_n_count"] for x in r} == {"1"}
    doc = json.loads((out / "run.json").read_text())
    q = next(c for c in doc["columns"] if c["col"] == "gpu__0000_31_00_0__pcie_to_host_n_count")
    assert (q["role"], q["quality_of"]) == ("quality", "gpu__0000_31_00_0__pcie_to_host_GBps")
    assert procs[0].poll() is not None                   # 끝낼 때 스트림을 정리했다
