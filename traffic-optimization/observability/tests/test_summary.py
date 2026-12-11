# Copyright 2026 ACRYL Inc. and the JONATHAN GPUBASE Fabric contributors
# SPDX-License-Identifier: MPL-2.0
#
# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""summarize: 열의 실제 창으로 구간과 겹침을 계산한 통계, 사용률, 작업 파생값, 명령."""
import json

import pytest

from observability import summary as sm
from observability.__main__ import main

from test_collect import host        # noqa: F401  (fixture)


def col(name, kind="rate", group="g", channel="x", target="t", metric="m", unit="GBps"):
    return {"col": name, "role": "value", "kind": kind, "group": group, "channel": channel, "target": target,
            "metric": metric, "unit": unit, "direction": None}


def row(tick, s, e, v, status="ok", ok="1", group="g", c="v"):
    return {"tick_ms": str(tick), "window_ok": ok, f"status.{group}": status,
            f"win.{group}.start_ms": "" if s is None else str(s), f"win.{group}.end_ms": "" if e is None else str(e),
            c: "" if v is None else str(v)}


def test_rates_are_weighted_by_the_overlap_of_their_own_windows():
    rows = [row(1000, 0, 1000, 10), row(2000, 1000, 2000, 20), row(3000, 2000, 3000, 40)]
    st = sm.column_stats(rows, col("v"), 500, 2500)          # 0.5 s × 10 + 1 s × 20 + 0.5 s × 40
    assert st["mean"] == pytest.approx((5 + 20 + 20) / 2) and st["max"] == 40
    assert st["partial_windows"] == 2 and st["n"] == 3 and st["observed_fraction"] == 1.0
    assert st["p50"] == 20 and st["p95"] == 20                # 완전히 들어간 창만
    assert sm.quantile([1, 2, 3, 4], 0.5) == 2.5 and sm.quantile([1, 2, 3, 4], 0.95) == pytest.approx(3.85)


def test_skip_rows_are_not_missing_but_empty_values_are():
    rows = [row(1000, 0, 1000, 10), row(2000, None, None, None, status="skip"), row(3000, None, None, None, status="error"),
            row(4000, 1000, 4000, None, status="partial"), row(5000, 4000, 5000, 30, ok="0")]
    st = sm.column_stats(rows, col("v"), 0, 5000)
    assert st["missing"] == 2 and st["n"] == 2 and st["degraded_windows"] == 1
    assert st["observed_fraction"] == pytest.approx(0.4) and st["mean"] == 20


def test_increments_count_only_whole_windows_and_states_count_changes():
    rows = [row(1000, 0, 1000, 5), row(2000, 1000, 2000, 7), row(3000, 2000, 3000, 9)]
    st = sm.column_stats(rows, col("v", kind="increment"), 500, 3000)
    assert st["sum"] == 16 and st["per_s"] == 8 and st["partial_windows"] == 1
    states = [row(1000, 0, 1000, 8), row(2000, 1000, 2000, 8), row(3000, 2000, 3000, 4)]
    st = sm.column_stats(states, col("v", kind="state"), 0, 3500)
    assert (st["first"], st["last"], st["changes"]) == (8, 4, 1)
    assert sm.column_stats([], col("v"), 0, 1000)["mean"] is None


