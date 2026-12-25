"""The driver: --status, dead and crashed drivers, restarts, usage limits (weekly and 5-hour), the
quiet checks, the push and its retries, the morning listing not yet announced."""
import time  # noqa: E401
from common import *  # noqa: F401,F403

os.environ["MAPHUB_LOG"] = "brief"
driver_state()
real = {k: getattr(driver, k) for k in ("now", "sleep_until", "running", "waiting_commits",
                                        "code_version", "changed_tables", "morning_due", "listing_done", "note_line")}
slept = []
driver.sleep_until = lambda when, doing, cap=True, morning=True: slept.append((when, doing, cap))
driver.signal.signal = lambda *a: None
driver.code_version, driver.changed_tables = (lambda: ""), (lambda: [])
def interrupt():
    raise KeyboardInterrupt
def at(y, mo, d, h, mi):
    return dt.datetime(y, mo, d, h, mi, tzinfo=E)
def fixed_now(t):
    driver.now = lambda: t

# The logs: one file a month, and the files of the time of one a day joined into their months' files, once
driver.LOGS.mkdir()
for name, text in (("mh-2026-10-31.log", "a\n"), ("mh-2026-11-02.log", "b\n"), ("mh-2026-11-19.log", "c\n"), ("other.log", "x\n")):
    (driver.LOGS / name).write_text(text)
fixed_now(at(2026, 11, 20, 8, 0))
driver._joined = False
driver.log("d")
ok(sorted(p.name for p in driver.LOGS.iterdir()) == ["mh-2026-10.log", "mh-2026-11.log", "other.log"]
   and (driver.LOGS / "mh-2026-10.log").read_text() == "a\n"
   and (driver.LOGS / "mh-2026-11.log").read_text() == "b\nc\n[Fri Nov 20 08:00 ET] d\n"
   and driver.log_path().name == "mh-2026-11.log", "logs: one file a month, the daily files joined in their days' order")
(driver.LOGS / "mh-2026-11-21.log").write_text("late\n")
driver.log("e")
ok((driver.LOGS / "mh-2026-11-21.log").exists() and (driver.LOGS / "mh-2026-11.log").read_text().endswith("] d\n[Fri Nov 20 08:00 ET] e\n"),
   "logs: joined once per process, not at every line")
for p in driver.LOGS.iterdir():
    p.unlink()
driver.now = real["now"]

# --status on a mocked state (the approved four lines)
driver.running, driver.waiting_commits = (lambda: True), (lambda: 3)
real_index = dtab.index_dates
dtab.index_dates = lambda tables: {"1992-04-01": [], "2002-11-21": [], "2026-11-19": []}
driver.write_state(driver.STATUS, {"pid": 99, "started": "2026-11-19T06:47:00-05:00", "doing": "backfilling (mh -bb)",
                                   "since": "2026-11-19T06:47:10-05:00", "until": None, "at": "2002-11-21"})
driver.write_state(driver.STATE / "pushed.json", {"when": "2026-11-19T02:55:22-05:00"})
driver.write_state(driver.LIMIT, {"kind": "weekly", "until": "2026-11-22T13:00-05:00", "ended": "2026-11-22T13:03:00-05:00"})
driver.write_state(driver.PROBLEM, {"when": "2026-11-19T06:35:37-05:00", "what": "tables/ has uncommitted changes (a)",
                                    "past": "tables/ had uncommitted changes (a)", "cleared": "2026-11-19T06:47:00-05:00"})
_, out, _ = captured(driver.report)
ok(out.splitlines()[:4] == ["Driver: running since Thu Nov 19 06:47 ET; backfilling (at 2002-11-21)",
                            "Tables: 1992-04-01 to 2026-11-19, 3 listings; last push Thu Nov 19 02:55 ET",
                            "Limit: none (the last, weekly, ended Sun Nov 22 13:03 ET)",
                            "Last problem: Thu Nov 19 06:35 ET, tables/ had uncommitted changes (a) (cleared 06:47)"], "--status")
driver.write_state(driver.LIMIT, {"kind": "weekly", "until": "2026-11-20T13:00-05:00"})
ok(driver.limit_line().startswith("none known (the last, weekly, was to reset Fri Nov 20 13:00 ET"), "a past limit is not current")
dtab.index_dates = real_index
driver.LIMIT.unlink()

