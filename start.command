#!/bin/bash
set -e
cd "$(dirname "$0")"
atlas_python="${ATLAS_PYTHON:-.venv/bin/python}"
if [[ ! -x "$atlas_python" ]]; then
  printf '%s\n' '请先按 README 创建 .venv 并安装 requirements.txt。'
  exit 1
fi
"$atlas_python" manage.py --config config/paper-cluster.json start
open 'http://127.0.0.1:8310/'
