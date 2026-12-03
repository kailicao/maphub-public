"""The git side, in throwaway repositories: --meta-only's commits and guards, folding, a failed
push unfolded and retried, folds left unpushed, table counts, the work folder after a push."""
import argparse, shutil, time  # noqa: E401
from common import *  # noqa: F401,F403

os.environ["MAPHUB_LOG"] = "brief"
driver_state()

# --meta-only: refuses while the driver runs and on main; commits its files alone, in finally, leftovers too
repo = new_repo(TMP / "repo"); (repo / "tables").mkdir()
(repo / "tables" / "x.json").write_text("{}"); git(repo, "add", "."); git(repo, "commit", "-qm", "base")
(repo / "tables" / "x.json").write_text('{"x": 1}')  # an unrelated change that must stay out
(repo / "README").write_text("r"); git(repo, "add", "README")  # an unrelated staged file
real = {k: getattr(dtab, k) for k in ("ROOT", "index_dates", "write_meta")}
real_read = dtab.pq.read_table
dtab.ROOT = repo
driver.running = lambda: True
try:
    dtab.meta_only(argparse.Namespace(tables=repo / "tables", work=TMP), [dt.date(2005, 9, 27)]); ok(False, "no refusal")
except dtab.MapHubError as e:
    ok("the driver is running" in str(e), "refuses while the driver runs")
driver.running = lambda: False
dtab.index_dates = lambda t: {f"2005-09-{d}": ["0509"] for d in (26, 27, 28, 29, 30)}
dtab.pq.read_table = lambda p: type("T", (), {"column": lambda self, c: type("C", (), {"to_pylist": lambda self: ["0509727"]})()})()
def meta(day):
    return repo / "tables" / "2005-2007" / "0509" / f"2005-09-{day}.meta.json"
def writer(date):
    meta(date.day).parent.mkdir(parents=True, exist_ok=True)
    meta(date.day).write_text('{"a": {}}')
    return [meta(date.day)]
dtab.meta_searches = lambda tables, papers: {}  # the searches over several listings need the network (t2_scorer tests them)
def fake_write_meta(tables, date, ids, lookup, checked=None):
    if date.day == 28:
        raise dtab.MapHubError("arXiv API refused")
    return writer(date)
dtab.write_meta = fake_write_meta
cwd = os.getcwd(); os.chdir(repo)
args = argparse.Namespace(tables=Path("tables"), work=TMP / "work")  # relative --tables
try:
    captured(dtab.meta_only, args, [dt.date(2005, 9, 27), dt.date(2005, 9, 28)])
except dtab.MapHubError:
    pass
head = git(repo, "show", "--stat", "--format=%s", "HEAD")
ok(head.startswith("Metadata fallbacks for 2005-09-27") and "2005-09-27.meta.json" in head and "x.json" not in head
   and "README" not in head, "a later failure still commits what was written, alone (relative --tables)")
ok("A  README" in git(repo, "status", "--porcelain") and " M tables/x.json" in git(repo, "status", "--porcelain"), "unrelated changes untouched")
writer(dt.date(2005, 9, 29))  # left untracked by a run cut off
writer(dt.date(2005, 9, 30)); git(repo, "add", "-f", str(meta(30)))  # staged, the commit cut off
writer(dt.date(2005, 9, 26))  # a date not asked for: stays
dtab.write_meta = lambda *a: []
captured(dtab.meta_only, args, [dt.date(2005, 9, 29), dt.date(2005, 9, 30)])
head = git(repo, "show", "--stat", "--format=%s", "HEAD")
ok("2005-09-29.meta.json" in head and "2005-09-30.meta.json" in head and "2005-09-26" not in head, "leftovers, untracked and staged, committed")
os.chdir(cwd)
main = new_repo(TMP / "main", "main"); (main / ".gitignore").write_text("tables/\n")
dtab.ROOT = main
try:
    dtab.meta_only(argparse.Namespace(tables=main / "tables", work=TMP), [dt.date(2005, 9, 27)]); ok(False, "no refusal on main")
except dtab.MapHubError as e:
    ok("this is main" in str(e), "refuses on main")
for k, v in real.items():
    setattr(dtab, k, v)
dtab.pq.read_table = real_read

# combined(): metadata commits and an unpushed fold travel along; the subject names the fold's dates too
folded = ("Tables for Oct 1–2, Sep 30, 2026 (via claude-code)\n\nOct 1–2, 2026 (2 tables)\nCode: abc\nPortfolios: p\n"
          "Configuration: c\nColumns: a\nPapers: 20\n\n2026-09-30\nCode: abd\nPapers: 5")
