# Copyright 2026 ACRYL Inc. and the JONATHAN GPUBASE Fabric contributors
# SPDX-License-Identifier: MPL-2.0
#
# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""mon_watch: 화면에 쓰는 장치 이름."""
import pytest

from observability import mon_watch as mw


@pytest.mark.parametrize("name, label, short", [
    ("Mellanox Technologies MT28908 Family [ConnectX-6]", "NIC", "ConnectX-6"),
    ("Mellanox Technologies MT27800 Family [ConnectX-5]", "NIC-IB", "ConnectX-5"),
    ("Mellanox Technologies MT2892 Family [ConnectX-6 Dx]", "NIC", "ConnectX-6"),   # 열 폭 10자
    ("Samsung Electronics Co Ltd NVMe SSD Controller SM981/PM981/PM983", "NVMe", "NVMe"),
    ("Intel Corporation Ethernet Controller 10G X550T (rev 01)", "NIC", "Intel-NIC"),
    ("", "NIC", ""),
])
def test_short_device_name_comes_from_the_model_in_brackets(name, label, short):
    """모델명은 lspci 이름의 대괄호 안에서 가져온다. 제조사만 보고 정하지 않는다."""
    assert mw._short_dev(name, label) == short


def test_build_names_uses_nvidia_smi_for_gpus_and_lspci_for_the_rest(monkeypatch):
    class Result:
        stdout = "00000000:31:00.0, NVIDIA A100-PCIE-40GB\n"

    monkeypatch.setattr(mw.subprocess, "run", lambda *a, **k: Result())
    paths = [dict(bdf="0000:31:00.0", label="GPU/VGA", name="NVIDIA Corporation Device 20f1 (rev a1)"),
             dict(bdf="0000:17:00.0", label="NIC",
                  name="Mellanox Technologies MT28908 Family [ConnectX-6]"),
             dict(bdf="0000:98:00.0", label="NVMe",
                  name="Samsung Electronics Co Ltd NVMe SSD Controller SM981/PM981/PM983")]
    assert mw.build_names(paths) == {"31:00.0": "A100", "17:00.0": "ConnectX-6", "98:00.0": "NVMe"}
