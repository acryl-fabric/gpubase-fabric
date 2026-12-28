# Copyright 2026 ACRYL Inc. and the JONATHAN GPUBASE Fabric contributors
# SPDX-License-Identifier: MPL-2.0
#
# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""Linux perf 카운터를 perf 프로그램 없이 읽는다(perf_event_open 시스템 호출, ctypes).

- RealPerf.open(pmu_type, config, cpu) → fd. 소켓 단위(uncore) 카운터는 pid=-1, cpu=그 소켓의 CPU 하나로
  연다. 시스템 전체 카운터라 perf_event_paranoid ≤ 0 또는 CAP_PERFMON 이 있어야 한다.
- RealPerf.read(fd) → (값, 켜져 있던 시간 ns, 실제로 센 시간 ns). 실제로 센 시간이 더 짧으면 다중화된 것이다.
- encode(): sysfs 의 PMU 이벤트 문자열("event=0xff,umask=0x20")을 형식 파일("config:0-7")에 따라 config
  값으로 바꾼다. perf 프로그램이 하는 일과 같다. config1·config2 를 쓰는 이벤트는 다루지 않는다.
"""
import ctypes
import errno
import os
import platform
import struct

SYSCALL = {"x86_64": 298, "aarch64": 241}
FORMAT_TOTAL_TIME_ENABLED, FORMAT_TOTAL_TIME_RUNNING = 1, 2
FLAG_FD_CLOEXEC = 8
# perf_event_attr.flags 비트
DISABLED, INHERIT, EXCLUDE_KERNEL, EXCLUDE_HV, ENABLE_ON_EXEC = 1 << 0, 1 << 1, 1 << 5, 1 << 6, 1 << 12
# 일반 이벤트(type, config): PERF_TYPE_HARDWARE = 0, PERF_TYPE_SOFTWARE = 1
HARDWARE, SOFTWARE = 0, 1
GENERIC = {"cycles": (HARDWARE, 0), "instructions": (HARDWARE, 1), "cache-misses": (HARDWARE, 3),
           "task-clock": (SOFTWARE, 1), "context-switches": (SOFTWARE, 3), "cpu-migrations": (SOFTWARE, 4)}


class _Attr(ctypes.Structure):
    """struct perf_event_attr 의 앞부분(PERF_ATTR_SIZE_VER0 = 64 바이트). 나머지는 커널이 0 으로 본다."""
    _fields_ = [("type", ctypes.c_uint32), ("size", ctypes.c_uint32), ("config", ctypes.c_uint64),
                ("sample_period", ctypes.c_uint64), ("sample_type", ctypes.c_uint64),
                ("read_format", ctypes.c_uint64), ("flags", ctypes.c_uint64),
                ("wakeup_events", ctypes.c_uint32), ("bp_type", ctypes.c_uint32), ("config1", ctypes.c_uint64)]


def status_of(err):
    """errno → 가용성 상태."""
    if err in (errno.EACCES, errno.EPERM):
        return "denied"
    if err in (errno.ENOENT, errno.ENODEV, errno.EINVAL, errno.EOPNOTSUPP, errno.ENOSYS):
        return "unsupported"
    return "error"


class RealPerf:
    def __init__(self):
        self._nr = SYSCALL.get(platform.machine())
        self._libc = ctypes.CDLL(None, use_errno=True)
        self._libc.syscall.restype = ctypes.c_long

    def open(self, pmu_type, config, cpu, pid=-1, flags=0):
        """pid=-1·cpu=N: 그 CPU 전체(uncore 는 소켓). pid=P·cpu=-1: 그 작업(flags 에 INHERIT 면 자식·스레드 포함)."""
        if self._nr is None:
            raise OSError(errno.ENOSYS, f"{platform.machine()}: perf_event_open 번호를 모른다")
        a = _Attr(type=pmu_type, size=ctypes.sizeof(_Attr), config=config, flags=flags,
                  read_format=FORMAT_TOTAL_TIME_ENABLED | FORMAT_TOTAL_TIME_RUNNING)
        fd = self._libc.syscall(ctypes.c_long(self._nr), ctypes.byref(a), ctypes.c_int(pid), ctypes.c_int(cpu),
                                ctypes.c_int(-1), ctypes.c_ulong(FLAG_FD_CLOEXEC))
        if fd < 0:
            e = ctypes.get_errno()
            raise OSError(e, os.strerror(e))
        return fd

    def read(self, fd):
        return struct.unpack("QQQ", os.read(fd, 24))

    def close(self, fd):
        os.close(fd)


def parse_format(text):
    """'config:0-7' 또는 'config:0-7,32-35' 또는 'config1:3' → (필드, [(낮은 비트, 높은 비트)])."""
    field, _, bits = text.strip().partition(":")
    ranges = []
    for part in bits.split(","):
        lo, _, hi = part.partition("-")
        ranges.append((int(lo), int(hi or lo)))
    return field, ranges


def encode(spec, formats):
    """'event=0xff,umask=0x20' + {'event': 'config:0-7', 'umask': 'config:8-15'} → config 정수.
    모르는 항목이나 config 가 아닌 필드를 쓰는 항목이 있으면 ValueError."""
    config = 0
    for term in spec.strip().split(","):
        name, _, val = term.strip().partition("=")
        if name not in formats:
            raise ValueError(f"형식 파일에 없는 항목: {name}")
        field, ranges = parse_format(formats[name])
        if field != "config":
            raise ValueError(f"{name}: {field} 는 다루지 않는다")
        v = int(val, 0) if val else 1
        shift = 0
        for lo, hi in ranges:
            width = hi - lo + 1
            config |= ((v >> shift) & ((1 << width) - 1)) << lo
            shift += width
        if v >> shift:
            raise ValueError(f"{name}={val} 가 형식 비트보다 크다")
    return config
