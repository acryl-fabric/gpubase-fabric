# Copyright 2026 ACRYL Inc. and the JONATHAN GPUBASE Fabric contributors
# SPDX-License-Identifier: MPL-2.0
#
# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""작업 감독(collect -- 명령 의 내부용): python -I -S _task.py GO_FD STATUS_FD -- 명령 [인자...]

수집기가 GO_FD 에 한 바이트를 쓰면 명령으로 exec 한다. 그 전에 수집기가 이 pid 에 작업 카운터를 붙인다.
- STATUS_FD 는 exec 직전에 CLOEXEC 로 바꾼다. exec 에 성공하면 그냥 닫히고(수집기는 EOF 를 본다), 실패하면
  "errno 설명"을 쓰고 127 로 끝낸다.
- 수집기가 신호를 주기 전에 죽으면(GO_FD 가 EOF) 아무것도 실행하지 않고 125 로 끝낸다.
패키지를 import 하지 않는다(작업 폴더의 같은 이름 패키지와 섞이지 않게, 그리고 빨리 뜨게).
"""
import os
import sys


def main(argv):
    go, status = int(argv[1]), int(argv[2])
    if argv[3] != "--" or len(argv) < 5:
        os._exit(2)
    cmd = argv[4:]
    try:
        got = os.read(go, 1)
    except OSError:
        got = b""
    os.close(go)
    if not got:
        os._exit(125)
    os.set_inheritable(status, False)
    try:
        os.execvp(cmd[0], cmd)
    except OSError as e:
        os.write(status, f"{e.errno} {e.strerror}".encode())
        os._exit(127)


if __name__ == "__main__":
    main(sys.argv)
