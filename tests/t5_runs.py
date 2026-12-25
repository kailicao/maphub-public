"""Runs of several listings: the scorer's group mode (papers by listing, papers left out, missed
papers, tables, messages, summary), mh's missed days, the weekly check against arXiv, backfill
runs of up to 200 papers, the commit message of a run, and mh --status's line."""
import types

import pyarrow.parquet as pq
from common import *  # noqa: F403  (it puts scorer/ on the path)
import driver as drv  # noqa: E402

os.environ["MAPHUB_LOGGED"] = "1"
G = TMP / "group"
tables, work = G / "tables", G / ".work"
EST = dtab.EASTERN


def paper(pid, listing=None):
    p = {"id": pid, "title": "t", "authors": ["a"], "abstract": "x", "primary": "astro-ph.CO"}
    return {**p, "listing": listing} if listing else p


def saved(date, ids):
    """A listing's papers, saved in the work dir as get_papers saves them."""
    d = work / date
    d.mkdir(parents=True, exist_ok=True)
    (d / "papers.json").write_text(json.dumps([paper(i) for i in ids]))


def rows(date, where=None):
    where = where or tables
    out = []
    for yymm in dtab.index_dates(where).get(date, []):
        t = pq.read_table(dtab.table_path(where, yymm, dt.date.fromisoformat(date)))
        out += [dtab.full_id(yymm, r) for r in t.column("id").to_pylist()]
    return sorted(out)


real = dtab.write_meta, dtab.publish_roster, dtab.portfolios_repo
dtab.write_meta = lambda *a, **k: []
dtab.publish_roster = lambda *a, **k: None
dtab.portfolios_repo = lambda p: (p, True)
args = types.SimpleNamespace(tables=tables, work=work, portfolios=G / "portfolios")

# The scorer's group mode: each listing's papers, the earlier listing keeping a shared paper,
# papers in a table left out, missed papers for a table that exists
dtab.write_tables(tables, dt.date(2026, 11, 26), [paper("2611.00001")], {"a": {"2611.00001": 5}})
saved("2026-11-27", ["2611.00001", "2611.00002"])  # 00001 is in Nov 26's table
saved("2026-11-30", ["2611.00002", "2611.00003"])  # 00002 goes to Nov 27, the listing written first
saved("2026-12-01", [])                             # nothing announced: an empty table
late = [paper("2611.00009", "2026-11-26"), paper("2611.00001", "2026-11-26")]  # the second is in a table
papers, plan = dtab.group_papers(args, {"dates": ["2026-11-30", "2026-11-27", "2026-12-01"], "daily": True, "late": late})
ok([f"{p['id']}@{p['listing']}" for p in papers] == ["2611.00002@2026-11-27", "2611.00003@2026-11-30", "2611.00009@2026-11-26"],
   f"the run's papers, each with its listing: {[p['id'] for p in papers]}")
ok(plan["2026-11-27"] == {"papers": 1, "skipped": 1, "announced": True, "add": False}
   and plan["2026-11-30"]["skipped"] == 1 and plan["2026-12-01"] == {"papers": 0, "skipped": 0, "announced": False, "add": False}
   and plan["2026-11-26"]["add"] and plan["2026-11-26"]["papers"] == 1, "the plan: papers left out, a missed paper's table exists")
cfg = {"effective": "2026-10-19", "model": "m", "effort": "low", "prompt": "v2", "threshold": 10}
scores = {"a": {"2611.00002": 12, "2611.00003": 3, "2611.00009": 40}}
coarse = {"2611.00002": {"a": 12}, "2611.00003": {"a": 3}, "2611.00009": {"a": 40}}
run = work / "run-2026-11-26-2026-12-01"
run.mkdir(parents=True)
os.environ["MAPHUB_SUMMARY"] = str(G / "summary.json")
captured(dtab.write_group, args, cfg, "claude-code", run, plan, papers, scores, coarse, False)
ok(rows("2026-11-27") == ["2611.00002"] and rows("2026-11-30") == ["2611.00003"] and rows("2026-12-01") == []
   and "2026-12-01" in dtab.index_dates(tables), "each paper in its own listing's table; an empty table for an empty listing")
