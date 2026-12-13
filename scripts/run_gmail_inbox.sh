#!/bin/bash
cd "$(dirname "$0")/.."
./.venv/bin/python -u agents/gmail_inbox_agent.py "$@"
