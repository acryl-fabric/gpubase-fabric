# Copyright 2026 ACRYL Inc. and the JONATHAN GPUBASE Fabric contributors
# SPDX-License-Identifier: MPL-2.0
#
# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""merge_timeseries 와 공통 타임스탬프 형식. 시간대는 utc 픽스처로 고정한다."""
import calendar
import csv

import pytest

from observability import merge_timeseries as mt
from observability import timestamps

T0 = calendar.timegm((2026, 8, 5, 12, 0, 0))


def test_timestamps_round_trip(utc):
    assert timestamps.ts_ms(T0 + 0.1235) == "2026-08-05T12:00:00.123"
    assert timestamps.to_epoch("2026-08-05T12:00:00.250") == pytest.approx(T0 + 0.25)
    assert timestamps.to_epoch("2026-08-05T12:00:01") == T0 + 1


@pytest.mark.parametrize("ts, bucket, key", [
    ("2026-08-05T12:00:00", 1, "2026-08-05T12:00:00.000"),        # 초 해상도(nvidia-smi)
    ("2026-08-05T12:00:00.734", 1, "2026-08-05T12:00:00.000"),    # ms 해상도(spine, DCGM)
    ("2026-08-05T12:00:00.734", 0.5, "2026-08-05T12:00:00.500"),
    ("2026-08-05T12:00:00.999", 0.5, "2026-08-05T12:00:00.500"),
    ("2026-08-05T12:00:00.123", 0.1, "2026-08-05T12:00:00.100"),
    ("2026-08-05T12:00:03.700", 2, "2026-08-05T12:00:02.000"),
])
def test_bucket_key_floors_to_bucket(utc, ts, bucket, key):
    assert mt.bucket_key(ts, bucket) == key


@pytest.mark.parametrize("ts, bucket, key", [
    ("2026-08-05T12:00:00.000", 0.1, "2026-08-05T12:00:00.000"),
    ("2026-08-05T12:00:00.100", 0.1, "2026-08-05T12:00:00.100"),
    ("2026-08-05T12:00:00.200", 0.1, "2026-08-05T12:00:00.200"),
    ("2026-08-05T12:00:00.010", 0.01, "2026-08-05T12:00:00.010"),
    ("2026-08-05T12:00:59.990", 0.01, "2026-08-05T12:00:59.990"),
])
def test_sample_on_a_bucket_boundary_stays_in_its_own_bucket(utc, ts, bucket, key):
    """부동소수 나머지 연산은 경계 샘플을 앞 버킷으로 보낸다(12:00:00.100 → …00.000)."""
    assert mt.bucket_key(ts, bucket) == key


@pytest.mark.parametrize("bucket", [0.01, 0.1, 0.5, 1])
def test_every_millisecond_lands_in_the_right_bucket(utc, bucket):
    step = round(bucket * 1000)
    for sec in (0, 1, 59):
        for ms in range(1000):
            want = ms // step * step
            assert mt.bucket_key(f"2026-08-05T12:00:{sec:02d}.{ms:03d}", bucket) == \
                f"2026-08-05T12:00:{sec:02d}.{want:03d}"


def test_bucket_below_one_millisecond_is_rejected(utc):
    with pytest.raises(ValueError):
        mt.bucket_key("2026-08-05T12:00:00.000", 0.0001)


def test_agg_median_mean_and_empty():
    assert mt.agg([1.0, 2.0, 9.0], "p50") == 2.0
    assert mt.agg([1.0, 2.0, 9.0], "mean") == 4.0
    assert mt.agg([], "p50") == ""


def _write(path, text):
    path.write_text(text)
    return str(path)


def test_load_spine_aggregates_numeric_columns_per_bucket(utc, tmp_path):
    spine = _write(tmp_path / "spine.csv",
                   "ts,tag,pcie.NIC.in,mem.read\n"
                   "2026-08-05T12:00:00.100,v,1.0,3\n"
                   "2026-08-05T12:00:00.400,v,2.0,\n"
                   "2026-08-05T12:00:00.700,v,9.0,5\n"
                   "2026-08-05T12:00:01.050,v,4.0,7\n")
    out, cols = mt.load_spine(spine, 1, "p50")
    assert cols == ["pcie.NIC.in", "mem.read"]          # tag 같은 비수치 열은 빠진다
    assert out["2026-08-05T12:00:00.000"] == {"pcie.NIC.in": 2.0, "mem.read": 4.0}
    assert out["2026-08-05T12:00:01.000"] == {"pcie.NIC.in": 4.0, "mem.read": 7.0}


def test_load_gpu_pivots_by_bus_and_converts_to_gbps(utc, tmp_path):
    gpu = _write(tmp_path / "gp.csv",
                 "ts,gpu,bus,rxpci_MBps,txpci_MBps\n"
                 "2026-08-05T12:00:00.100,0,B0,1000,28700\n"
                 "2026-08-05T12:00:00.200,1,B1,500,0\n"
                 "2026-08-05T12:00:00.300,0,B0,3000,29700\n")
    out, cols = mt.load_gpu(gpu, 1, "p50")
    assert cols == ["gpu.B0.rx_GBps", "gpu.B0.tx_GBps", "gpu.B1.rx_GBps", "gpu.B1.tx_GBps"]
    assert out["2026-08-05T12:00:00.000"] == {
        "gpu.B0.rx_GBps": 2.0, "gpu.B0.tx_GBps": 29.2,
        "gpu.B1.rx_GBps": 0.5, "gpu.B1.tx_GBps": 0.0}


def test_merge_outer_joins_streams_on_sub_second_buckets(utc, tmp_path, capsys, monkeypatch):
    """E5: spine(ms) 와 DCGM GPU(ms) 를 0.5초 버킷으로 합친다. 한쪽만 있는 버킷도 남는다."""
    spine = _write(tmp_path / "spine.csv",
                   "ts,tag,mem.read\n2026-08-05T12:00:00.120,v,1.5\n2026-08-05T12:00:00.620,v,2.5\n")
    gpu = _write(tmp_path / "gp.csv",
                 "ts,gpu,bus,rxpci_MBps,txpci_MBps\n"
                 "2026-08-05T12:00:00.130,0,B0,100,29700\n"
                 "2026-08-05T12:00:01.130,0,B0,100,200\n")
    out = tmp_path / "merged.csv"
    monkeypatch.setattr("sys.argv", ["merge", "--spine", spine, "--gpu", gpu,
                                     "--out", str(out), "--bucket", "0.5"])
    mt.main()
    rows = list(csv.reader(out.open()))
    assert rows == [
        ["ts", "mem.read", "gpu.B0.rx_GBps", "gpu.B0.tx_GBps"],
        ["2026-08-05T12:00:00.000", "1.5", "0.1", "29.7"],
        ["2026-08-05T12:00:00.500", "2.5", "", ""],
        ["2026-08-05T12:00:01.000", "", "0.1", "0.2"],
    ]
    assert "양쪽겹침 1" in capsys.readouterr().out