ok(rows("2026-11-26") == ["2611.00001", "2611.00009"], "a missed paper is added to the table that exists, its rows kept")
ok(sorted(f.name for f in (run / "messages").iterdir()) == ["2026-11-27.txt", "2026-11-30.txt", "2026-12-01.txt"]
   and json.loads((run / "missed.json").read_text()) == {"2026-11-26": 1}, "a message per new table; the missed papers counted")
m27 = (run / "messages" / "2026-11-27.txt").read_text()
ok(m27.startswith("Table for 2026-11-27 (via claude-code)") and "Papers: 1 (1 already scored on another date, left out)" in m27
   and "Full portfolio (outline score 10 or more): a 1" in m27, "a table's message, with its own counts")
ok("No announcement" in (run / "messages" / "2026-12-01.txt").read_text(), "a listing arXiv did not announce says so")
summary = json.loads((G / "summary.json").read_text())
ok(summary["dates"] == {"2026-11-27": {"papers": 1, "empty": False}, "2026-11-30": {"papers": 1, "empty": False},
                        "2026-12-01": {"papers": 0, "empty": True}} and summary["missed"] == {"2026-11-26": 1}
   and summary["papers"] == 3, "the run's summary")
del os.environ["MAPHUB_SUMMARY"]
dtab.write_meta, dtab.publish_roster, dtab.portfolios_repo = real

# The scorer's main flow with --group, the requests faked: one run, each table its own papers
tables4, work4 = G / "tables4", G / ".work4"
dtab.write_tables(tables4, dt.date(2026, 11, 26), [paper("2611.00001")], {"a": {"2611.00001": 5}})
for d, ids in (("2026-11-27", ["2611.00002", "2611.00003"]), ("2026-11-30", ["2611.00004"])):
    (work4 / d).mkdir(parents=True)
    (work4 / d / "papers.json").write_text(json.dumps([paper(i) for i in ids]))
U = {"input": 1, "cache_write": 2, "cache_read": 3, "output": 4}
def fake_outlines(cfg, via, chunks, portfolios, out_dir):
    out_dir.mkdir(parents=True, exist_ok=True)
    for k, chunk in enumerate(chunks):
        (out_dir / f"chunk{k}.json").write_text(json.dumps(
            {"ids": [p["id"] for p in chunk], "participants": list(portfolios), "prompt": cfg["prompt"], "usage": U,
             "seconds": 1, "model": cfg["model"], "scores": {p["id"]: {w: 20 if p["id"].endswith(("2", "12")) else 3 for w in portfolios} for p in chunk}}))
def fake_full(cfg, jobs, prefixes, portfolios, scores_dir):
    for who, k, chunk in jobs:
        (scores_dir / who).mkdir(parents=True, exist_ok=True)
        (scores_dir / who / f"chunk{k}.json").write_text(json.dumps(
            {"ids": [p["id"] for p in chunk], "prompt": cfg["prompt"], "usage": U, "seconds": 1, "model": cfg["model"],
             "scores": {p["id"]: 50 for p in chunk}}))
fakes = dict(score_outlines=fake_outlines, score_claude_code=fake_full, check_portfolios=lambda p: None,
             load_participants=lambda folder, legacy=False: {"a": "portfolio"}, write_meta=lambda *a, **k: [],
             publish_roster=lambda *a, **k: None, portfolios_repo=lambda p: (p, True),
             # the configuration in the repository may name the model's family: the question, answered here
             ask_claude_code=lambda family: f"claude-{family}-latest", MODEL_STATE=G / "model-state.json")
kept = {k: getattr(dtab, k) for k in fakes}
for k, v in fakes.items():
    setattr(dtab, k, v)
run4 = work4 / "run-2026-11-26-2026-11-30"
run4.mkdir()
(run4 / "group.json").write_text(json.dumps({"dates": ["2026-11-27", "2026-11-30"], "daily": True,
                                             "late": [paper("2611.00012", "2026-11-26")]}))
