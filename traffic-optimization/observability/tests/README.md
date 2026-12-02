# tests

pytest tests for `observability`. `make test` creates `.venv`, installs the package with
`.[test]`, and runs `pytest tests`.

The tests must pass on a GitHub-hosted `ubuntu-latest` runner, which has no GPU, RDMA NIC
or perf uncore access. They replace sysfs with a fake tree under `tmp_path` and replace
`perf`, `lspci`, `ethtool`, `nvidia-smi` and `dcgmi` output with recorded text.
