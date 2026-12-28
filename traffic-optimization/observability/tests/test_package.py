# Copyright 2026 ACRYL Inc. and the JONATHAN GPUBASE Fabric contributors
# SPDX-License-Identifier: MPL-2.0
#
# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

import importlib
import re

import pytest

import observability


def test_package_identity():
    assert observability.COMPONENT == "observability"
    assert observability.VERSION


def test_one_command_runs_every_tool(capsys):
    """도구는 python -m observability <명령> 하나로 실행한다(옛 모듈별 명령은 없다)."""
    from observability.__main__ import main
    with pytest.raises(SystemExit) as e:
        main(["--help"])
    out = capsys.readouterr().out
    assert e.value.code == 0 and out.startswith("usage: python -m observability ")
    for cmd in ("topo", "probe", "collect", "watch", "page", "summarize", "merge", "mark"):
        assert re.search(rf"^ +{cmd}( |$)", out, re.M)          # 긴 이름은 3.12 전 argparse 가 줄을 바꾼다
    for old in ("pcie_pathmon", "lib_spine", "gpu_pcie", "mon_watch", "merge_timeseries"):
        with pytest.raises(ImportError):
            importlib.import_module(f"observability.{old}")
