#!/bin/bash
cd "$(dirname "$0")"
./.venv/bin/python -u linkedin_agent.py "$@"
