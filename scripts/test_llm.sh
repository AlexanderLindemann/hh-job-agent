#!/bin/bash
cd "$(dirname "$0")/.."
./.venv/bin/python core/check_llm_status.py
