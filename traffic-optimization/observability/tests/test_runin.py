# Copyright 2026 ACRYL Inc. and the JONATHAN GPUBASE Fabric contributors
# SPDX-License-Identifier: MPL-2.0
#
# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""경합 분석의 실행 폴더 읽기: 시각 맞춤, 구간 인스턴스, 열림·잘림, 진행량, 출력 경로 보호."""
import os

import pytest

from observability.runin import RunIn, check_output, protected_paths
from runfab import T0, F, const, make_run


def _cols():
    return [F("link", "link", "0000:98:00.0", "read", "GBps", "rate", const(1.0), scope="block_payload")]


def test_reads_columns_and_data_range(tmp_path):
    d = make_run(str(tmp_path / "r"), _cols(), n=10)
    r = RunIn(d)
    assert [c["metric"] for c in r.find("read")] == ["read"]
    assert r.find("read", target="0000:98:00.0", scope="block_payload")
    assert not r.find("read", scope="phy_port_frames")
    assert (r.data_from, r.data_to) == (T0, T0 + 10_000)
    assert not r.live


def test_not_a_run_folder(tmp_path):
    with pytest.raises(FileNotFoundError):
        RunIn(str(tmp_path))


def test_marks_shift_by_clock_skew(tmp_path):
    # 벽시계가 행 시각보다 300 ms 앞섰다: 표시 시각에서 300 을 빼야 행 시각이 된다
    d = make_run(str(tmp_path / "r"), _cols(), n=10, skew_ms=300,
                 marks=[(T0 + 2300, "start", "A/run"), (T0 + 8300, "end", "A/run")])
    r = RunIn(d)
    s = r.segments[0]
    assert (s.start_ms, s.end_ms, s.job, s.phase, s.instance) == (T0 + 2000, T0 + 8000, "A", "run", 1)
    assert r.skew_known


def test_missing_clock_means_zero_skew_unknown(tmp_path):
    d = make_run(str(tmp_path / "r"), _cols(), n=10, clock=False, marks=[(T0 + 2000, "start", "A")])
    r = RunIn(d)
    assert not r.skew_known and r.skew_ms == 0
    assert r.segments[0].phase == ""


def test_repeated_names_get_instances_and_open_segment(tmp_path):
    m = [(T0 + 1000, "start", "A/step"), (T0 + 2000, "end", "A/step"),
         (T0 + 3000, "start", "A/step"), (T0 + 3500, "start", "A/step"),   # 이미 열린 이름의 start 는 버림
         (T0 + 4000, "end", "A/step"), (T0 + 4500, "end", "B/x"),          # 짝 없는 end 는 버림
         (T0 + 5000, "start", "A/step")]                                   # 끝까지 열림
    d = make_run(str(tmp_path / "r"), _cols(), n=10, marks=m)
    r = RunIn(d)
    got = [(s.name, s.instance, s.start_ms, s.end_ms, s.open) for s in r.segments]
    assert got == [("A/step", 1, T0 + 1000, T0 + 2000, False), ("A/step", 2, T0 + 3000, T0 + 4000, False),
                   ("A/step", 3, T0 + 5000, T0 + 10_000, True)]
    assert r.jobs() == ["A"]


def test_segment_outside_kept_rows_is_truncated(tmp_path):
    d = make_run(str(tmp_path / "r"), _cols(), n=10,
                 marks=[(T0 - 5000, "start", "A/run"), (T0 + 20_000, "end", "A/run")])
    s = RunIn(d).segments[0]
    assert (s.start_ms, s.end_ms, s.truncated) == (T0, T0 + 10_000, True)


def test_progress_rate_handles_reset_duplicates_and_units(tmp_path):
    m = [(T0 + 1000, "progress", "A/run", 0, "steps"), (T0 + 2000, "progress", "A/run", 10, "steps"),
         (T0 + 2000, "progress", "A/run", 12, "steps"),                  # 같은 시각: 마지막 값
         (T0 + 3000, "progress", "A/run", 22, "steps"), (T0 + 4000, "progress", "A/run", 2, "steps"),  # 리셋
         (T0 + 5000, "progress", "A/run", 12, "steps")]
    r = RunIn(make_run(str(tmp_path / "r"), _cols(), n=10, marks=m))
    rate, unit, n, notes = r.progress_rate("A/run", T0, T0 + 10_000)
    assert unit == "steps" and n == 5 and "리셋" in notes
    assert rate == pytest.approx((12 + 10 + 10) / 3)                    # 리셋 구간(4초째)은 뺀다
    bins = r.progress_bins("A/run", T0 + 1000, T0 + 5000)
    assert bins[0] == pytest.approx(12) and bins[2] is None


def test_progress_mixed_units_gives_no_rate(tmp_path):
    m = [(T0 + 1000, "progress", "A/run", 0, "steps"), (T0 + 2000, "progress", "A/run", 5, "samples")]
    rate, _, _, notes = RunIn(make_run(str(tmp_path / "r"), _cols(), n=10, marks=m)).progress_rate("A/run", T0, T0 + 9000)
    assert rate is None and "단위가 섞였다" in notes[0]


def test_live_folder_drops_partial_last_line(tmp_path):
    d = make_run(str(tmp_path / "r"), _cols(), n=5, partial_tail=True)
    open(os.path.join(d, ".lock"), "w").close()
    r = RunIn(d)
    assert r.live and len(r.rows) == 5


def test_output_may_not_overwrite_inputs(tmp_path):
    d = make_run(str(tmp_path / "r"), _cols(), n=3)
    pred = tmp_path / "prediction.json"
    pred.write_text("{}")
    prot = protected_paths([d], [str(pred)])
    os.symlink(os.path.join(d, "series.csv"), tmp_path / "alias.csv")
    assert check_output(os.path.join(d, "run.json"), prot)
    assert check_output(str(tmp_path / "alias.csv"), prot)           # 별칭도 막는다
    assert check_output(str(pred), prot)
    assert check_output(d, prot)
    assert check_output(os.path.join(d, "rank.json"), prot) is None    # 실행 폴더 안 새 파일은 된다
    assert check_output("-", prot) is None
