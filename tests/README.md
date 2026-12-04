# Tests

Checks of the scorer's and the driver's handling of unattended runs: the log lines, failures, usage limits, git, and runs of several listings. Apart from `t6_live.py`, they need no Claude Code, no API key, and no network: Each test runs on fake scorers and fake repositories in a scratch folder of its own (under `$TMPDIR`), and changes nothing in the checkout.

- **All of them:** `bash tests/run_all.sh`, which prints only the checks that fail (and each file's last line, "all passed" or how many failed).
- **One file:** `python3 tests/t3_driver.py`, which prints every check.
- **Another checkout:** `MAPHUB_REPO=/path/to/maphub python3 tests/t1_format.py` tests that checkout's `scorer/` instead of this one's.

The files:

- `t1_format.py`: the log lines, brief and full;
- `t2_scorer.py`: the scorer's failure handling;
- `t3_driver.py`: the driver (usage limits, listings set aside, warnings);
- `t4_git.py`: the git lock, commits, folds, and pushes;
- `t5_runs.py`: runs of several listings: missed days, the weekly check against arXiv, missed papers, backfill runs of up to 200 papers, and their commit messages;
- `t6_live.py`: the scorer's queries to DataCite and arXiv, against the live services, for old-style and new-style IDs; it needs the network, takes about ten seconds, and is run by hand (not by `run_all.sh`), before a change to such a query is committed (DEVELOPMENT.md, Daily table);
- `common.py`: the setup they share.

They were written in Nov–Dec 2026, for the logs, failure handling, runs of several listings, and the live queries; the scorer needs its Python packages (`scorer/requirements.txt`).