os.environ.update(MAPHUB_OWN_PARTICIPANTS="a", MAPHUB_SUMMARY=str(G / "summary4.json"))
sys.argv = ["daily_table.py", "--via", "claude-code", "--tables", str(tables4), "--work", str(work4),
            "--portfolios", str(G / "p"), "--group", str(run4 / "group.json")]
code, _, err = captured(dtab.main)
ok(code == 0, f"the scorer's group run ends well: {err.strip()[-200:]}")
ok(rows("2026-11-27", tables4) == ["2611.00002", "2611.00003"] and rows("2026-11-30", tables4) == ["2611.00004"]
   and rows("2026-11-26", tables4) == ["2611.00001", "2611.00012"], "each paper in its own listing's table")
t27 = pq.read_table(dtab.table_path(tables4, "2611", dt.date(2026, 11, 27))).to_pydict()
ok(dict(zip(t27["id"], t27["a"])) == {"00002": 50, "00003": 3}, f"the full pass where the outline sent a paper, else the outline: {t27}")
m27 = (run4 / "messages" / "2026-11-27.txt").read_text()
ok("Papers: 2" in m27 and "Full portfolio (outline score 10 or more): a 1" in m27, "the table's own counts")
named = dtab.load_config(dtab.ROOT / "config-log.json", dt.datetime.now(E).date())["model"]
if named in dtab.FAMILIES:
    used = f"claude-{named}-latest"
    ok(f"({used}, the latest {named}, effort" in m27 and json.loads((G / "model-state.json").read_text())["claude-code"][named]["model"] == used,
       "a family in the configuration: the run asks once, and the table's commit names the model")
else:
    used = named
    ok(f"({named}, effort" in m27 and not (G / "model-state.json").exists(), "a named model in the configuration: the commit names it, nothing asked")
saved = sorted((run4 / "scores").rglob("chunk*.json"))
ok(saved and {json.loads(f.read_text())["model"] for f in saved} == {used} and dtab.saved_model(run4) == used,
   "every saved request of the run names the model, which a resumed run reads back")
by = (run4 / "missed-provenance.txt").read_text()
ok([l.split(":")[0] for l in by.splitlines()] == ["Code", "Portfolios", "Configuration", "Columns"] and f"({dtab.model_text({'model': used, **({'family': named} if named in dtab.FAMILIES else {})})}, effort" in by,
   f"what scored the missed papers, for a commit of missed papers alone: {by!r}")
s4 = json.loads((G / "summary4.json").read_text())
ok(s4["missed"] == {"2026-11-26": 1} and s4["requests"] == 2 and s4["tokens"]["output"] == 8, f"the run's summary and usage: {s4}")
for k, v in kept.items():
    setattr(dtab, k, v)
for k in ("MAPHUB_OWN_PARTICIPANTS", "MAPHUB_SUMMARY"):
    os.environ.pop(k, None)

# mh: the missed days, the commit message of a run
ok(lr.weekdays_between("2026-11-26", "2026-12-02") == ["2026-11-27", "2026-11-30", "2026-12-01"]
   and lr.weekdays_between("2026-12-01", "2026-12-02") == [], "missed days: the weekdays between, forward")
body = "\n\nCode: maphub c\nPortfolios: p\nConfiguration: x\nColumns: a\n"
t1 = "Table for 2026-12-02 (via claude-code)" + body + "Papers: 5"
t2 = "Table for 2026-12-01 (via claude-code)" + body + "Papers: 3"
ok(lr.group_message([t1], {}, "claude-code") == t1 + "\n", "one table: the scorer's message")
m = lr.group_message([t1, t2], {"2026-11-26": 1, "2026-11-30": 2}, "claude-code")
ok(m.splitlines()[0] == "Tables for Dec 1–2, 2026; missed papers for Nov 30, Nov 26, 2026 (via claude-code)"
   and m.rstrip().splitlines()[-1] == "Missed papers, from the weekly check against arXiv: 2026-11-26 (1), 2026-11-30 (2)"
   and lr.table_count(m) == 2, f"several tables and missed papers: {m.splitlines()[0]}")