def test_utilization_names_its_numerator_and_link_and_refuses_shared_links():
    topo = {"links": [{"id": "link:a", "cap_GBps": 31.5}, {"id": "link:b", "cap_GBps": 3.9}, {"id": "link:c", "cap_GBps": 31.5}],
            "devices": [{"id": "0000:ca:00.0", "kind": "gpu", "link": "link:a"},
                        {"id": "0000:98:00.0", "kind": "nvme", "link": "link:b"},
                        {"id": "0000:17:00.0", "kind": "nic", "link": "link:c", "netdevs": ["netdev:e0"]},
                        {"id": "0000:17:00.1", "kind": "nic", "link": "link:c", "netdevs": ["netdev:e1"]}]}
    cols = [dict(col("g", channel="gpu", target="0000:ca:00.0", metric="pcie_to_host"), direction="to_host"),
            col("n", channel="link", target="0000:98:00.0", metric="read"),
            col("e", channel="link", target="netdev:e0", metric="rx")]
    stats = {"g": {"mean": 15.75, "p95": 31.5, "max": 31.5}, "n": {"mean": 3.12, "p95": 3.9, "max": 3.9},
             "e": {"mean": 1.0, "p95": 1.0, "max": 1.0}}
    u = {x["column"]: x for x in sm.utilization(topo, cols, stats)}
    assert u["g"]["kind"] == "gpu_pcie_share" and u["g"]["mean_pct"] == 50 and u["g"]["link"] == "link:a"
    assert u["n"]["kind"] == "util_est" and u["n"]["mean_pct"] == 80 and u["n"]["direction"] == "read"
    assert u["e"]["mean_pct"] is None and "나눠 쓴다" in u["e"]["reason"]


def test_nic_bytes_use_the_ethernet_line_when_it_is_the_smaller_cap():
    topo = {"links": [{"id": "link:c", "cap_GBps": 31.5}, {"id": "link:d", "cap_GBps": 3.9}],
            "devices": [{"id": "0000:17:00.0", "kind": "nic", "link": "link:c", "netdevs": ["netdev:e0"],
                         "rdma_ports": ["rdma:m0/1"]},
                        {"id": "0000:17:00.1", "kind": "nic", "link": "link:c", "netdevs": ["netdev:e1"]},
                        {"id": "0000:05:00.0", "kind": "nic", "link": "link:d", "netdevs": ["netdev:x0"]}],
            "netdevs": [{"id": "netdev:e0", "function": "0000:17:00.0", "line_GBps": 25.0},
                        {"id": "netdev:e1", "function": "0000:17:00.1", "line_GBps": 25.0},
                        {"id": "netdev:x0", "function": "0000:05:00.0", "line_GBps": 12.5}],
            "rdma_ports": [{"id": "rdma:m0/1", "function": "0000:17:00.0"}]}
    cols = [col("p", channel="link", target="netdev:e0", metric="tx_phy"),
            col("r", channel="rnic", target="rdma:m0/1", metric="tx"),
            col("x", channel="link", target="netdev:x0", metric="rx")]
    stats = {k: {"mean": 12.5, "p95": 25.0, "max": 25.0} for k in ("p", "r")}
    stats["x"] = {"mean": 1.95, "p95": 3.9, "max": 3.9}
    u = {x["column"]: x for x in sm.utilization(topo, cols, stats)}
    # 두 포트가 PCIe 링크를 나눠 써도 회선은 포트 몫이라 회선 기준으로 낸다(예전에는 거부)
    assert (u["p"]["basis"], u["p"]["cap_GBps"], u["p"]["mean_pct"], u["p"]["p95_pct"]) == ("ethernet", 25.0, 50, 100)
    assert u["r"]["basis"] == "ethernet" and u["r"]["line_GBps"] == 25.0 and u["r"]["mean_pct"] == 50
    # PCIe(Gen3 x4 3.9 GB/s)가 회선(100G)보다 좁으면 PCIe 가 분모
    assert (u["x"]["basis"], u["x"]["cap_GBps"], u["x"]["mean_pct"]) == ("pcie", 3.9, 50)


