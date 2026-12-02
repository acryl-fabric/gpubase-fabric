# Copyright 2026 ACRYL Inc. and the JONATHAN GPUBASE Fabric contributors
# SPDX-License-Identifier: MPL-2.0
#
# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""mbm 채널: resctrl MBM → 소켓(L3 도메인)별 코어 메모리 트래픽 total·local GB/s. 가짜 sysfs."""
import shutil

import pytest

from observability import topology as tp
from observability.channels.mbm import MbmChannel
from observability.hostenv import HostEnv

from channel_util import StepClock, two_reads
from fakehost import dev_node
from test_collect import host        # noqa: F401  (fixture)

GB = 10 ** 9


def setup(tmp_path, h=None, intel=True):
    h = h or dev_node(tmp_path)
    if intel:
        (h.root / "proc").mkdir(exist_ok=True)
        (h.root / "proc" / "cpuinfo").write_text("processor\t: 0\nvendor_id\t: GenuineIntel\n")
    env = HostEnv(root=h.root)
    ch = MbmChannel()
    fields, avail = ch.probe(env, tp.build(env), "always")
    return h, env, ch, fields, avail


def test_total_and_local_per_socket(tmp_path):
    h = dev_node(tmp_path).resctrl({0: (100, 100), 1: (5 * GB, 4 * GB)})
    h, env, ch, fields, avail = setup(tmp_path, h)
    assert {(f.target, f.metric) for f in fields} == {(s, m) for s in ("socket:0", "socket:1") for m in ("mbm_total", "mbm_local")}
    f = next(f for f in fields if f.target == "socket:1" and f.metric == "mbm_total")
    assert f.verified == "measured" and f.topo_ref == "socket:1" and f.dims["domain"] == "mon_L3_01"

    def traffic():                       # 소켓 0 코어가 원격(소켓 1 메모리)으로 2 GB, 소켓 1 은 로컬 3 GB
        h.resctrl({0: (100 + 2 * GB, 100), 1: (8 * GB, 7 * GB)})
    vals, fail = two_reads(ch, fields, env, "mbm", StepClock(), traffic)
    assert vals == {"socket:0|mbm_total": pytest.approx(2.0), "socket:0|mbm_local": 0,
                    "socket:1|mbm_total": pytest.approx(3.0), "socket:1|mbm_local": pytest.approx(3.0)}
    assert fail == {} and [a.status for a in avail] == ["ok", "ok"]


def test_other_control_groups_are_added_so_the_socket_total_stays_whole(tmp_path):
    h = dev_node(tmp_path).resctrl({0: (0, 0), 1: (GB, GB)}).resctrl({0: (0, 0), 1: (GB, GB)}, group="jobs")
    h, env, ch, fields, avail = setup(tmp_path, h)

    def traffic():
        h.resctrl({0: (0, 0), 1: (2 * GB, 2 * GB)})                      # 기본 그룹 +1 GB
        h.resctrl({0: (0, 0), 1: (3 * GB, 2 * GB)}, group="jobs")        # 다른 그룹 +2 GB(그 가운데 1 GB 원격)
    vals, _ = two_reads(ch, fields, env, "mbm", StepClock(), traffic)
    assert vals["socket:1|mbm_total"] == pytest.approx(3.0) and vals["socket:1|mbm_local"] == pytest.approx(2.0)


def test_a_removed_group_shows_as_a_reset_not_a_negative_rate(tmp_path):
    h = dev_node(tmp_path).resctrl({0: (0, 0), 1: (GB, GB)}).resctrl({0: (0, 0), 1: (GB, GB)}, group="jobs")
    h, env, ch, fields, avail = setup(tmp_path, h)
    vals, fail = two_reads(ch, fields, env, "mbm", StepClock(),
                           lambda: shutil.rmtree(h.root / "sys" / "fs" / "resctrl" / "jobs"))
    assert vals["socket:1|mbm_total"] is None and fail["socket:1"] == "reset"


def test_an_unavailable_reading_empties_that_socket_for_the_tick(tmp_path):
    h = dev_node(tmp_path).resctrl({0: (0, 0), 1: (0, 0)})
    h, env, ch, fields, avail = setup(tmp_path, h)
    vals, fail = two_reads(ch, fields, env, "mbm", StepClock(),
                           lambda: h.resctrl({0: (GB, GB), 1: ("Unavailable", 5)}))
    assert vals["socket:0|mbm_total"] == pytest.approx(1.0)
    assert vals["socket:1|mbm_total"] is None and vals["socket:1|mbm_local"] is None
    assert fail == {"socket:1": "unavailable"}


@pytest.mark.parametrize("make,reason", [
    (lambda h: (h.root / "sys" / "fs" / "resctrl").mkdir(parents=True), "마운트되지 않았다"),
    (lambda h: None, "커널에 resctrl 이 없다"),
    (lambda h: h.resctrl({0: (0, 0)}, features="llc_occupancy"), "MBM"),
])
def test_without_mbm_the_channel_explains_why(tmp_path, make, reason):
    h = dev_node(tmp_path)
    make(h)
    h, env, ch, fields, avail = setup(tmp_path, h)
    assert fields == [] and avail[0].status == "unsupported" and reason in avail[0].reason


def test_unknown_vendor_is_documented_and_unmapped_domains_keep_their_l3_id(tmp_path):
    h = dev_node(tmp_path).resctrl({0: (0, 0), 7: (0, 0)})
    h, env, ch, fields, avail = setup(tmp_path, h, intel=False)
    assert {f.target for f in fields} == {"socket:0", "l3:7"}
    assert {f.verified for f in fields} == {"documented"}


def test_collect_and_page_put_mbm_next_to_the_memory_controller(host, tmp_path):
    import csv
    from observability import timeline
    from test_collect import FakeTime, run
    h, env, stats = host
    h.resctrl({0: (0, 0), 1: (0, 0)})
    n = {"b": 0}

    def tick(mono):
        n["b"] += GB // 10
        h.resctrl({0: (n["b"], 0), 1: (0, 0)})                 # 소켓 0 코어가 원격으로만
    ft = FakeTime()
    ft.on_sleep = tick
    c, status = run(env, tmp_path / "r", ft, duration_s=3, channels=["mbm"])
    rows = list(csv.DictReader(open(tmp_path / "r" / "series.csv")))
    assert status == "finished" and all(r["status.mbm"] == "ok" for r in rows)
    assert all(float(r["mbm__socket_0__mbm_total_GBps"]) > 0 and float(r["mbm__socket_0__mbm_local_GBps"]) == 0
               for r in rows)
    text = timeline.page(c.topo, c.run_doc(), rows, "t", "s")
    assert "메모리 소켓 0" in text and "코어 트래픽 (MBM)" in text and "(공통 축)" in text
