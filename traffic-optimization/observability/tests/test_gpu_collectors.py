# Copyright 2026 ACRYL Inc. and the JONATHAN GPUBASE Fabric contributors
# SPDX-License-Identifier: MPL-2.0
#
# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""GPU PCIe 수집기의 nvidia-smi·dcgmi 출력 파서."""
import pytest

from observability import gpu_pcie_dcgm as gd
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


# DCGM 4.2.2 의 dcgmi dmon 이 호스트 엔진에 연결하지 못할 때 표준출력에 쓰는 내용(종료 코드 235).
# 호스트 엔진이 없는 포트를 가리켜 받은 실제 출력이다.
UNREACHABLE = """\
Error: unable to establish a connection to the specified host: 127.0.0.1:1
Error: Unable to connect to host engine. Host engine connection invalid/disconnected.
"""


class FakeDcgmi:
    def __init__(self, text):
        self.stdout = iter(text.splitlines(True))

    def terminate(self):
        pass


def _run_collector(monkeypatch, popen, argv):
    monkeypatch.setattr(gd, "gpu_bus_map", lambda: {"0": "00000000:31:00.0"})
    monkeypatch.setattr(gd.subprocess, "Popen", popen)
    monkeypatch.setattr("sys.argv", ["gpu_pcie_dcgm"] + argv)
    gd.main()


def test_dcgm_collector_fails_with_guidance_when_host_engine_is_unreachable(
        monkeypatch, tmp_path, capsys):
    """헤더만 쓴 CSV 를 남기고 정상 종료하면 수집 실패를 알 수 없다."""
    out = tmp_path / "gpu.csv"
    with pytest.raises(SystemExit) as e:
        _run_collector(monkeypatch, lambda *a, **k: FakeDcgmi(UNREACHABLE), ["--csv", str(out)])
    assert e.value.code == 2
    err = capsys.readouterr().err
    assert "Unable to connect to host engine" in err and "nvidia-dcgm" in err
    assert not out.exists()


def test_dcgm_collector_fails_with_guidance_when_dcgmi_is_missing(monkeypatch, tmp_path, capsys):
    out = tmp_path / "gpu.csv"
    out.write_text("earlier run\n")

    def no_dcgmi(*a, **k):
        raise FileNotFoundError("dcgmi")

    with pytest.raises(SystemExit) as e:
        _run_collector(monkeypatch, no_dcgmi, ["--csv", str(out)])
    assert e.value.code == 2
    assert "DCGM" in capsys.readouterr().err
    assert out.read_text() == "earlier run\n"            # 이전 결과를 지우지 않는다


def test_dcgm_collector_writes_rows_until_the_time_limit(monkeypatch, tmp_path):
    out = tmp_path / "gpu.csv"
    _run_collector(monkeypatch, lambda *a, **k: FakeDcgmi(DCGM), ["--csv", str(out), "--secs", "0"])
    lines = out.read_text().splitlines()
    assert lines[0] == "ts,gpu,bus,rxpci_MBps,txpci_MBps"
    assert [line.split(",", 1)[1] for line in lines[1:]] == ["0,00000000:31:00.0,1500.0,28700.0"]


@pytest.mark.parametrize("line, expected", [
    ("# gpu   rxpci   txpci\n", None),
    ("# Idx    MB/s    MB/s\n", None),
    ("    0   32000    1200\n", ("0", 32000.0, 1200.0)),
    ("    1       -       -\n", None),
    ("\n", None),
])
def test_nvidia_smi_dmon_lines(line, expected):
    assert nvidia.parse_dmon_line(line) == expected
