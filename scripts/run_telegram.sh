#!/bin/bash
cd "$(dirname "$0")/.."
./.venv/bin/python -u agents/telegram_job_agent.py
