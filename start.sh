#!/bin/sh
# FinPulse Agent Platform - macOS / Linux
cd "$(dirname "$0")" && exec python3 server.py --open "$@"