# A dead driver: one line at the next start; a stale pid file naming this pid; a restart by the variable
driver.running = lambda: False
driver.write_state(driver.STATUS, {"pid": 4242424, "started": "x", "doing": "backfilling (mh -bb)", "since": "2026-11-20T08:22:05-05:00"})
_, out, _ = captured(driver.report)
ok(out.startswith("Driver: not running; it ended without stopping (pid 4242424, backfilling since Fri Nov 20 08:22 ET)"), "--status: dead")
driver.morning_due = interrupt
driver.PID.write_text(f"{os.getpid()}\n")
driver.running = lambda: True  # the stale file names this very process
code, out, _ = captured(driver.drive)
log = logtext()
ok(code == 0 and "already running" not in out and "Driver started" in log, "a stale pid file naming this pid")
ok(log.count("The previous driver (pid 4242424, backfilling since Fri Nov 20 08:22 ET) ended without stopping") == 1
   and "ended without stopping" in json.loads(driver.PROBLEM.read_text())["what"], "dead driver: one line, last problem")
driver.running = lambda: False
captured(driver.drive)
ok(logtext().count("ended without stopping") == 1, "dead driver: not repeated")
driver.log_path().unlink(missing_ok=True)
driver.write_state(driver.STATUS, {"pid": 4242424, "started": "2026-11-26T08:00:00-05:00", "doing": "restarting with new code", "since": "x"})
os.environ[driver.RESTART] = str(os.getpid())
captured(driver.drive)
ok("Driver started" not in logtext() and "ended without" not in logtext() and driver.STARTED == "2026-11-26T08:00:00-05:00"
   and driver.RESTART not in os.environ, "restart: by the variable, start time kept")

# A crash: traceback logged, last problem, --status; a crash inside run() ends the child
driver.log_path().unlink(missing_ok=True)
driver.morning_due = lambda: {}["boom"]
code, _, _ = captured(driver.drive)
log = logtext()
ok(code == 1 and "Driver crashed: KeyError: 'boom'" in log and "Traceback" in log and "Driver stopped" not in log, "crash logged")
_, out, _ = captured(driver.report)
ok(out.startswith("Driver: not running; it crashed: KeyError: 'boom'") and "crashed" in json.loads(driver.PROBLEM.read_text())["what"], "crash shown")
fake_runner("import os, time\nprint(os.getpid(), flush=True)\ntime.sleep(120)\n")
def boom(text, **k):
    raise RuntimeError("boom")
driver.note_line = boom
t0 = time.time()
try:
    driver.run("-bb")
except RuntimeError:
    pass
child = int(logtext().strip().splitlines()[-1].split()[-1])
ok(not Path(f"/proc/{child}").exists() and time.time() - t0 < 30, "a crash in run() ends the child")
driver.note_line = real["note_line"]
driver.log_path().unlink(missing_ok=True)

# Usage limits, by the four rules (R1-R4 in driver.py); the clock fixed at Tue Nov 24 10:04 ET
fixed_now(at(2026, 11, 24, 10, 4))
driver.LIMIT.unlink(missing_ok=True); driver.log_path().unlink(missing_ok=True); slept.clear()
W = "  attempt 1 failed: You've hit your weekly limit · resets {} (America/New_York)"
H = "  attempt 1 failed: You've hit your limit · resets {} (America/New_York)"
stopped = "Stopped partway through 2003-05-09; the next run finishes it."
# R3: the nearest occurrence, never rolled ahead
ok(driver.reset_time(W.format("10am")) == at(2026, 11, 24, 10, 0) and driver.reset_time(W.format("Nov 24, 10am")) == at(2026, 11, 24, 10, 0)
   and driver.reset_time(W.format("Tue 10am")) == at(2026, 11, 24, 10, 0) and driver.reset_time(H.format("8am")) == at(2026, 11, 24, 8, 0)
   and driver.reset_time(W.format("Sun 1pm")) == at(2026, 11, 29, 13, 0) and driver.reset_time(W.format("Mon 1pm")) == at(2026, 11, 30, 13, 0) and driver.reset_time(W.format("Nov 29, 1pm")) == at(2026, 11, 29, 13, 0),
   "R3: resets read as the nearest occurrence")
