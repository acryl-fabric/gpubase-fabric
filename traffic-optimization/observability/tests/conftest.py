# Copyright 2026 ACRYL Inc. and the JONATHAN GPUBASE Fabric contributors
# SPDX-License-Identifier: MPL-2.0
#
# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""테스트 공통: 실제 호스트를 읽지 못하게 막는다. CI 러너에는 GPU·RDMA NIC·uncore PMU 가 없고, 가짜 트리는
tests/fakehost.py 가 만든다."""
import pytest

from observability import hostenv


@pytest.fixture(autouse=True)
def forbid_real_host():
    """새 구조의 모듈은 HostEnv 를 거쳐 호스트에 닿는다. 테스트 중에는 실제 /sys·/proc 와
    실제 명령 실행을 막아, 가짜 트리를 빠뜨린 테스트가 개발 서버에서만 통과하지 않게 한다."""
    hostenv.forbid_real_host(True)
    yield
    hostenv.forbid_real_host(False)
