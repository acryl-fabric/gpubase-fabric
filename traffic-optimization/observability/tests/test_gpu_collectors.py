# Copyright 2026 ACRYL Inc. and the JONATHAN GPUBASE Fabric contributors
# SPDX-License-Identifier: MPL-2.0
#
# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""GPU PCIe 수집기의 nvidia-smi·dcgmi 출력 파서."""
import pytest

from observability import nvidia

DCGM = """\
#Entity   PCITX                       PCIRX
ID
GPU 0     123456789012                1000000
GPU 1     N/A                         N/A
GPU 0     28700000000                 1500000000
GPU 1     N/A                         N/A
GPU 0     2000000                     3000000
"""


def test_bus_map_from_nvidia_smi_query():
    text = "0, 00000000:31:00.0\n1, 00000000:CA:00.0\nbroken line\n"
    assert nvidia.parse_bus_map(text) == {"0": "00000000:31:00.0", "1": "00000000:CA:00.0"}


def test_dcgm_values_are_rates_and_first_sample_is_skipped():
    """PROF_PCIE_*_BYTES 는 bytes/초라 1e6 으로만 나눈다(-d 간격과 무관).
    GPU 별 첫 샘플은 누적값이라 버리고, 지원하지 않는 GPU 의 N/A 는 건너뛴다."""
    rows = list(nvidia.dcgm_rates(DCGM.splitlines(True)))
    assert rows == [("0", pytest.approx(1500.0), pytest.approx(28700.0)),
                    ("0", pytest.approx(3.0), pytest.approx(2.0))]


def test_dcgm_first_sample_kept_when_not_skipping():
    rows = list(nvidia.dcgm_rates(DCGM.splitlines(True), skip_first=0))
    assert rows[0] == ("0", pytest.approx(1.0), pytest.approx(123456.789012))


@pytest.mark.parametrize("line, expected", [
    ("# gpu   rxpci   txpci\n", None),
    ("# Idx    MB/s    MB/s\n", None),
    ("    0   32000    1200\n", ("0", 32000.0, 1200.0)),
    ("    1       -       -\n", None),
    ("\n", None),
])
def test_nvidia_smi_dmon_lines(line, expected):
    assert nvidia.parse_dmon_line(line) == expected
