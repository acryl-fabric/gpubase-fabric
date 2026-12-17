# Copyright 2026 ACRYL Inc. and the JONATHAN GPUBASE Fabric contributors
# SPDX-License-Identifier: MPL-2.0
#
# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""perfev: PMU 이벤트 문자열 → config, errno → 가용성, HostEnv 의 perf 주입. 실제 카운터는 열지 않는다."""
import ctypes
import errno

import pytest

from observability import perfev
from observability.hostenv import HostEnv, RealHostForbidden

READ = 0x20FF


class Recorder:
    def __init__(self, err=None):
        self.err, self.calls = err, []

    def open(self, ptype, config, cpu, pid=-1, flags=0):
        self.calls.append(("open", ptype, config, cpu))
        if self.err:
            raise OSError(self.err, "x")
        return 7

    def read(self, h):
        return (5, 10, 10)

    def close(self, h):
        self.calls.append(("close", h))


def test_host_env_uses_the_injected_perf_and_maps_errors(tmp_path):
    rec = Recorder()
    env = HostEnv(root=tmp_path, perf=rec)
    assert env.perf_open(91, READ, 32) == ("ok", 7) and env.perf_read(7) == (5, 10, 10)
    env.perf_close(7)
    assert rec.calls == [("open", 91, READ, 32), ("close", 7)]
    assert HostEnv(root=tmp_path, perf=Recorder(errno.EACCES)).perf_open(91, READ, 0) == ("denied", None)
    assert HostEnv(root=tmp_path, perf=Recorder(errno.ENODEV)).perf_open(91, READ, 0) == ("unsupported", None)


def test_real_perf_is_blocked_in_tests(tmp_path):
    env = HostEnv(root=tmp_path)
    with pytest.raises(RealHostForbidden):
        env.perf_open(91, READ, 0)


@pytest.mark.parametrize("spec,formats,expected", [
    ("event=0xff,umask=0x20", {"event": "config:0-7", "umask": "config:8-15"}, 0x20FF),
    ("event=0x04,umask=0x0f", {"event": "config:0-7", "umask": "config:8-15"}, 0x0F04),
    ("event=0x1,edge", {"event": "config:0-7", "edge": "config:18"}, 0x1 | 1 << 18),
    ("event=0x1ff", {"event": "config:0-7,32-35"}, 0xFF | 0x1 << 32),     # 나뉜 비트 범위
])
def test_encode_follows_the_format_files(spec, formats, expected):
    assert perfev.encode(spec, formats) == expected


@pytest.mark.parametrize("spec,formats", [
    ("event=0x100", {"event": "config:0-7"}),                  # 비트보다 크다
    ("event=0x1,umask=0x2", {"event": "config:0-7"}),          # 형식 파일에 없다
    ("event=0x1", {"event": "config1:0-7"}),                   # config1 은 다루지 않는다
])
def test_encode_refuses_what_it_cannot_express(spec, formats):
    with pytest.raises(ValueError):
        perfev.encode(spec, formats)


def test_perf_errors_map_to_availability():
    assert perfev.status_of(errno.EACCES) == "denied" and perfev.status_of(errno.ENOENT) == "unsupported"
    assert perfev.status_of(errno.EMFILE) == "error"
    assert ctypes.sizeof(perfev._Attr) == 64                            # PERF_ATTR_SIZE_VER0
