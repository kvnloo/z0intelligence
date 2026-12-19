#!/bin/bash
# --approved-by "Kevin 2026-12-13 12:04 CST Inkling 2 + Full Octave + Voltron Synergy ($75 cap)"
set -euo pipefail
exec z0int train fleet sweep --zone "$1" --count 2 --id "$2" --state-dir "$3" --prereg "$4" --sha "$5" --execute
