# Copyright 2026 ACRYL Inc. and the JONATHAN GPUBASE Fabric contributors
# SPDX-License-Identifier: MPL-2.0
#
# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""hostenv: 가짜 루트 읽기, 상태 코드, 외부 명령 결과, 테스트 중 실제 호스트 차단."""
import os
import stat

import pytest

from observability import hostenv
from observability.hostenv import HostEnv, RealHostForbidden


@pytest.fixture
def tree(tmp_path):
    d = tmp_path / "sys" / "devices" / "pci0000:30" / "0000:30:02.0" / "0000:31:00.0"
    d.mkdir(parents=True)
    (d / "class").write_text("0x030200\n")
    (d / "numa_node").write_text("1\n")
    link = tmp_path / "sys" / "bus" / "pci" / "devices"
    link.mkdir(parents=True)
    (link / "0000:31:00.0").symlink_to(d)
    return tmp_path


def test_reads_under_the_fake_root_with_host_paths(tree):
    env = HostEnv(root=tree)
    assert env.read("/sys/bus/pci/devices/0000:31:00.0/class") == "0x030200"
    assert env.read_int("/sys/bus/pci/devices/0000:31:00.0/numa_node") == 1
    assert env.listdir("/sys/bus/pci/devices") == ["0000:31:00.0"]
    # 돌려주는 경로도 호스트 기준이다
    assert env.realpath("/sys/bus/pci/devices/0000:31:00.0") == \
        "/sys/devices/pci0000:30/0000:30:02.0/0000:31:00.0"


def test_missing_paths_are_reported_not_raised(tree):
    env = HostEnv(root=tree)
    assert env.read_status("/sys/no/such") == ("missing", None)
    assert env.read("/sys/no/such", default="x") == "x"
    assert env.read_int("/sys/no/such") is None
    assert env.listdir("/sys/no/such") is None


@pytest.mark.skipif(os.geteuid() == 0, reason="root 는 권한과 상관없이 읽는다")
def test_unreadable_file_is_denied(tree):
    f = tree / "sys" / "secret"
    f.write_text("1\n")
    f.chmod(0)
    try:
        assert HostEnv(root=tree).read_status("/sys/secret") == ("denied", None)
    finally:
        f.chmod(stat.S_IRUSR | stat.S_IWUSR)


def test_tests_cannot_reach_the_real_host():
    with pytest.raises(RealHostForbidden):
        HostEnv()
    with pytest.raises(RealHostForbidden):
        hostenv._real_runner(["true"], 1)


def test_injected_runner_gets_the_command():
    seen = []
    env = HostEnv(root="/nonexistent", runner=lambda cmd, timeout: seen.append((cmd, timeout)) or
                  hostenv.Result("ok", 0, "out", ""))
    assert env.run(("lspci", "-s", "31:00.0"), 5).stdout == "out"
    assert seen == [(["lspci", "-s", "31:00.0"], 5)]


def _script(tmp_path, name, body):
    p = tmp_path / name
    p.write_text("#!/bin/sh\n" + body + "\n")
    p.chmod(0o755)
    return str(p)


def test_process_results_carry_status(tmp_path):
    ok = hostenv.run_process([_script(tmp_path, "ok", "echo hi")], 5)
    assert (ok.status, ok.returncode, ok.stdout) == ("ok", 0, "hi\n")
    bad = hostenv.run_process([_script(tmp_path, "bad", "echo no >&2; exit 3")], 5)
    assert (bad.status, bad.returncode, bad.stderr) == ("error", 3, "no\n")
    assert hostenv.run_process([str(tmp_path / "absent")], 5).status == "missing"


def test_a_stuck_process_times_out(tmp_path):
    r = hostenv.run_process([_script(tmp_path, "stuck", "sleep 5")], 0.2)
    assert r.status == "timeout" and r.returncode is None