m1 = lr.group_message([t1], {"2026-11-26": 1}, "claude-code")
ok(m1.splitlines()[0] == "Tables for Dec 2, 2026; missed papers for Nov 26, 2026 (via claude-code)" and lr.table_count(m1) == 1,
   f"one table and missed papers: {m1.splitlines()[0]}")
m0 = lr.group_message([], {"2026-11-26": 1}, "claude-code")
ok(m0.splitlines()[0] == "Tables for Nov 26, 2026: missed papers only (via claude-code)", "missed papers only")
m0 = lr.group_message([], {"2026-11-26": 1}, "claude-code", provenance=body.lstrip("\n"))
ok(m0 == "Tables for Nov 26, 2026: missed papers only (via claude-code)\n\nCode: maphub c\nPortfolios: p\nConfiguration: x\nColumns: a\n"
   "Missed papers, from the weekly check against arXiv: 2026-11-26 (1)\n" and lr.table_count(m0) == 0,
   f"missed papers only: the message says what scored them: {m0!r}")
t3 = "Table for 2026-12-03 (via claude-code)" + body + "Papers: 4"
try:
    folded = lr.combined([m, t3])
    ok(folded.splitlines()[0].startswith("Tables for Dec 3, 2026, Dec 1–2, 2026; missed papers") and "Missed papers," in folded,
       f"a later push folds a run's commit with the next: {folded.splitlines()[0]}")
except lr.RunError as e:
    ok(False, f"a later push folds a run's commit with the next: {e}")

# The weekly check: arXiv's catch-up pages, parsed
page = ('<h3>New submissions (showing 2 of 2 entries)</h3> <a href ="/abs/2611.00002" > <a href="/abs/2611.00010v2">'
        '<h3>Cross submissions (showing 1 of 1 entries)</h3> <a href ="/abs/2611.09999">')
real_get = dtab.http_get
dtab.http_get = lambda url, **k: page.encode()
ok(lr.catchup_new("astro-ph", "2026-11-30") == ["2611.00002", "2611.00010"], "catch-up page: new submissions only")
dtab.http_get = lambda url, **k: b"No updates for Fri, 27 Nov 2026."
ok(lr.catchup_new("astro-ph", "2026-11-27") == [], "catch-up page: a day without an announcement")
dtab.http_get = lambda url, **k: page.replace("2 of 2", "3 of 3").encode()
ok(lr.catchup_new("astro-ph", "2026-11-30") is None, "catch-up page: a page that does not add up is not trusted")
def fail(url, **k):
    raise dtab.MapHubError("GET failed")
dtab.http_get = fail
ok(lr.catchup_new("astro-ph", "2026-11-30") is None, "catch-up page: unread")
dtab.http_get = real_get

# The weekly check: once a week, from the last listing checked, listings 3 weekdays old
lr.STATE = G / "state"
lr.CHECKED = lr.STATE / "checked.json"
ok(lr.check_due(), "never checked: due")
lr.write_state(lr.CHECKED, {"through": "2026-11-26", "when": dt.datetime.now(EST).isoformat(timespec="minutes")})
ok(not lr.check_due(), "checked this week: not due")
lr.write_state(lr.CHECKED, {"through": "2026-11-26", "when": (dt.datetime.now(EST) - dt.timedelta(days=8)).isoformat(timespec="minutes")})
ok(lr.check_due(), "checked last week: due")
lr.TABLES = tables
pages = {("astro-ph", "2026-11-27"): ["2611.00002"], ("astro-ph", "2026-11-30"): ["2611.00003", "2611.00010"],
         ("astro-ph", "2026-12-01"): []}
asked = []
def fake_catchup(listing, day):
    asked.append((listing, day))
    return pages.get((listing, day), [])
