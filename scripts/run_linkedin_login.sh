#!/bin/bash
cd "$(dirname "$0")/.."
./.venv/bin/python -u auth/linkedin_login.py