fixed_now(at(2026, 11, 24, 23, 0))
ok(driver.reset_time(H.format("1am")) == at(2026, 11, 25, 1, 0), "R3: a time after midnight is tomorrow's")
fixed_now(at(2026, 11, 24, 10, 4))
# R1: the kind by its words, or a reset far away
ok(driver.reported_limit(W.format("1pm"))[0] == "weekly" and driver.reported_limit(H.format("1pm"))[0] == "5-hour"
   and driver.reported_limit(H.format("Nov 29, 1pm"))[0] == "weekly" and driver.reported_limit("no limit here") is None, "R1: the kind")
# a weekly limit: said once (R4), a quiet check, a second reset said, sleeps at most WAKE
driver.after_stop(0, W.format("Nov 29, 1pm") + "\n" + stopped, "backfilling")
driver.after_stop(0, W.format("Nov 29, 1pm") + "\n" + stopped, "backfilling")
ok(logtext().count("Weekly limit reached in 2003-05-09 (its scores so far are saved). No scoring until Sun Nov 29 13:00 ET; "
                   "the morning listings wait too. To use another seat: mh --stop, sign in, mh -d.") == 1
   and slept[-1][0] == at(2026, 11, 24, 12, 34), "R4: weekly said once; the sleep at most WAKE")
before = logtext()
fake_runner(printing([B + "Backfilling from 2003-05-09", F + W.format("Nov 29, 1pm"), F + stopped]))
driver.run("-bb")
ok(logtext() == before, "R2: a quiet check logs nothing")
changed = dtab.MODEL_CHANGED + "claude-opus-5-6 to claude-opus-5-7 (the latest opus, via claude-code)"
fake_runner(printing([B + "Backfilling from 2003-05-09", changed, F + W.format("Nov 29, 1pm"), F + stopped]))
driver.run("-bb")
new = logtext()[len(before):].splitlines()
ok(len(new) == 1 and new[0].endswith(changed), f"R2: a quiet check keeps the one line on a change of model, which is said once: {new}")
before = logtext()
driver.after_stop(0, W.format("Nov 30, 9am"), "backfilling")
ok(logtext().count("Weekly limit reached") == 2 and "No scoring until Mon Nov 30 09:00 ET" in logtext(), "R4: a new reset is said")
# R2: no request, no end (a holiday's empty table, a push)
for lines in (["Committed locally: Table for 2026-11-26 (via claude-code)"], ["Pushed: Tables for x (1 table)"]):
    fake_runner(printing([B + "Backfilling from 2003-05-09", *lines]))
    before = logtext(); driver.run("-bb")
    ok("Weekly limit over" not in logtext()[len(before):] and driver.weekly_limit(), f"R2: {lines[0][:20]}… does not end it")
driver.HOLD_LIMIT = dt.timedelta(0)
fake_runner(printing([B + "Backfilling from 2003-05-09", "Warning: slow harvest"]))
before = logtext(); driver.run("-bb")
ok("slow harvest" in logtext()[len(before):] and "Weekly limit over" not in logtext() and driver.weekly_limit(), "a long quiet check logged, the limit kept")
driver.HOLD_LIMIT = dt.timedelta(minutes=20)
fake_runner(printing([B + "Backfilling from 2003-05-09", F + "  outline request: 30 papers x 5 participants, 20 s"]))
before = logtext(); driver.run("-bb")
new = logtext()[len(before):].splitlines()
ok(new[0].endswith("] Scoring again before the weekly limit's reset (Mon Nov 30 09:00 ET): another seat, or the limit lifted early")
   and new[1].endswith("] Backfilling from 2003-05-09") and not driver.weekly_limit(),
   f"R2: a scoring request before the reset ends it (another seat), a line of its own, first: {new[0][-60:]}")
ok(driver.limit_line() == "none in force (the last, weekly, until Mon Nov 30 09:00 ET; scoring again from Tue Nov 24 10:04 ET)",
   f"--status after scoring again before the reset: {driver.limit_line()}")