real_catchup, real_meta, real_sleep = lr.catchup_new, dtab.fetch_metadata, lr.time.sleep
lr.catchup_new, lr.time.sleep = fake_catchup, (lambda s: None)
dtab.fetch_metadata = lambda ids, required=True: {i: paper(i) for i in ids}
brief = lr.Briefly(headed=False)
(records, state), out, _ = captured(lr.weekly_check, brief, dt.datetime(2026, 12, 4, 3, tzinfo=EST))  # a Friday
ok([(p["id"], p["listing"]) for p in records] == [("2611.00010", "2026-11-30")] and state["through"] == "2026-12-01",
   f"a paper in no table, with the listing that announced it; checked through Dec 1: {records}, {state}")
ok({d for _, d in asked} == {"2026-11-27", "2026-11-30", "2026-12-01"}, "the listings after the last one checked, 3 weekdays old")
pages[("astro-ph", "2026-11-30")] = None
(records, state), _, _ = captured(lr.weekly_check, brief, dt.datetime(2026, 12, 4, 3, tzinfo=EST))
ok(records == [] and state["through"] == "2026-11-27", "an unread page ends the check there; the next goes on from it")
lr.catchup_new, dtab.fetch_metadata, lr.time.sleep = real_catchup, real_meta, real_sleep

# mh -l: the feed first, then the missed days and the current listing in one run, the check's
# papers with them, the check's state saved once they are in a run, then the push
tables2 = G / "tables2"
dtab.write_tables(tables2, dt.date(2026, 11, 26), [paper("2611.00001")], {"a": {"2611.00001": 5}})
lr.TABLES = tables2
calls = []
saved_fns = (lr.merge_code, dtab.get_papers, dtab.current_listing, lr.check_due, lr.weekly_check, lr.prepare_run, lr.run_group, lr.commit_group, lr.publish, lr.resting,
             lr.announced_on, lr.WORK)
def no_papers(w, d):
    raise AssertionError("mh -l fetched a listing's papers")
dtab.get_papers = no_papers   # mh -l reads only the date; its papers come with the run, when one is due
dtab.current_listing = lambda: (dt.date(2026, 12, 2), 5)
lr.announced_on = lambda d: True     # every missed day announced, unless a case says otherwise
lr.WORK = G / "work-l"
lr.check_due = lambda: True
lr.merge_code = lambda: calls.append("merge")
lr.PICKED_UP = False
lr.weekly_check = lambda brief: ([paper("2611.00010", "2026-11-25")], {"through": "2026-11-27", "when": "w"})
def prep(dates, daily, late=()):
    calls.append(("run", dates, daily, [p["id"] for p in late], lr.read_state(lr.CHECKED).get("through")))
    return G / "run"
lr.prepare_run = prep
lr.run_group = lambda run: calls.append(("score", lr.read_state(lr.CHECKED).get("through"))) or {
    "dates": {"2026-12-02": {"papers": 1, "empty": False}, "2026-11-27": {"papers": 2, "empty": False}}, "papers": 3}
lr.commit_group = lambda run: calls.append("commit") or "Tables for ..."
lr.publish = lambda confirm: calls.append("publish")
lr.resting = lambda: set()
lr.write_state(lr.CHECKED, {"through": "2026-11-20", "when": "old"})
captured(lr.latest_run, False, lr.Briefly(headed=False))
ok(calls == ["merge", ("run", ["2026-11-27", "2026-11-30", "2026-12-01", "2026-12-02"], True, ["2611.00010"], "2026-11-20"),
             ("score", "2026-11-27"), "commit", "publish"], f"mh -l's order: {calls}")
calls.clear()
lr.weekly_check = lambda brief: ([], {"through": "2026-11-27", "when": "w"})
dtab.write_tables(tables2, dt.date(2026, 12, 2), [paper("2612.00001")], {"a": {"2612.00001": 5}})
lr.resting = lambda: {"2026-11-27", "2026-11-30", "2026-12-01"}
lr.PICKED_UP = False
captured(lr.latest_run, False, lr.Briefly(headed=False))
ok(calls == ["publish"], f"the current listing scored and nothing missed: only the push (or its question), no code pickup: {calls}")
calls.clear()
lr.PICKED_UP = False
lr.pick_up_code(); lr.pick_up_code()
ok(calls == ["merge"], f"a run picks up code once: {calls}")
# A weekend: the feed is dated Saturday or Sunday with no papers, which is no listing; the missed
# days wait for the next listing in the feed, which tells a holiday from a listing
lr.check_due = lambda: False
def mh_l(feed, papers):
    calls.clear()
    dtab.current_listing = lambda: (dt.date(2026, 12, feed), papers)
    lr.PICKED_UP = False
    captured(lr.latest_run, False, lr.Briefly(headed=False))
    return calls[1][1] if len(calls) > 1 and calls[0] == "merge" else list(calls)
