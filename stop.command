#!/bin/bash
set -e
cd "$(dirname "$0")"
"${ATLAS_PYTHON:-.venv/bin/python}" manage.py --config paper-cluster.json stop
