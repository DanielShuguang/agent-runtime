#!/usr/bin/env bash
# 在 WSL 里准备一个最小 Python 环境，用来托管 Restate endpoint。
# 只装运行所需：python3 / venv / restate-sdk / uvicorn。
set -euo pipefail

export DEBIAN_FRONTEND=noninteractive
apt-get update -qq
apt-get install -y -qq python3 python3-venv python3-pip

if [ ! -x /root/arv2-venv/bin/python ]; then
  python3 -m venv /root/arv2-venv
fi
/root/arv2-venv/bin/pip install -q --upgrade pip
/root/arv2-venv/bin/pip install -q "restate-sdk==1.6.0" uvicorn

python3 --version
/root/arv2-venv/bin/python -c "import restate, uvicorn; print('uvicorn', uvicorn.__version__)"
