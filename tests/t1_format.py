"""Times, log modes, the output splitter, by-hand runs, exit codes, --meta-only dates, the brief lines."""
from common import *  # noqa: F401,F403

# Times in the display zone (review: US names only for US zones)
t = dt.datetime(2026, 11, 19, 7, 53, tzinfo=dt.timezone.utc)
os.environ.pop("MAPHUB_TIMEZONE", None)
ok(dtab.shown(t) == "Thu Nov 19 02:53 ET", "default zone")
for zone, want in (("Europe/Berlin", "Thu Nov 19 08:53 CET"), ("America/Los_Angeles", "Wed Nov 18 23:53 PT"),
                   ("America/Chicago", "Thu Nov 19 01:53 CT"), ("America/Phoenix", "Thu Nov 19 00:53 MT"),
                   ("US/Pacific", "Wed Nov 18 23:53 PT"), ("Asia/Shanghai", "Thu Nov 19 15:53 CST"),
                   ("America/Havana", "Thu Nov 19 02:53 CST"), ("Not/AZone", "Thu Nov 19 02:53 ET")):
    os.environ["MAPHUB_TIMEZONE"] = zone
    ok(dtab.shown(t) == want, f"{zone}: {dtab.shown(t)}")
os.environ["MAPHUB_TIMEZONE"] = "America/New_York"
ok(dtab.shown(dt.datetime(2026, 7, 5, 12, tzinfo=dt.timezone.utc)) == "Sun Jul 5 08:00 ET", "summer, one-digit day")
ok(dtab.shown(t, day=False) == "02:53 ET", "time only")
os.environ.pop("MAPHUB_TIMEZONE")

# Log modes through driver.run with a fake run
driver_state()
sample = [B + "Morning run", F + "Finishing 2002-11-22, left unfinished (backfill)",
          F + "  25222 chunk 1: 3 scores, 3 s, tokens in 2 + cache write 1 + cache read 0, out 72",
          B + "  2002-11-22 (left over from the backfill): 27 papers scored, committed",
          "Warning: something to see", F + "Left for the driver to push."]
fake_runner(printing(sample))
os.environ["MAPHUB_LOG"] = "off"
driver.run("-l")
driver.log("Driver started (pid 1)")
ok(not driver.LOGS.exists() or not any(driver.LOGS.iterdir()), "off: no log file")
ok(json.loads(driver.PROBLEM.read_text())["what"] == "Warning: something to see", "off: last problem kept")
os.environ["MAPHUB_LOG"] = "brief"
driver.run("-l")
brief = logtext(); driver.log_path().unlink()
ok("] Morning run\n  2002-11-22 (left over" in brief and "chunk 1" not in brief and "$ mh" not in brief
   and "] Warning: something to see" in brief and "Left for the driver" not in brief, "brief log")
os.environ["MAPHUB_LOG"] = "full"
driver.run("-l")
full = logtext(); driver.log_path().unlink()
ok("$ mh -l" in full and "chunk 1" in full and "Morning run" not in full and "exit 0 (done)" in full
   and "Left for the driver to push." in full, "full log")

# The splitter: marks are not str.splitlines breaks; terminal gets full detail; a question's line is cut
ok(len((B + "a\n" + F + "b\n").splitlines()) == 2, "marks do not split lines")
split = dtab.OutputSplitter("brief")
text = "".join(l + "\n" for l in sample)
shown1, lines1 = split.feed(text[:50])
shown2, lines2 = split.feed(text[50:] + "Commit and push? [Y/n] ")
shown, lines = shown1 + shown2, lines1 + lines2 + split.cut() + split.feed("Pushed: x\n")[1]
ok(B not in shown and F not in shown and "Morning run" not in shown and "chunk 1" in shown, "splitter: terminal")
ok(lines[-2:] == ["Commit and push? [Y/n] ", "Pushed: x"], f"splitter: the question's line ends: {lines[-2:]}")

# A run by hand in each mode (the question and commit message stay out of the brief log)
fake = TMP / "byhand.py"
fake.write_text("import sys, time\nprint('\\x01Backfilling from 2005-06-01', flush=True)\n"
                "print('\\x02--- commit message ---', file=sys.stderr, flush=True)\n"
                "sys.stdout.write('\\x02Commit and push? [Y/n] '); sys.stdout.flush(); time.sleep(1.2)\n"
                "print('Pushed: Tables for x (2 tables)', flush=True)\nprint('Error: boom', file=sys.stderr, flush=True)\nsys.exit(1)\n")
