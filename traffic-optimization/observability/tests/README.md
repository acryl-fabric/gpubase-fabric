# tests

pytest tests for `observability`. `make test` creates `.venv`, installs the package with
`.[test]`, and runs `pytest tests`.

The tests must pass on a GitHub-hosted `ubuntu-latest` runner, which has no GPU, RDMA NIC
or perf uncore access. They replace sysfs with a fake tree under `tmp_path` and replace
`perf`, `lspci`, `ethtool`, `nvidia-smi` and `dcgmi` output with recorded text.

`examples/` holds three synthetic run folders (normal, partial, idle) made by
`examples/make_examples.py` from the fake host and a fake clock. `test_examples.py`
checks them against `docs/FORMATS.md`; regenerate them when the format changes.
