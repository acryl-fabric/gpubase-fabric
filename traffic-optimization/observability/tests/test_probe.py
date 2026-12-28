# Copyright 2026 ACRYL Inc. and the JONATHAN GPUBASE Fabric contributors
# SPDX-License-Identifier: MPL-2.0
#
# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""probe 명령: collect 처럼 채널을 점검해 쓸 수 있는 것과 이유를 보인다(파일을 만들지 않는다)."""
import json
import os

from observability.__main__ import main
from observability.probe import run_probe

from test_collect import host        # noqa: F401  (fixture)


def test_probe_reports_each_channel_with_periods_and_reasons(host, tmp_path, capsys):
    h, env, stats = host
    before = set(os.listdir(tmp_path))
    rep = run_probe(env, "always", tools=False, node="n1")
    ch = {c["channel"]: c for c in rep["channels"]}
    assert rep["node"] == "n1" and "task" not in ch and "link" in rep["usable"]
    assert ch["link"]["groups"]["link"]["period_ms"] == 1000 and ch["link"]["fields"] > 0
    assert all({"target", "status"} <= set(t) for c in ch.values() for t in c["targets"])
    prof = {c["channel"]: c for c in run_probe(env, "profile", ["link"], tools=False)["channels"]}
    assert list(prof) == ["link"] and prof["link"]["groups"]["link"]["period_ms"] == 100
    assert main(["probe", "--no-tools", "--json", "--channels", "link,pause"], env=env) == 0
    doc = json.loads(capsys.readouterr().out)
    assert [c["channel"] for c in doc["channels"]] == ["link", "pause"]
    assert main(["probe", "--no-tools"], env=env) == 0
    out = capsys.readouterr().out
    assert "link    ok" in out and "perf_event_paranoid" in out
    assert set(os.listdir(tmp_path)) == before                       # 파일을 만들지 않는다
    assert main(["probe", "--channels", "task"], env=env) == 2       # task 는 collect -- 명령에서만
    assert main(["probe", "--channels", "nope"], env=env) == 2
