#!/bin/bash
cd "$(dirname "$0")"
./.venv/bin/python -u gmail_inbox_agent.py "$@"