lr.__dict__["__file__"] = str(fake)
for mode in ("brief", "full", "off"):
    os.environ["MAPHUB_LOG"] = mode
    code, term, _ = captured(lr.logged_by_hand, ["-p"])
    log = logtext()
    if driver.log_path().exists():
        driver.log_path().unlink()
    ok(code == 1 and B not in term and F not in term and "Commit and push? [Y/n] Pushed" in term, f"{mode}: terminal")
    if mode == "brief":
        ok("] mh -p (by hand)\n" in log and "commit message" not in log and "Commit and push" not in log
           and "] Pushed: Tables for x" in log and "(by hand): exit 1 (an error)" in log, f"brief by hand: {log!r}")
    elif mode == "full":
        ok("$ mh -p (by hand)" in log and "Commit and push? [Y/n] \nPushed:" in log and "exit 1 (an error) (by hand)" in log,
           f"full by hand: {log!r}")
    else:
        ok(log == "", "off by hand: no log")
ok("Error: boom" in json.loads(driver.PROBLEM.read_text())["what"], "by hand: the last problem kept")
os.environ["MAPHUB_LOG"] = "brief"

# Exit codes in words; --meta-only dates
ok(lr.exit_words(3) == "exit 3 (survey complete)" and lr.exit_words(-15) == "exit -15 (ended by a signal, SIGTERM)"
   and lr.exit_words(2) == "exit 2 (stopped partway)", "exit words")
real_index = dtab.index_dates
dtab.index_dates = lambda tables: {"2005-09-26": [], "2005-09-27": [], "2005-09-28": [], "2005-10-03": []}
(TMP / "d.txt").write_text("2005-10-03\n2005-09-26\n")
ok(dtab.meta_dates("2005-09-27..2005-09-28, @" + str(TMP / "d.txt"), TMP) ==
   [dt.date(2005, 9, 26), dt.date(2005, 9, 27), dt.date(2005, 9, 28), dt.date(2005, 10, 3)], "--meta-only list, range, file")
dtab.index_dates = real_index

# The brief lines: five each, then one per ten; str and date mixed; the morning listing its own line; lazy heading
os.environ["MAPHUB_LOGGED"] = "1"
def brief_lines(fn):
    _, out, _ = captured(fn)
    return [l[1:] for l in out.split("\n") if l]
def long_backfill():
    b = lr.Briefly(headed=False)
    b.heading("Backfilling from 2005-06-01")
    for i in range(17):
        b.listing(dt.date(2005, 6, 1) - dt.timedelta(days=i), {"papers": 10, "requests": 2})
    b.flush()
lines = brief_lines(long_backfill)
ok(len(lines) == 8 and lines[6].startswith("Backfilled 2005-05-27 to 2005-05-18: 10 listings, 100 papers")
   and lines[7].startswith("Backfilled 2005-05-17 to 2005-05-16: 2 listings"), "five lines, then one per ten")
def morning_with_leftovers():
    b = lr.Briefly(headed=False)
    b.heading("Morning run", lazy=True)
    for i in range(6):
        b.listing(dt.date(2002, 11, 22) - dt.timedelta(days=i), {"papers": 5}, " (left over from the backfill)")
    b.listing("2026-11-19", {"papers": 162}, own_line=True)
    b.flush()
lines = brief_lines(morning_with_leftovers)
ok(lines[0] == "Morning run" and lines[-1].startswith("  2026-11-19: 162 papers") and
   any(l.startswith("Backfilled 2002-11-17 to 2002-11-17") for l in lines), f"morning listing own line: {lines}")
def nothing_scored():
    b = lr.Briefly(headed=False)
    b.heading("Morning run", lazy=True)
    b.flush()
ok(brief_lines(nothing_scored) == [], "a morning run with no listing says nothing")
ok(lr.summary_text({"papers": 162, "requests": 9, "seconds": 85, "tokens": {"input": 20, "cache_write": 203600,
   "cache_read": 44774, "output": 9122}}) == "162 papers scored, committed (9 requests, 85 s; tokens in 20 + "
   "cache write 203,600 + cache read 44,774, out 9,122)", "summary text")
done()
