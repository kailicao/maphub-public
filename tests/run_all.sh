#!/usr/bin/env bash
# Runs the log-review tests one at a time (each in its own scratch folder under $TMPDIR).
cd "$(dirname "$0")" && for t in t1_format t2_scorer t3_driver t4_git t5_runs; do timeout 300 python3 -u "$t.py" | grep -v '^PASS' ; done
