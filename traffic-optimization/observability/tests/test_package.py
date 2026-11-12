# Copyright 2026 ACRYL Inc. and the JONATHAN GPUBASE Fabric contributors
# SPDX-License-Identifier: MPL-2.0
#
# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

import importlib

import pytest

import observability


def test_package_identity():
    assert observability.COMPONENT == "observability"
    assert observability.VERSION


@pytest.mark.parametrize("module", ["pcie_pathmon", "lib_spine", "gpu_pcie", "gpu_pcie_dcgm",
                                    "merge_timeseries", "mon_watch"])
def test_help_shows_how_the_tool_is_run(module, monkeypatch, capsys):
    """도구는 python -m observability.<모듈> 로 실행한다. --help 의 usage 도 그렇게 보여야 한다."""
    monkeypatch.setattr("sys.argv", [f"{module}.py", "--help"])
    with pytest.raises(SystemExit) as e:
        importlib.import_module(f"observability.{module}").main()
    assert e.value.code == 0
    assert capsys.readouterr().out.startswith(f"usage: python -m observability.{module} ")