def table(*days):
    for day in days:
        dtab.write_tables(tables2, dt.date(2026, 12, day), [paper(f"2612.000{day:02d}")], {"a": {f"2612.000{day:02d}": 5}})
def holiday(day):
    return lr.WORK / f"2026-12-{day:02d}" / "papers.json"
ok(mh_l(5, 0) == ["publish"], f"on a Saturday, no table, and the missed Thursday and Friday wait: {calls}")
ok(mh_l(6, 0) == ["publish"], f"on a Sunday, the same: {calls}")
asked = []
lr.announced_on = lambda d: asked.append(d) or True
ok(mh_l(7, 5) == ["2026-12-03", "2026-12-04", "2026-12-07"] and asked == ["2026-12-04"],
   f"Monday's listing with the missed days; Friday announced, so the walk back stops there: {calls}, {asked}")
table(3, 4, 7)
# A weekday feed with no papers: a holiday, or an announcement not out yet; no table that day
ok(mh_l(8, 0) == ["publish"], f"an empty weekday feed: no table that day: {calls}")
# The next listing is out: the day before it, which arXiv did not announce, gets an empty table
lr.announced_on = lambda d: d != "2026-12-08"
ok(mh_l(9, 5) == ["2026-12-08", "2026-12-09"] and json.loads(holiday(8).read_text()) == [],
   f"a day arXiv did not announce, just before the current listing: an empty table: {calls}")
holiday(8).unlink()
lr.announced_on = lambda d: None
ok(mh_l(9, 5) == ["2026-12-08", "2026-12-09"] and not holiday(8).exists(),
   f"a catch-up page that cannot be read: the day is rebuilt from its window, as before: {calls}")
table(8, 9)
# A holiday followed by a missed listing (Labor Day with the host down): rebuilt, so that no paper is lost
lr.announced_on = lambda d: d != "2026-12-10"
ok(mh_l(14, 5) == ["2026-12-10", "2026-12-11", "2026-12-14"] and not holiday(10).exists(),
   f"a holiday with a rebuilt listing after it: rebuilt too, its papers dated one listing early, none lost: {calls}")
# Holidays in a row just before the current listing: each an empty table
lr.announced_on = lambda d: False
ok(mh_l(14, 5) == ["2026-12-10", "2026-12-11", "2026-12-14"]
   and json.loads(holiday(10).read_text()) == [] and json.loads(holiday(11).read_text()) == [],
   f"two days arXiv did not announce, just before the current listing: both empty tables: {calls}")
holiday(10).unlink(); holiday(11).unlink()
# Saved papers settle a day already: a listing's papers end the walk, with no page asked
holiday(11).write_text(json.dumps([paper("2612.00011")]))
lr.announced_on = lambda d: (_ for _ in ()).throw(AssertionError("catch-up page asked"))
ok(mh_l(14, 5) == ["2026-12-10", "2026-12-11", "2026-12-14"] and not holiday(10).exists(),
   f"a day whose papers are saved ends the walk: {calls}")
calls.clear()
(lr.merge_code, dtab.get_papers, dtab.current_listing, lr.check_due, lr.weekly_check, lr.prepare_run, lr.run_group,
 lr.commit_group, lr.publish, lr.resting, lr.announced_on, lr.WORK) = saved_fns
lr.PICKED_UP = False