driver.write_state(driver.LIMIT, {"kind": "weekly", "until": "2026-11-24T09:00-05:00"})
fake_runner(printing([B + "Backfilling from 2003-05-09", "Committed locally: Table for 2026-11-26 (via claude-code)"]))
before = logtext(); driver.run("-bb")
ok(logtext()[len(before):].splitlines()[0].endswith("] Weekly limit over") and not driver.weekly_limit(), "R2: after its reset, a run with no limit ends it")
# R3: the weekly limit's reset just past, still limited: quiet, RETRY; never 5-hour, never rolled
driver.write_state(driver.LIMIT, {"kind": "weekly", "until": "2026-11-24T10:00-05:00"})
driver.log_path().unlink(missing_ok=True); slept.clear()
driver.after_stop(0, W.format("10am"), "backfilling")
ok(not driver.log_path().exists() and driver.weekly_limit()["until"] == "2026-11-24T10:00-05:00" and slept[-1][0] == at(2026, 11, 24, 10, 34),
   "R3: a weekly reset just past: quiet, RETRY")
# the 5-hour limit: sleeps to its reset; the same reset again after it: RETRY, said once; ends with a run that meets none
driver.LIMIT.unlink(); slept.clear()
driver.after_stop(0, H.format("1pm"), "backfilling")
ok("Usage limit reached; scoring resumes at 13:03 ET." in logtext() and slept[-1][0] == at(2026, 11, 24, 13, 3)
   and json.loads(driver.LIMIT.read_text())["kind"] == "5-hour", "5-hour: sleeps to its reset")
fixed_now(at(2026, 11, 24, 13, 4))
driver.after_stop(0, H.format("1pm"), "backfilling")
ok(logtext().count("Usage limit reached") == 1 and slept[-1][0] == at(2026, 11, 24, 13, 34)
   and json.loads(driver.LIMIT.read_text())["until"] == "2026-11-24T13:00-05:00", "R3, R4: the same reset after it: RETRY, said once, not rolled")
driver.note_limit("Committed locally: x")
ok(json.loads(driver.LIMIT.read_text()).get("ended"), "5-hour: ends with a run that meets no limit")
# the weekday by the display zone's date
os.environ["MAPHUB_TIMEZONE"] = "Asia/Tokyo"
fixed_now(at(2026, 11, 26, 23, 0)); driver.LIMIT.unlink()
driver.after_stop(2, "You've hit your limit · resets 3pm (Asia/Tokyo)", "backfilling")
ok(logtext().rstrip().endswith("scoring resumes at 15:03 JST."), "weekday by the display zone's date")
os.environ.pop("MAPHUB_TIMEZONE")
driver.now = real["now"]
driver.LIMIT.unlink(missing_ok=True)
driver.log_path().unlink(missing_ok=True)

# The push: a failure said once, tried again quietly at most every RETRY, "works again"
driver.waiting_commits = lambda: 2
fake_runner("import sys\nprint('Error: git push -q: fatal: no sign-in', file=sys.stderr)\nsys.exit(1)\n")
driver.push()
driver._last_push_try = None
driver.listing_done = lambda day: True
ok(driver.push_due(), "a failed push is due again")
driver.push(retrying=True)
log = logtext()
ok(log.count("The push failed") == 1 and log.count("Error: git push") == 1 and "the push failed" in json.loads(driver.PROBLEM.read_text())["what"],
   "a lasting failure said once")
ok(not driver.push_due(), "not again before RETRY")
fake_runner("import sys\nprint('Error: rejected (non-fast-forward)', file=sys.stderr)\nsys.exit(1)\n")
driver.push(retrying=True)
ok("Error: rejected (non-fast-forward)" in logtext() and logtext().count("The push failed") == 2, "a new error is said")
driver.waiting_commits = lambda: 0
fake_runner(printing(["Pushed: Tables for Oct 1–2, 2026 (via claude-code) (2 tables)"]))
driver.push(retrying=True)
ok("] Pushed: Tables for Oct 1–2" in logtext() and "The push works again" in logtext() and not driver.PUSH_DUE.exists()
   and json.loads(driver.PROBLEM.read_text()).get("cleared"), "the push works again")
# the drive loop: a failed push does not stop the backfills
driver.waiting_commits = lambda: 2
fake_runner("import sys\nprint('Error: git push -q: fatal: no sign-in', file=sys.stderr)\nsys.exit(1)\n")
driver.push(); driver._last_push_try = None
runs = []
real_run, real_push = driver.run, driver.push
def counting_run(*args, **k):
    runs.append(args)
    if args == ("-bb",):
        driver.STOP.touch()
        return 0, ""
    return real_run(*args, **k)
