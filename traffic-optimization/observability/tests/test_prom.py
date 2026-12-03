# Copyright 2026 ACRYL Inc. and the JONATHAN GPUBASE Fabric contributors
# SPDX-License-Identifier: MPL-2.0
#
# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""collect --prometheus: 게이지 이름·라벨, 누락 → 계열 제거, skip → 유지, 복구, 마지막 관측 시각, 충돌 거부, HTTP."""
import socket
import urllib.request

import pytest

from observability import prom
from observability.__main__ import main

from test_collect import FakeTime, host, run        # noqa: F401  (fixture)


def col(c, channel, metric, target, unit="GBps", group="g", dims=None):
    return {"col": c, "role": "value", "channel": channel, "metric": metric, "target": target, "unit": unit,
            "group": group, "dims": dims or {}, "source": f"{metric} 원천"}


COLS = [{"col": "tick_ms", "role": "time"},
        col("a", "link", "read", "nvme0"),
        col("b", "pause", "rx_pause", "netdev:e0", "count", "eth", {"priority": "3", "meaning": "설명"}),
        col("c", "pause", "rx_pause", "netdev:e0", "count", "eth", {"priority": "global"}),
        col("d", "link", "read", "nvme1")]


def test_values_missing_values_skips_and_recovery():
    e = prom.Exporter(COLS)
    e.update({"a": 1.5, "b": 3.0, "c": 7.0, "d": 2.0, "status.g": "ok", "status.eth": "ok",
              "win.g.end_ms": 1000, "win.eth.end_ms": 1000})
    text = e.render()
    assert 'gpubase_fabric_link_read_GBps{target="nvme0"} 1.5' in text
    assert 'gpubase_fabric_pause_rx_pause_count{target="netdev:e0",priority="3"} 3.0' in text     # meaning 은 라벨 아님
    assert "# TYPE gpubase_fabric_link_read_GBps gauge" in text and "# HELP gpubase_fabric_link_read_GBps read 원천" in text
    # nvme0 읽기 실패(값 없음, skip 아님) → 그 계열만 지움, 마지막 관측 시각은 남음. eth 묶음은 skip → 유지
    e.update({"a": None, "d": 2.5, "status.g": "partial", "status.eth": "skip", "win.g.end_ms": 2000})
    text = e.render()
    assert 'target="nvme0"} ' not in text.split(prom.LAST)[0] and 'gpubase_fabric_link_read_GBps{target="nvme1"} 2.5' in text
    assert 'priority="3"} 3.0' in text
    assert f'{prom.LAST}{{channel="link",metric="read",target="nvme0",dims=""}} 1.0' in text
    assert f'{prom.LAST}{{channel="link",metric="read",target="nvme1",dims=""}} 2.0' in text
    e.update({"a": 4.0, "status.g": "ok", "win.g.end_ms": 3000})                   # 복구
    assert 'gpubase_fabric_link_read_GBps{target="nvme0"} 4.0' in e.render()


def test_series_that_would_collide_are_refused_at_start():
    with pytest.raises(prom.PromError):
        prom.Exporter(COLS + [col("x", "link", "read", "nvme0", dims={"meaning": "다른 설명"})])


def test_metrics_are_served_over_http_and_collect_uses_them(host, tmp_path):
    h, env, stats = host
    e = prom.Exporter()
    srv = prom.serve(e, 0)
    try:
        c, status = run(env, tmp_path / "r", FakeTime(), duration_s=3, prom=e)
        port = srv.server_address[1]
        body = urllib.request.urlopen(f"http://127.0.0.1:{port}/metrics", timeout=5).read().decode()
        assert status == "finished" and "gpubase_fabric_link_read_GBps{" in body and prom.LAST in body
    finally:
        srv.shutdown()
        srv.server_close()
    busy = socket.socket()
    busy.bind(("127.0.0.1", 0))
    busy.listen(1)
    try:                                              # 포트를 못 열면 수집을 시작하지 않는다
        assert main(["collect", "--out", str(tmp_path / "p"), "--duration", "1", "--channels", "link", "--no-tools",
                     "--prometheus", str(busy.getsockname()[1])], env=env) == 2
        assert not (tmp_path / "p").exists()
    finally:
        busy.close()
