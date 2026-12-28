# Copyright 2026 ACRYL Inc. and the JONATHAN GPUBASE Fabric contributors
# SPDX-License-Identifier: MPL-2.0
#
# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""호스트 접근(파일 읽기와 외부 명령 실행)을 한 곳으로 모은다.

새 구조의 모듈은 /sys, /proc 를 직접 열거나 subprocess 를 직접 부르지 않고 HostEnv 를 거친다.
테스트는 가짜 루트(그 아래에 sys/, proc/)와 가짜 실행기를 넣는다. 테스트 중에 실제 호스트에
닿으려 하면 RealHostForbidden 이 난다(tests/conftest.py 가 forbid_real_host() 를 켠다).
"""
import os
import subprocess
from dataclasses import dataclass

_forbidden = False


class RealHostForbidden(RuntimeError):
    """테스트 중 실제 /sys·/proc 나 실제 명령에 닿으려 했다."""


def forbid_real_host(flag=True):
    global _forbidden
    _forbidden = flag


@dataclass(frozen=True)
class Result:
    """외부 명령 결과. status: ok(종료 코드 0) | error(0 이 아님·실행 실패) | missing(명령 없음) | timeout."""
    status: str
    returncode: int | None
    stdout: str
    stderr: str


def _text(b):
    if b is None:
        return ""
    return b.decode(errors="replace") if isinstance(b, bytes) else b


def run_process(cmd, timeout):
    """실제로 명령을 실행한다. 타임아웃이 지나면 프로세스를 끝내고 회수한 뒤 timeout 을 돌려준다."""
    try:
        r = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
    except FileNotFoundError:
        return Result("missing", None, "", f"{cmd[0]}: 명령을 찾을 수 없다")
    except subprocess.TimeoutExpired as e:
        return Result("timeout", None, _text(e.stdout), _text(e.stderr))
    except OSError as e:
        return Result("error", None, "", str(e))
    return Result("ok" if r.returncode == 0 else "error", r.returncode, r.stdout, r.stderr)


def _real_popen(cmd):
    if _forbidden:
        raise RealHostForbidden(f"테스트 중 실제 프로세스 실행: {cmd[0]}")
    return subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, bufsize=1)


def _real_ethtool(ifname):
    if _forbidden:
        raise RealHostForbidden(f"테스트 중 실제 ethtool 통계 읽기: {ifname}")
    from .ethtool import read_stats
    return read_stats(ifname)


_perf = None


def _real_perf():
    global _perf
    if _forbidden:
        raise RealHostForbidden("테스트 중 실제 perf 카운터 열기")
    if _perf is None:
        from .perfev import RealPerf
        _perf = RealPerf()
    return _perf


def _real_runner(cmd, timeout):
    if _forbidden:
        raise RealHostForbidden(f"테스트 중 실제 명령 실행: {cmd[0]}")
    return run_process(cmd, timeout)


class HostEnv:
    """root 가 None 이면 실제 호스트, 경로면 그 아래(root/sys, root/proc)를 호스트처럼 읽는다.

    경로 인자는 언제나 호스트 기준 절대 경로("/sys/bus/pci/devices")로 쓰고, 돌려주는 경로도
    호스트 기준이다. 그래서 모듈 코드는 가짜 트리인지 모른다.
    """

    def __init__(self, root=None, runner=None, ethtool=None, popen=None, perf=None):
        if root is None and runner is None and _forbidden:
            raise RealHostForbidden("테스트 중 실제 호스트용 HostEnv 를 만들었다")
        self.root = None if root is None else os.fspath(root).rstrip("/")
        self._runner = runner or _real_runner
        self._ethtool = ethtool or _real_ethtool
        self._popen = popen or _real_popen
        self._perf = perf          # None 이면 실제 perf_event_open(처음 쓸 때 연다)

    def _p(self, path):
        if self.root is None:
            return path
        return self.root + path

    def _host(self, path):
        if self.root is None:
            return path
        if path == self.root or path.startswith(self.root + "/"):
            return path[len(self.root):] or "/"
        return path   # 가짜 트리 밖을 가리키는 링크는 그대로 둔다

    def read_status(self, path):
        """→ (상태, 내용). 상태: ok | missing | denied | error. 내용은 끝 공백을 뗀 문자열(ok 가 아니면 None)."""
        try:
            with open(self._p(path), encoding="utf-8", errors="replace") as f:
                return "ok", f.read().rstrip()
        except FileNotFoundError:
            return "missing", None
        except PermissionError:
            return "denied", None
        except OSError:
            return "error", None

    def read(self, path, default=None):
        status, text = self.read_status(path)
        return text if status == "ok" else default

    def read_int(self, path, default=None, base=0):
        text = self.read(path)
        if text is None:
            return default
        try:
            return int(text.split()[0], base)
        except (ValueError, IndexError):
            return default

    def listdir(self, path):
        """이름 목록(정렬). 디렉터리가 없거나 읽을 수 없으면 None."""
        try:
            return sorted(os.listdir(self._p(path)))
        except OSError:
            return None

    def exists(self, path):
        return os.path.exists(self._p(path))

    def isdir(self, path):
        return os.path.isdir(self._p(path))

    def realpath(self, path):
        return self._host(os.path.realpath(self._p(path)))

    def run(self, cmd, timeout):
        return self._runner(list(cmd), timeout)

    def popen(self, cmd):
        """출력을 계속 내는 명령(dcgmi dmon 등)을 띄운다 → stdout·stderr 가 텍스트 파이프인 Popen."""
        return self._popen(list(cmd))

    def ethtool_stats(self, ifname):
        """NIC 드라이버 통계 → (상태, {이름: 값}). `ethtool -S` 와 같은 값을 ioctl 로 읽는다."""
        return self._ethtool(ifname)

    def _perf_impl(self):
        return self._perf if self._perf is not None else _real_perf()

    def perf_open(self, pmu_type, config, cpu, pid=-1, flags=0):
        """perf 카운터 하나를 연다 → (상태, 핸들). 상태: ok | denied | unsupported | error."""
        impl = self._perf_impl()
        try:
            return "ok", impl.open(pmu_type, config, cpu, pid, flags)
        except OSError as e:
            from .perfev import status_of
            return status_of(e.errno), None

    def perf_read(self, handle):
        """→ (값, 켜져 있던 시간 ns, 실제로 센 시간 ns). 실패하면 OSError."""
        return self._perf_impl().read(handle)

    def perf_close(self, handle):
        try:
            self._perf_impl().close(handle)
        except OSError:
            pass
