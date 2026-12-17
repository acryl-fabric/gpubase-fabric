# Copyright 2026 ACRYL Inc. and the JONATHAN GPUBASE Fabric contributors
# SPDX-License-Identifier: MPL-2.0
#
# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""NIC 드라이버 통계(`ethtool -S` 와 같은 값)를 프로그램을 띄우지 않고 읽는다.

`ethtool -S` 가 쓰는 SIOCETHTOOL ioctl(GSSET_INFO → GSTRINGS → GSTATS)을 직접 부른다. 프로세스를 만들지
않으므로 짧은 간격에서도 비용이 드라이버가 값을 모으는 시간뿐이다. root 가 필요 없다(GSTATS 는 읽기).
"""
import array
import errno
import fcntl
import socket
import struct

SIOCETHTOOL = 0x8946
ETHTOOL_GSSET_INFO = 0x37
ETHTOOL_GSTRINGS = 0x1B
ETHTOOL_GSTATS = 0x1D
ETH_SS_STATS = 1
ETH_GSTRING_LEN = 32
IFREQ_SIZE = 40


def _ioctl(sock, ifname, buf):
    addr, _ = buf.buffer_info()
    ifr = bytearray(struct.pack("16sP", ifname.encode()[:15], addr).ljust(IFREQ_SIZE, b"\0"))
    fcntl.ioctl(sock.fileno(), SIOCETHTOOL, ifr, True)


def read_stats(ifname):
    """→ (상태, {이름: 값}). 상태: ok | missing(인터페이스 없음) | denied | unsupported | error."""
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
            buf = array.array("B", struct.pack("IIQI", ETHTOOL_GSSET_INFO, 0, 1 << ETH_SS_STATS, 0))
            _ioctl(s, ifname, buf)
            _, _, mask, n = struct.unpack("IIQI", buf.tobytes())
            if not mask & (1 << ETH_SS_STATS) or n == 0:
                return "unsupported", {}
            buf = array.array("B", struct.pack("III", ETHTOOL_GSTRINGS, ETH_SS_STATS, n) + bytes(n * ETH_GSTRING_LEN))
            _ioctl(s, ifname, buf)
            raw = buf.tobytes()[12:]
            names = [raw[i * ETH_GSTRING_LEN:(i + 1) * ETH_GSTRING_LEN].split(b"\0", 1)[0].decode(errors="replace")
                     for i in range(n)]
            buf = array.array("B", struct.pack("II", ETHTOOL_GSTATS, n) + bytes(n * 8))
            _ioctl(s, ifname, buf)
            got = struct.unpack("II", buf.tobytes()[:8])[1]
            if got != n:        # 그사이 드라이버가 항목 수를 바꿨다
                return "error", {}
            vals = struct.unpack(f"{n}Q", buf.tobytes()[8:8 + n * 8])
    except OSError as e:
        if e.errno in (errno.ENODEV, errno.ENXIO):
            return "missing", {}
        if e.errno in (errno.EPERM, errno.EACCES):
            return "denied", {}
        if e.errno in (errno.EOPNOTSUPP, errno.EINVAL):
            return "unsupported", {}
        return "error", {}
    return "ok", dict(zip(names, vals))
