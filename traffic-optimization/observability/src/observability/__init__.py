# Copyright 2026 ACRYL Inc. and the JONATHAN GPUBASE Fabric contributors
# SPDX-License-Identifier: MPL-2.0
#
# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""네트워크–PCIe 통합 관측 모니터링 툴.

각 도구는 모듈로 실행한다: ``python -m observability.<모듈>``.
"""

import os

COMPONENT = "observability"
VERSION = os.environ.get("GPUBASE_FABRIC_VERSION", "dev")