table = "Table for 2026-10-05 (via claude-code)\n\nCode: abc\nPortfolios: p\nConfiguration: c\nColumns: a\nPapers: 3"
table2 = table.replace("2026-10-05", "2026-10-06")
metac = "Metadata fallbacks for 2005-09-27\n\n1 papers DataCite lacks"
text = lr.combined([folded, table, table2, metac])
ok(text.startswith("Tables for Oct 5–6, 2026, Oct 1–2, Sep 30, 2026 (via claude-code)\n") and "Metadata fallbacks for 2005-09-27" in text
   and "Oct 1–2, 2026 (2 tables)" in text, "combined(): fold's dates in the subject, several new tables")
text = lr.combined([folded, table])
ok(text.startswith("Tables for Oct 5, 2026, Oct 1–2, Sep 30, 2026 (via claude-code)\n\nTable for 2026-10-05") or
   text.startswith("Tables for Oct 5, Oct 1–2, Sep 30, 2026"), f"combined(): fold plus one table: {text.splitlines()[0]}")
ok(lr.table_count(folded) == 3 and lr.table_count(table) == 1 and lr.table_count(metac) == 0, "table counts")

# publish(): fold from the waiting commits' tree only; a failed push unfolds; the retry pushes; work folder kept
remote = TMP / "remote.git"
subprocess.run(["git", "init", "-q", "--bare", "-b", "tables", str(remote)], check=True)
work = new_repo(TMP / "work2")
(work / "tables").mkdir(); (work / "tables" / "index.json").write_text("{}\n")
git(work, "add", "-A"); git(work, "commit", "-qm", "init")
git(work, "remote", "add", "origin", str(remote)); git(work, "push", "-q", "-u", "origin", "tables")
lr.ROOT, lr.WORK, lr.TABLES = work, work / ".work", work / "tables"
lr.STATE = TMP / "lrstate"; lr.PUSHED = lr.STATE / "pushed.json"
(work / ".git" / "info" / "exclude").write_text(".work/\n")
def table_commit(date):
    (work / "tables" / f"{date}.txt").write_text(date)
    lr.WORK.mkdir(exist_ok=True)
    (lr.WORK / "commit-message.txt").write_text(f"Table for {date} (via claude-code)\n\nCode: abc\nPortfolios: p\n"
                                                "Configuration: c\nColumns: a\nPapers: 10\n")
    return lr.commit_locally()
for d in ("2026-10-01", "2026-10-02"):
    table_commit(d)
tip, tree = git(work, "rev-parse", "HEAD"), git(work, "rev-parse", "HEAD^{tree}")
(work / "other.py").write_text("x"); git(work, "add", "other.py")  # staged, unrelated
git(work, "remote", "set-url", "origin", str(remote) + "-gone")
try:
    captured(lr.publish, False); ok(False, "the push should fail")
except lr.RunError:
    pass
ok(git(work, "rev-parse", "HEAD") == tip and git(work, "rev-list", "--count", "@{upstream}..HEAD") == "2", "a failed push unfolds")
git(work, "remote", "set-url", "origin", str(remote))
table_commit("2026-09-30")
(lr.WORK / "2026-09-30").mkdir(); (lr.WORK / "2026-09-29").mkdir()  # one tabled, one unfinished
real_index = dtab.index_dates
dtab.index_dates = lambda t: {"2026-09-30": [], "2026-10-01": [], "2026-10-02": []}
_, out, _ = captured(lr.publish, False)
dtab.index_dates = real_index
ok(git(remote, "rev-parse", "tables") == git(work, "rev-parse", "HEAD") and "Pushed: Tables for Sep 30–Oct 2, 2026 (via claude-code) (3 tables)" in out,
   f"the retry pushes the three: {out.strip().splitlines()[-1]}")
ok(git(work, "rev-list", "--count", "HEAD", "^" + tip) == "1" and "other.py" not in git(work, "show", "--stat", "HEAD")
   and "A  other.py" in git(work, "status", "--porcelain"), "fold: the waiting commits' tree only, the staged file stays staged")
ok(not (lr.WORK / "2026-09-30").exists() and (lr.WORK / "2026-09-29").exists() and not (lr.WORK / "combined-message.txt").exists(),
   "after a push: tabled days removed, an unfinished day kept")