def test_rdma_port_line_follows_the_port_netdev_not_the_first_on_the_function():
    nets = [{"id": "netdev:rep0", "function": "0000:17:00.0", "line_GBps": 1.25},
            {"id": "netdev:e0", "function": "0000:17:00.0", "line_GBps": 25.0}]
    topo = {"netdevs": nets, "rdma_ports": [{"id": "rdma:m0/1", "function": "0000:17:00.0", "netdev": "netdev:e0"},
                                            {"id": "rdma:m1/1", "function": "0000:17:00.0", "netdev": None},
                                            {"id": "rdma:old/1", "function": "0000:17:00.0"}]}
    assert sm.line_GBps(topo, "rdma:m0/1") == 25.0
    assert sm.line_GBps(topo, "rdma:m1/1") is None          # 토폴로지가 모른다고 적음
    assert sm.line_GBps(topo, "rdma:old/1") is None         # 옛 토폴로지: 기능에 netdev 가 둘이면 모름


def test_task_values_give_ipc_cpu_seconds_and_memory_requests():
    stats = {"task__task__cpu_cores_cores": {"mean": 4.0, "observed_fraction": 1.0},
             "task__task__instructions_G_per_s": {"mean": 6.0}, "task__task__cycles_G_per_s": {"mean": 12.0},
             "task__task__llc_miss_mem_GBps": {"mean": 2.0}}
    d = sm.task_derived(stats, 10.0)
    assert d["cpu_seconds"] == 40 and d["ipc"] == 0.5 and d["llc_miss_mem_GB"] == 20


def test_nvme_latency_is_the_request_weighted_mean():
    cols = [col(m, channel="link", target="0000:98:00.0", metric=m, unit=u) for m, u in
            (("read_iops", "per_s"), ("read_qdepth", "reqs"), ("write_iops", "per_s"), ("write_qdepth", "reqs"))]
    # 1초 창 둘: 요청 1000개·0.5 ms, 요청 9000개·1.5 ms → Σ처리 시간 / Σ요청 = (500 + 13500) / 10000 = 1.4 ms
    rows = [{**row(1000, 0, 1000, 1000, c="read_iops"), "read_qdepth": "0.5", "write_iops": "0", "write_qdepth": "0"},
            {**row(2000, 1000, 2000, 9000, c="read_iops"), "read_qdepth": "13.5", "write_iops": "0", "write_qdepth": "0"}]
    stats = {c["col"]: sm.column_stats(rows, c, 0, 2000) for c in cols}
    d = sm.nvme_derived(cols, stats)["0000:98:00.0"]
    assert d["read_await_ms"] == pytest.approx(1.4) and d["write_await_ms"] is None


def test_parse_time_accepts_ms_and_iso_with_a_zone():
    assert sm.parse_time("1796220084381") == 1796220084381
    assert sm.parse_time("2026-12-02T10:00:00Z") == sm.parse_time("2026-12-02T19:00:00+09:00")
    with pytest.raises(ValueError):
        sm.parse_time("2026-12-02T10:00:00")


def test_a_wrapped_run_writes_summary_json_with_run_and_task_intervals(host, tmp_path, capsys):
    h, env, stats = host
    out = tmp_path / "r"
    assert main(["collect", "--out", str(out), "-i", "0.05", "--channels", "link", "--no-tools", "--pre", "0.1",
                 "--post", "0.1", "--", "sh", "-c", "sleep 0.3"], env=env) == 0
    s = json.load(open(out / "summary.json"))
    assert s["schema"] == sm.SCHEMA and [i["name"] for i in s["intervals"]] == ["run", "task"]
    task = s["intervals"][1]
    assert task["from_ms"] == s["task"]["start_ms"] and "task__task__cpu_cores_cores" in task["columns"]
    assert "ipc" in task["task"] and s["link_util_pct"] is None
    # 다시 요약하기: marks 와 --from/--to, 표준 출력
    marks = tmp_path / "m.csv"
    marks.write_text(f"name,start,end\nfirst,{task['from_ms']},{task['from_ms'] + 100}\n")
    assert main(["summarize", str(out), "--marks", str(marks), "--from", str(task["from_ms"]),
                 "--to", str(task["to_ms"]), "--out", str(tmp_path / "s2.json")]) == 0
    names = [i["name"] for i in json.load(open(tmp_path / "s2.json"))["intervals"]]
    assert names == ["run", "task", "first", "range"] and "[task]" in capsys.readouterr().out