driver.run = counting_run
driver.morning_due = lambda: False
captured(driver.drive)
ok(runs == [("-p", "-y"), ("-bb",)], f"push retried, then the backfill: {runs}")
driver.run = real_run

# The morning listing not yet announced: said once a morning
driver.log_path().unlink(missing_ok=True)
driver.not_announced(); driver.not_announced()
ok(logtext().count("arXiv has not announced today's listing yet") == 1, "not announced: once")
# A by-hand push meanwhile: no "works again" without a Pushed line
driver.log_path().unlink(missing_ok=True)
driver.write_state(driver.PUSH_DUE, {"error": "x"}); driver.waiting_commits = lambda: 0
fake_runner(printing(["Nothing to push."]))
driver.push(retrying=True)
ok("works again" not in logtext() and "pushed meanwhile (by hand?)" in logtext() and not driver.PUSH_DUE.exists(), "no 'works again' after a push by hand")
# A failed push due: a backfill under way is asked to stop after its listing
driver.write_state(driver.PUSH_DUE, {"error": "x"}); driver._last_push_try = None
driver.listing_done = lambda day: True
fake_runner(printing([B + "Backfilling from 2003-05-09", F + "Backfilling 2003-05-09"]) + "import os, time\ntime.sleep(0.2)\n"
            f"print('yield' if os.path.exists({str(driver.YIELD)!r}) else 'no yield', flush=True)\n")
code, output = driver.run("-bb", watch_morning=True)
ok("\nyield" in output, "a push due makes the backfill yield")
# The survey complete: said once a day, no backfill rerun until the next morning; a push due tried meanwhile
driver.log_path().unlink(missing_ok=True)
runs.clear(); pushes = []
driver.morning_due = lambda: False
def survey_run(*args, **k):
    runs.append(args)
    return 3, ""
driver.run = survey_run
driver.push = lambda retrying=False: pushes.append(retrying) or (0, "")
sleeps = 0
def sleeping(when, doing, cap=True, morning=True):
    global sleeps
    sleeps += 1
    slept.append((when, doing, cap))
    if sleeps >= 4:
        driver.STOP.touch()
driver.sleep_until = sleeping
driver._last_push_try = None
fixed_now(at(2026, 11, 24, 15, 0))  # a Tuesday
driver.write_state(driver.PUSH_DUE, {"error": "x"})
real_due = driver.push_due
driver.push_due = lambda safe=False: driver.PUSH_DUE.exists()
captured(driver.drive)
ok(runs == [("-bb",)] and logtext().count("Legacy survey complete") == 1 and len(pushes) >= 3 and slept[-1][0] == at(2026, 11, 24, 15, 30),
   f"survey complete: one -bb, said once, the push every RETRY ({runs}, {len(pushes)} pushes)")
driver.PUSH_DUE.unlink(); driver.STOP.unlink(missing_ok=True); runs.clear(); sleeps = 0; slept.clear()
fixed_now(at(2026, 11, 28, 15, 0))  # a Saturday
driver.push_due = lambda safe=False: False
captured(driver.drive)
ok(runs == [("-bb",)] and slept[-1][0] == at(2026, 11, 30, 2, 0), "survey complete on a weekend: sleeps to Monday's listing")
driver.run, driver.push_due, driver.now = real_run, real_due, real["now"]
driver.push = real_push
driver.sleep_until = lambda when, doing, cap=True, morning=True: slept.append((when, doing, cap))
driver.STOP.unlink(missing_ok=True)
# mh --stop with no driver leaves no flag
driver.running = lambda: False
driver.STOP.touch()
_, out, _ = captured(driver.flag, driver.STOP, "x")
ok(not driver.STOP.exists() and "not running" in out, "mh --stop with no driver: no flag left")
# Uncommitted tables: the likely cause and the recovery, in the log and --status
driver.log_path().unlink(missing_ok=True)
calls = iter([["tables/index.json"], []])
driver.changed_tables = lambda: next(calls, [])
driver.wait_for_maintainer(["tables/index.json"])
ok("git checkout -- tables" in logtext() and "run cut off" in logtext(), "waiting: names the cause and the recovery")
ok("git checkout -- tables" in json.loads(driver.STATUS.read_text())["doing"], "--status names the recovery while waiting")
done()