# a fold left unpushed by a crash: pushed with a later table, counted
for d in ("2026-10-05", "2026-10-06"):
    table_commit(d)
msgs = lr.pending()
lr.fold(lr.combined(msgs))  # as if the push after it never ran
table_commit("2026-10-07")
_, out, _ = captured(lr.publish, False)
ok("Pushed: Tables for Oct 7, Oct 5–6, 2026 (via claude-code) (3 tables)" in out or
   ("Pushed: Tables for Oct 7" in out and "(3 tables)" in out), f"a fold left unpushed goes out: {out.strip().splitlines()[-1]}")
# The git lock: a second holder waits for the first
import threading
lr.STATE.mkdir(parents=True, exist_ok=True)
order = []
def holder():
    with lr.git_lock():
        order.append("in other"); time.sleep(0.5); order.append("out other")
t = threading.Thread(target=holder); t.start(); time.sleep(0.1)
with lr.git_lock():
    order.append("in main")
t.join()
ok(order == ["in other", "out other", "in main"], f"git_lock serializes: {order}")
# clean_work leaves .work/ alone while tables/ has uncommitted changes; keeps a run's message
(lr.WORK / "2026-10-07").mkdir(exist_ok=True); (lr.WORK / "commit-message.txt").write_text("x")
(work / "tables" / "index.json").write_text('{"changed": 1}\n')
lr.clean_work()
ok((lr.WORK / "2026-10-07").exists(), "clean_work waits while tables/ is dirty")
git(work, "checkout", "--", "tables")
real_index = dtab.index_dates
dtab.index_dates = lambda t: {"2026-10-07": []}
lr.clean_work()
dtab.index_dates = real_index
ok(not (lr.WORK / "2026-10-07").exists() and (lr.WORK / "commit-message.txt").exists(), "clean_work keeps a run's commit message")
# a table committed between the question and the push is named in the pushed message
for d in ("2026-10-08", "2026-10-09"):
    table_commit(d)
real_pending = lr.pending
stale = real_pending()
table_commit("2026-10-12")  # committed after publish read the waiting commits, before it takes the lock
answers = iter([stale])
def pending_then_more():
    return next(answers, None) or real_pending()
lr.pending = pending_then_more
_, out, _ = captured(lr.publish, False)
lr.pending = real_pending
ok("A table was committed meanwhile" in out and "Pushed: Tables for Oct 8–9, Oct 12, 2026" in out.replace("Oct 12, Oct 8–9", "Oct 8–9, Oct 12")
   or ("A table was committed meanwhile" in out and "(3 tables)" in out), f"a commit meanwhile is taken along: {out.strip().splitlines()[-1]}")
# the driver's flags stop a backfill only in the driver's own runs
(lr.STATE / "stop").touch()
os.environ.pop("MAPHUB_UNATTENDED", None)
dates = iter([[dt.date(2005, 6, 3)], [dt.date(2005, 6, 2)], [dt.date(2005, 6, 1)]])
real_runs = lr.back_group, lr.prepare_run, lr.run_group, lr.commit_group
lr.back_group = lambda: next(dates)
lr.prepare_run = lambda days, daily, late=(): TMP / "run"
lr.run_group = lambda run: {"dates": {"2005-06-03": {"papers": 1, "empty": False}}, "papers": 1}
lr.commit_group = lambda run: "Table for x (via claude-code)"
lr.record_failure = lambda *a: False; lr.clear_failure = lambda d: None
lr.active_participants = lambda legacy=False: ["a"]
lr.PICKED_UP = True  # these checks are of the flags, not of the code pickup (t5_runs.py)
def by_hand():
    try:
        lr.backfill(False, lr.Briefly(headed=False))
    except StopIteration:
        return "all"
r, _, _ = captured(by_hand)
ok(r == "all", "a leftover stop flag does not stop a backfill by hand")
os.environ["MAPHUB_UNATTENDED"] = "1"
dates = iter([[dt.date(2005, 6, 3)], [dt.date(2005, 6, 2)]])
r, out, err = captured(by_hand)
ok(r is None and "the driver needs the seat" in out + err, "the driver's own run stops on the flag")
os.environ.pop("MAPHUB_UNATTENDED")
lr.back_group, lr.prepare_run, lr.run_group, lr.commit_group = real_runs
shutil.rmtree(TMP, ignore_errors=True)
done()
