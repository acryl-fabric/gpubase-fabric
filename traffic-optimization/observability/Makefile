# Copyright 2026 ACRYL Inc. and the JONATHAN GPUBASE Fabric contributors
# SPDX-License-Identifier: MPL-2.0
#
# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

# Node-local tools, not a deployable service: no image or chart targets.
# Contract: build and test must succeed on a GitHub-hosted ubuntu-latest runner
# (no GPU, RDMA NIC or perf uncore access), so tests use fake sysfs and tool output.

COMPONENT := observability

PYTHON ?= python3
VENV   := .venv
PY     := $(VENV)/bin/python
STAMP  := $(VENV)/.installed

.PHONY: build test clean

$(STAMP): pyproject.toml
	$(PYTHON) -m venv $(VENV)
	$(PY) -m pip install -q --upgrade pip
	$(PY) -m pip install -q -e '.[test]'
	@touch $(STAMP)

build: $(STAMP)
	$(PY) -m compileall -q src
	@for s in scripts/*.sh; do bash -n "$$s" || exit 1; done

test: $(STAMP)
	$(PY) -m pytest -q tests

clean:
	rm -rf $(VENV) build dist src/*.egg-info