# The current listing's date: the feed alone, no metadata
saved_fl = dtab.fetch_listing, dtab.fetch_metadata
dtab.fetch_listing = lambda: (dt.date(2026, 12, 3), {"2612.00001": paper("2612.00001")})
dtab.fetch_metadata = lambda *a, **k: (_ for _ in ()).throw(AssertionError("metadata fetched"))
ok(dtab.current_listing() == (dt.date(2026, 12, 3), 1),
   "the current listing's date and size from the feed, with no metadata fetched")
for day, says in ((5, "weekend"), (8, "not out yet")):
    dtab.fetch_listing = lambda day=day: (dt.date(2026, 12, day), {})
    try:
        dtab.get_papers(G / "work-feed", None)
        ok(False, f"daily_table.py writes no table for an empty feed dated Dec {day}")
    except dtab.MapHubError as e:
        ok(says in str(e) and not (G / "work-feed" / f"2026-12-{day:02d}").exists(),
           f"daily_table.py writes no table for an empty feed dated Dec {day}, saving nothing: {e}")
dtab.fetch_listing, dtab.fetch_metadata = saved_fl

# Backfill runs: adjacent listings up to 200 papers, never splitting a listing
A, B, C = dt.date(2005, 6, 3), dt.date(2005, 6, 2), dt.date(2005, 6, 1)
seq = {(): A, (B.isoformat(), A.isoformat())[1:]: B, tuple(sorted([A.isoformat(), B.isoformat()])): C,
       tuple(sorted([A.isoformat(), B.isoformat(), C.isoformat()])): None}
sizes = {A: 150, B: 40, C: 30}
real_back, real_size = lr.back_date, lr.listing_size
lr.back_date = lambda skip=frozenset(): seq[tuple(sorted(skip))]
lr.listing_size = lambda d: sizes[d]
ok(lr.back_group() == [A, B], "a run takes listings while it stays within 200 papers")
sizes[A] = 250
ok(lr.back_group() == [A], "a listing over 200 papers is a run of its own, never split")
sizes[A], sizes[B], sizes[C] = 10, 20, 30
ok(lr.back_group() == [A, B, C], "back_date's None ends a run")
lr.back_date, lr.listing_size = real_back, real_size
tables3 = G / "tables3"
dtab.write_tables(tables3, dt.date(2005, 6, 2), [paper("0506.0001")], {"a": {"0506.0001": 5}})
lr.TABLES = tables3
ok(lr.back_date() == dt.date(2005, 6, 1) and lr.back_date(skip={"2005-06-01"}) is None,
   "a run does not cross into another month going back (the survey's beginning is checked on its own run)")

# While the driver runs, a scoring run started by hand refuses; the driver's own runs go on
real_running = drv.running
drv.running = lambda: True
os.environ.pop("MAPHUB_UNATTENDED", None)
ok(lr.driver_scores(), "a run by hand while the driver runs: refused")
real_argv = sys.argv
sys.argv = ["local_run.py", "-l"]
code, out, err = captured(lr.main)
ok(code == 4 and err.startswith("Refused: the driver is running"),
   f"mh -l by hand while the driver runs: exit 4, said without 'Error:', so not the driver's last problem: {code} {err!r}")
os.environ["MAPHUB_UNATTENDED"] = "1"
ok(not lr.driver_scores(), "the driver's own run: not refused")
os.environ.pop("MAPHUB_UNATTENDED")
drv.running = lambda: False
ok(not lr.driver_scores(), "no driver: not refused")
drv.running, sys.argv = real_running, real_argv

# mh --status: the check's line
drv.STATE = lr.STATE
lr.write_state(lr.CHECKED, {"through": "2026-12-01", "when": drv.now().isoformat(timespec="minutes")})
line = drv.check_line()
ok(line.startswith("Checked against arXiv through: 2026-12-01 (next check: Mon "), f"status line, checked this week: {line}")
lr.write_state(lr.CHECKED, {"through": "2026-12-01", "when": (drv.now() - dt.timedelta(days=8)).isoformat(timespec="minutes")})
ok(drv.check_line() == "Checked against arXiv through: 2026-12-01 (next check: the next morning run)", "status line, due")
done()
