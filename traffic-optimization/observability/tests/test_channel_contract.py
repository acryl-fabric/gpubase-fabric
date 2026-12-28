# Copyright 2026 ACRYL Inc. and the JONATHAN GPUBASE Fabric contributors
# SPDX-License-Identifier: MPL-2.0
#
# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""채널 계약: 누적 카운터 차분, 리셋, 빈 값, 묶음 상태, 열 이름과 열 사전."""
import math

import pytest

from observability.channels.base import Field, Snapshot, compute, group_status
from observability.run import ColumnSet


def f(metric="to_host", keys=("a",), calc="rate", scale=1.0, target="0000:31:00.0", group="link", kind="rate", **kw):
    fl = Field(channel="link", group=group, target=target, metric=metric, unit="GBps", kind=kind, keys=keys,
               calc=calc, scale=scale, **kw)
    fl.col = f"{target}/{metric}"
    return fl


def snap(t, **values):
    return Snapshot(t, t, values)


def test_rate_uses_the_real_elapsed_time_between_reads():
    out, fail, reset = compute([f(scale=1e-9)], snap(10.0, a=0), snap(10.5, a=2e9))
    assert out == {"0000:31:00.0/to_host": pytest.approx(4.0)} and not fail and not reset


def test_increment_and_state():
    fields = [f("pause", keys=("p",), calc="increment", kind="increment"), f("width", keys=("w",), calc="state", kind="state")]
    out, _, _ = compute(fields, snap(1, p=5, w=16), snap(2, p=9, w=8))
    assert out == {"0000:31:00.0/pause": 4, "0000:31:00.0/width": 8}


def test_counter_missing_on_either_end_is_empty_not_zero():
    """기존 lib_spine 은 한쪽에만 있는 카운터를 0 으로 채워 거짓 증가량을 만들었다."""
    out, _, _ = compute([f(keys=("a", "b"))], snap(1, a=1, b=1), snap(2, a=5))
    assert out["0000:31:00.0/to_host"] is None
    out, _, _ = compute([f()], snap(1), snap(2, a=5))
    assert out["0000:31:00.0/to_host"] is None


def test_counter_reset_is_checked_per_source_and_reported():
    out, fail, reset = compute([f(keys=("a", "b"))], snap(1, a=10, b=10), snap(2, a=12, b=3))
    assert out["0000:31:00.0/to_host"] is None and reset and fail == {"0000:31:00.0": "reset"}


def test_non_finite_values_are_empty():
    out, _, _ = compute([f(), f("w", keys=("w",), calc="state", kind="state")],
                        snap(1, a=0, w=1), snap(2, a=math.inf, w=math.nan))
    assert set(out.values()) == {None}


def test_first_snapshot_has_no_rate():
    out, _, _ = compute([f(), f("w", keys=("w",), calc="state", kind="state")], None, snap(2, a=1, w=4))
    assert out == {"0000:31:00.0/to_host": None, "0000:31:00.0/w": 4}


def test_zero_means_counted_zero():
    out, _, _ = compute([f()], snap(1, a=7), snap(2, a=7))
    assert out["0000:31:00.0/to_host"] == 0


@pytest.mark.parametrize("values,fail,reset,read,expected", [
    ({"x": 1, "y": 2}, {}, False, "ok", "ok"),
    ({"x": 1, "y": None}, {"t": "timeout"}, False, "ok", "partial"),
    ({"x": None}, {"t": "timeout"}, False, "ok", "timeout"),
    ({"x": None}, {"t": "denied"}, False, "ok", "error"),
    ({"x": None}, {}, True, "ok", "reset"),
    ({}, {}, False, "timeout", "timeout"),
])
def test_group_status(values, fail, reset, read, expected):
    assert group_status(values, fail, reset, read) == expected


def test_column_names_are_unique_and_deterministic():
    a = Field("pause", "ethtool", "netdev:ens9.100", "rx", "count", "increment", ("k1",), calc="increment")
    b = Field("pause", "ethtool", "netdev:ens9_100", "rx", "count", "increment", ("k2",), calc="increment")
    c = Field("link", "link", "0000:31:00.0", "to_host", "GBps", "rate", ("k3",))
    cs = ColumnSet([a, b, c], ["link", "ethtool"])
    assert [x.col for x in cs.fields] == ["link__0000_31_00_0__to_host_GBps", "pause__netdev_ens9_100__rx_count",
                                          "pause__netdev_ens9_100__rx_count~2"]
    header = cs.header()
    assert len(header) == len(set(header))
    assert header[:5] == ["tick_ms", "t_end", "skipped_ticks", "window_ok", "read_ms"]
    assert header[5:9] == ["win.link.start_ms", "win.link.end_ms", "status.link", "fail.link"]


def test_dictionary_describes_every_column_with_a_role():
    c = Field("link", "link", "0000:31:00.0", "to_host", "GBps", "rate", ("k",), scope="block_payload",
              direction="to_host", topo_ref="link:0000:31:00", verified="measured")
    cs = ColumnSet([c], ["link"])
    d = {x["col"]: x for x in cs.dictionary()}
    assert set(d) == set(cs.header())
    v = d["link__0000_31_00_0__to_host_GBps"]
    assert (v["role"], v["window"], v["scope"], v["direction"], v["topo_ref"], v["verified"]) == \
        ("value", "link", "block_payload", "to_host", "link:0000:31:00", "measured")
    assert {d[k]["role"] for k in ("tick_ms", "win.link.start_ms", "status.link", "fail.link")} == \
        {"time", "window", "status", "fail"}
