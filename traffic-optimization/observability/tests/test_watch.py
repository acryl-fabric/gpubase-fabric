# Copyright 2026 ACRYL Inc. and the JONATHAN GPUBASE Fabric contributors
# SPDX-License-Identifier: MPL-2.0
#
# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""watch: 파일 없이 같은 수집 루프, 장치별 최근 값, 셸 호출 없는 화면 지우기."""
from observability import watch
from observability.clock import Clock
from observability.collect import Collector

from test_collect import FakeTime, host      # noqa: F401  (host 는 fixture)


def test_render_shows_devices_with_rates_and_no_files(host, tmp_path, monkeypatch):
    h, env, stats = host
    monkeypatch.chdir(tmp_path)
    ft = FakeTime()
    ft.on_sleep = lambda mono: h.block_stat("nvme0n1", read_sectors=int((mono - 1000) * 2_000_000))
    shown = []
    holder = {}
    c = Collector(env, None, clock=Clock(ft.monotonic, ft.time), sleep=ft.sleep, tools=False, node="n1",
                  on_row=lambda row: shown.append(watch.render(holder["c"], row)), max_rows=2)
    holder["c"] = c
    c.run()
    assert len(shown) == 2 and [p.name for p in tmp_path.iterdir()] == ["host"]     # 가짜 호스트 말고는 파일이 없다
    text = shown[-1]
    assert text.startswith("n1  ") and "모드 always" in text
    nvme = next(l for l in text.splitlines() if l.startswith("nvme0 98:00.0"))
    assert "읽기   1.02" in nvme and "( 26%)" in nvme               # 1.024 GB/s / 3.94 GB/s
    assert any(l.startswith("노드 압박 (PSI)") for l in text.splitlines())


def test_cli_watch_once_and_bad_channel(host, capsys):
    from observability import __main__ as cli
    h, env, stats = host
    assert cli.main(["watch", "--channels", "nope"], env=env) == 2
    assert "알 수 없는 채널" in capsys.readouterr().err
    assert watch.CLEAR == "\033[H\033[2J"
