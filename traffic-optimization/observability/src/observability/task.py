# Copyright 2026 ACRYL Inc. and the JONATHAN GPUBASE Fabric contributors
# SPDX-License-Identifier: MPL-2.0
#
# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""collect -- 명령: 작업 하나를 감싸 실행하고 시작·끝·종료 코드를 남긴다.

1. spawn(): 감독 프로세스(_task.py)를 띄운다. 감독은 신호를 기다린다. 이때 pid 가 정해져서, 작업 카운터
   (task 채널)를 exec 전에 붙일 수 있다(카운터는 exec 때 켜진다).
2. start(): 신호를 보내고, 상태 파이프가 EOF 면 exec 성공, 내용이 오면 exec 실패(errno)다.
3. 작업이 끝나는 시각은 wait 를 기다리는 스레드가 단조 시계로 바로 적는다(틱 간격과 상관없이 정확하게).
4. terminate(): 수집이 먼저 끝나면(SIGTERM, Ctrl-C) 작업에 SIGTERM, grace 초 뒤 SIGKILL.

작업의 표준 입출력은 수집기의 것을 그대로 물려받는다. 같은 프로세스 그룹이라 터미널의 Ctrl-C 는 작업에도 간다.
"""
import os
import select
import signal
import subprocess
import sys
import threading

SUPERVISOR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "_task.py")


class Task:
    def __init__(self, argv, clock, redact=False, env=None):
        self.argv, self.clock, self.redact = list(argv), clock, redact
        self.env = dict(env or {})      # 작업에 더 넘길 환경 변수(예: PROF_MARK)
        self.proc = None
        self.status = "pending"         # pending → running → finished | exec_failed | killed
        self.start_mono = self.end_mono = None
        self.exit_code = self.signal = None
        self.error = ""
        self._done = threading.Event()

    @property
    def pid(self):
        return self.proc.pid if self.proc else None

    def spawn(self):
        go_r, self._go_w = os.pipe()
        self._st_r, st_w = os.pipe()
        try:
            self.proc = subprocess.Popen([sys.executable, "-I", "-S", SUPERVISOR, str(go_r), str(st_w), "--", *self.argv],
                                         pass_fds=(go_r, st_w), env={**os.environ, **self.env} if self.env else None)
        finally:
            os.close(go_r)
            os.close(st_w)

    def start(self, timeout_s=10):
        """신호를 보내고 exec 결과를 기다린다 → True(작업이 돈다) 또는 False(exec 실패)."""
        t = self.clock.now()
        os.write(self._go_w, b"g")
        os.close(self._go_w)
        msg = b""
        ready, _, _ = select.select([self._st_r], [], [], timeout_s)
        if ready:
            while True:
                chunk = os.read(self._st_r, 4096)
                if not chunk:
                    break
                msg += chunk
        os.close(self._st_r)
        self.start_mono = t
        if msg or not ready:
            self.status = "exec_failed"
            self.error = msg.decode("utf-8", "replace") or "exec 결과를 받지 못했다"
            self._reap()
            return False
        self.status = "running"
        threading.Thread(target=self._reap, daemon=True).start()
        return True

    def _reap(self):
        rc = self.proc.wait()
        self.end_mono = self.clock.now()
        if rc < 0:
            self.signal = -rc
        else:
            self.exit_code = rc
        if self.status == "running":
            self.status = "finished" if rc >= 0 else "killed"
        self._done.set()

    @property
    def done(self):
        return self._done.is_set()

    def wait(self, timeout=None):
        return self._done.wait(timeout)

    def terminate(self, grace_s=10):
        """수집이 먼저 끝날 때. 아직 신호를 받지 않은 감독은 신호 없이 닫아 아무것도 실행하지 않게 한다."""
        if self.proc is None:
            return
        if self.status == "pending":
            os.close(self._go_w)
            os.close(self._st_r)
            self.proc.wait()
            self.status = "not_started"
            return
        if self.done:
            return
        try:
            self.proc.send_signal(signal.SIGTERM)
        except ProcessLookupError:
            pass
        if not self.wait(grace_s):
            try:
                self.proc.kill()
            except ProcessLookupError:
                pass
            self.wait(5)

    def as_dict(self):
        ms = lambda m: self.clock.utc_ms(m) if m is not None else None
        d = {"argv": ["<redacted>"] if self.redact else self.argv, "pid": self.pid, "status": self.status,
             "start_ms": ms(self.start_mono), "end_ms": ms(self.end_mono),
             "exit_code": self.exit_code, "signal": self.signal}
        if self.error:
            d["error"] = self.error
        return d
