#!/bin/bash
cd "$(dirname "$0")/.."
./.venv/bin/python -u agents/linkedin_agent.py "$@"