def test_summarize_refuses_what_it_cannot_read(host, tmp_path):
    h, env, stats = host
    assert main(["summarize", str(tmp_path / "nope")]) == 2
    out = tmp_path / "r"
    assert main(["collect", "--out", str(out), "--duration", "2", "--channels", "link", "--no-tools"], env=env) == 0
    assert not (out / "summary.json").exists()                       # 상시 모드는 자동으로 쓰지 않는다
    (out / ".lock").write_text("1\n")                                 # 수집 중인 폴더처럼
    assert main(["summarize", str(out)]) == 2
    assert main(["summarize", str(out), "--out", "-"]) == 0
    assert main(["summarize", str(out), "--from", "2000", "--to", "1000", "--out", "-"]) == 2


def test_the_report_page_of_a_wrapped_run_marks_the_job_and_shows_the_summary(host, tmp_path):
    h, env, stats = host
    out = tmp_path / "r"
    assert main(["collect", "--out", str(out), "-i", "0.05", "--channels", "link", "--no-tools", "--pre", "0.1",
                 "--post", "0.1", "--html", str(tmp_path / "p.html"), "--", "sh", "-c", "sleep 0.3"], env=env) == 0
    text = (tmp_path / "p.html").read_text()
    assert "작업 프로파일 — n1" in text or "작업 프로파일 —" in text
    assert text.count("class='mark'") == 2 and "작업 시작" in text and "작업 끝" in text
    assert "요약 — 작업 구간" in text and "<code>sh -c sleep 0.3</code>" in text and "CPU 사용" in text
    assert main(["page", str(out), "--html", str(tmp_path / "again.html")]) == 0      # 다시 그려도 같다
    assert "요약 — 작업 구간" in (tmp_path / "again.html").read_text()


def test_brief_and_tables_name_devices_and_keep_bus_ids_in_keys():
    """사람이 읽는 줄은 GPU0·nvme0, 열 이름과 요약 키는 BDF 그대로."""
    from observability import page
    topo = {"devices": [{"id": "0000:31:00.0", "kind": "gpu"}, {"id": "0000:98:00.0", "kind": "nvme",
                                                                "nvme_controllers": ["nvme0"]}]}
    iv = {"name": "task", "duration_s": 10, "columns": {
        "gpu__0000_31_00_0__pcie_to_host_GBps": {"mean": 1.5, "p95": 2.0, "max": 2.5},
        "link__0000_98_00_0__read_GBps": {"mean": 0.5, "p95": 0.6, "max": 0.7}},
        "utilization": [{"kind": "gpu_pcie_share", "column": "gpu__0000_31_00_0__pcie_to_host_GBps",
                         "device": "0000:31:00.0", "direction": "out", "mean_pct": 6.0, "p95_pct": 8.0}],
        "nvme": {"0000:98:00.0": {"read_await_ms": 0.2}}}
    text = sm.brief({"intervals": [iv]}, topo)
    assert "gpu GPU0 pcie_to_host_GBps: 평균 1.5" in text and "link nvme0 read_GBps: 평균 0.5" in text
    assert "사용률 gpu_pcie_share GPU0 out" in text
    run = {"columns": [{"col": "gpu__0000_31_00_0__pcie_to_host_GBps", "channel": "gpu", "metric": "pcie_to_host",
                        "target": "0000:31:00.0", "unit": "GBps"},
                       {"col": "link__0000_98_00_0__read_GBps", "channel": "link", "metric": "read",
                        "target": "0000:98:00.0", "unit": "GBps"}]}
    table = page.interval_table(iv, run, sm.device_names(topo))
    assert "<td>GPU0 31:00.0</td>" in table and "<td>nvme0 98:00.0</td>" in table
    assert "0000:31:00.0" not in table
