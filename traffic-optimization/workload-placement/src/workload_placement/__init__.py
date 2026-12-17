# Copyright 2026 ACRYL Inc. and the JONATHAN GPUBASE Fabric contributors
# SPDX-License-Identifier: MPL-2.0
#
# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""토폴로지 인지 워크로드 배치·재배치 정책 엔진(1차년도).

관측 툴(observability)의 파일 출력만 읽는다: topology.json, prediction.json(혼자 프로파일의 자원 사용).
다른 컴포넌트를 import 하지 않는다. 재배치는 스스로 하지 않는다(관리자가 정하고 plan 으로 자리를 고를 수 있다).
"""

VERSION = "0.1.0"
