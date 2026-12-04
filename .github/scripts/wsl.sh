#!/usr/bin/env bash
set -euo pipefail
apt-get update -qq
apt-get install -y -qq python3 python3-venv git curl ca-certificates
mkdir -p /tmp/talaria-ci
cp -a "$1/." /tmp/talaria-ci/
cd /tmp/talaria-ci
# Pin the bootstrap tool; project dependencies still observe the seven-day cooldown.
curl -fsSL https://astral.sh/uv/0.13.10/install.sh -o /tmp/install-uv.sh
sh /tmp/install-uv.sh
export PATH="/root/.local/bin:$PATH"
# As install.sh does for root: the launcher's unprivileged process must reach the
# interpreter, and root's home is private.
export UV_PYTHON_INSTALL_DIR=/opt/talaria-python
(umask 022; uv python install 3.12.16)
uv sync --locked --python 3.12.16
TALARIA_TEST_WORKERS=2 uv run --locked python contrib/check.py platform
