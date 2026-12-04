"""The scorer's side: DataCite fallback and warning, the OAI-PMH rest and month check, stop lines
(usage limit vs outage), local_run.score() and its errors, request-line wording."""
import urllib.error, urllib.parse  # noqa: E401
from common import *  # noqa: F401,F403

os.environ["MAPHUB_LOGGED"] = "1"

# DataCite: a refused batch is halved down to the one-by-one lookups
calls, queries = [], []
ids = [f"astro-ph/05097{n:02d}" for n in range(60)]
def fake_get(url, **kw):
    q = urllib.parse.parse_qs(urllib.parse.urlparse(url).query)["query"][0]
    n = q.count(" OR ") + 1
    calls.append(n)
    if n > 27:
        raise dtab.MapHubError("GET failed") from urllib.error.HTTPError(url, 400, "Bad Request", {}, None)
    found = [x.strip('"') for x in q[len("doi:("):-1].split(" OR ")]
    queries.append(q)
    return json.dumps({"data": [{"id": f} for f in found if not f.endswith("0509707")]}).encode()
def not_found(req, timeout=60):
    raise urllib.error.HTTPError(req.full_url, 404, "Not Found", {}, None)
real_get, real_open = dtab.http_get, dtab.urllib.request.urlopen
dtab.http_get, dtab.urllib.request.urlopen = fake_get, not_found
ok(dtab.datacite_lacks(ids) == ["astro-ph/0509707"] and calls == [60, 30, 15, 15, 30, 15, 15], f"halving: {calls}")
ok(queries[0].startswith('doi:("10.48550/arxiv.astro-ph/0509700" OR '), f"each DOI quoted, its slash kept: {queries[0][:60]}")
def down(url, **kw):
    raise dtab.MapHubError("GET failed") from urllib.error.HTTPError(url, 503, "Unavailable", {}, None)
dtab.http_get = down
_, _, err = captured(dtab.write_meta, TMP / "tables", dt.date(2005, 9, 27), ids, lambda w: {})
ok(err.splitlines()[0] == "Warning: DataCite could not be searched for 2005-09-27 (HTTP 503); the viewer looks these "
   "papers up one by one." and "--meta-only 2005-09-27" in err, "short DataCite warning")
# A search that matches nothing (as the escaped slash of old-style IDs did) shows in the logs as one-by-one lookups
class Found:
    def __enter__(self): return self
    def __exit__(self, *a): return False
dtab.http_get = lambda url, **kw: json.dumps({"data": []}).encode()
dtab.urllib.request.urlopen = lambda req, timeout=60: Found()
lacking, missed = dtab.datacite_check(ids[:12])
ok(lacking == [] and len(missed) == 12, f"each paper the search misses is looked up and counted: {len(missed)}")
_, _, err = captured(dtab.write_meta, TMP / "tables", dt.date(2005, 9, 27), ids[:12], lambda w: {})
ok(err.startswith("Warning: DataCite's search missed 12 of 12 papers for 2005-09-27, each then looked up one by one"),
   f"more than ONE_BY_ONE_WARN looked up one by one: a warning: {err[:80]}")
_, _, err = captured(dtab.write_meta, TMP / "tables", dt.date(2005, 9, 27), ids[:3], lambda w: {})
ok(err.startswith(F + "  DataCite's search missed 3 of 3 papers"), f"a few looked up one by one: the full log only: {err[:60]!r}")
lacking, missed = dtab.datacite_check(ids[:12], workers=4)
ok(lacking == [] and len(missed) == 12, "the same with requests at once")
dtab.http_get, dtab.urllib.request.urlopen = real_get, real_open

# --meta-only over many listings: several listings fill each round, never split; a failed round is left out
real_check, real_chunk = dtab.datacite_check, dtab.DATACITE_CHUNK
rounds = []
def fake_check(ids, workers=1):
    rounds.append((len(ids), workers))
    if len(rounds) == 2:
        raise dtab.MapHubError("DataCite down")
    return [i for i in ids if i.endswith("00")], [i for i in ids if i.endswith("0")]
dtab.datacite_check, dtab.DATACITE_CHUNK = fake_check, 2000
days = [dt.date(2005, 10, d) for d in (3, 4, 5, 6, 7)]
sizes = (900, 900, 900, 50, 10)
papers = {d: [f"astro-ph/05{d.day:02d}{k:03d}" for k in range(n)] for d, n in zip(days, sizes)}
checked, _, err = captured(dtab.meta_searches, TMP / "tables", papers)
ok([r[0] for r in rounds] == [1800, 960] and all(w == dtab.DATACITE_WORKERS for _, w in rounds),
   f"rounds of whole listings up to DATACITE_CHUNK papers, DATACITE_WORKERS at once: {rounds}")
ok(sorted(checked) == days[:2] and len(checked[days[0]][0]) == 9 and len(checked[days[0]][1]) == 90,
   "each listing gets its own lacking and missed papers; a failed round's listings are left to search alone")
ok("DataCite could not be searched for 2005-10-05 to 2005-10-07" in err, f"a failed round is said: {err[:90]}")
dtab.datacite_check, dtab.DATACITE_CHUNK = real_check, real_chunk

# OAI-PMH: the rest said once per mh run, the cache never tried meanwhile
real_cache = dtab.OAI_CACHE
dtab.OAI_CACHE = TMP / "oai"; dtab.OAI_CACHE.mkdir()
now = dt.datetime.now(dt.timezone.utc)
(dtab.OAI_CACHE / "state.json").write_text(json.dumps({"paused_until": (now + dt.timedelta(hours=1)).isoformat(timespec="minutes"),
                                                       "paused_at": (now - dt.timedelta(hours=1)).isoformat(timespec="minutes")}))
real_api, real_oai = dtab.fetch_past_listing_api, dtab.fetch_past_listing_oai
tried = []
dtab.fetch_past_listing_api, dtab.fetch_past_listing_oai = (lambda d: []), (lambda d: tried.append(d))
def three():
    os.environ["MAPHUB_RUN"] = "run1"
    dtab.fetch_past_listing(dt.date(2013, 8, 30)); dtab.fetch_past_listing(dt.date(2013, 8, 29))
    os.environ["MAPHUB_RUN"] = "run2"
    dtab.fetch_past_listing(dt.date(2013, 8, 28))
_, _, err = captured(three)
ok(not tried and err.count("OAI-PMH rests until") == 2 and " ET after a failure at " in err, "OAI rest: once per run, in ET")
dtab.fetch_past_listing_api, dtab.fetch_past_listing_oai = real_api, real_oai
# the month check: an empty month counts as checked; the warning's wording; cs.AI
(dtab.OAI_CACHE / "state.json").write_text(json.dumps({"cs:cs:AI": {"from": "1993-01-01", "harvested": "1993-12-31"}}))
real_total = dtab.listing_month_total
dtab.listing_month_total = lambda listing, month: 0 if month.month == 1 else 1805
_, _, err = captured(dtab.oai_month_check, "cs.AI", "cs:cs:AI", near=dt.date(1993, 2, 15))
state = json.loads((dtab.OAI_CACHE / "state.json").read_text())
ok(state["checked"]["cs:cs:AI"] == {"1993-02": [0, 1805], "1993-01": [0, 0]}, "empty month checked")
ok("Warning: the OAI-PMH cache of cs.AI for 1993-02: 1805 of 1805 entries missing" in err, "coverage wording, cs.AI")
dtab.listing_month_total, dtab.OAI_CACHE = real_total, real_cache

# Request lines: chunks from 1, no [1/1]; outline names
ok(dtab.job_name(1, 1, "25222", 0) == "25222 chunk 1" and dtab.job_name(3, 9, "4547", 1) == "[3/9] 4547 chunk 2"
   and dtab.outline_name(0, 1) == "outline request" and dtab.outline_name(1, 3) == "outline chunk 2/3", "request names")

# The stop lines: a usage limit is the driver's (full log only, unattended); an outage is an Error in every log
os.environ["MAPHUB_UNATTENDED"] = "1"
real_cfg = dtab.load_config
for stop, limit in ((dtab.LIMIT_STOP, True), ("6 requests failed in a row (an outage, or a usage limit Claude Code did not report?)", False)):
    dtab.load_config = lambda *a, s=stop: (_ for _ in ()).throw(dtab.ScoringStopped(s))
    sys.argv = ["daily_table.py", "2005-06-01"]
    code, _, err = captured(dtab.main)
    ok(code == 2 and err.startswith(F) == limit and (limit or err.startswith("Error: stopped, 6 requests")), f"stop line: {err.strip()[:70]!r}")
dtab.load_config = real_cfg
del os.environ["MAPHUB_UNATTENDED"]

# local_run.score(): marks relayed, the scorer's own error not repeated, Incomplete's kind, the summary
work = TMP / "lr"; (work / "scorer").mkdir(parents=True)
lr.ROOT, lr.WORK, lr.SUMMARY = work, work / ".work", work / ".work" / "summary.json"
lr.active_participants = lambda legacy=False: ["a"]
def scorer(code, lines, table=False):
    body = "import os, json, sys\n" + "".join(f"print({l!r}, file=sys.stderr, flush=True)\n" for l in lines)
    if table:
        body += (f"os.makedirs({str(lr.WORK)!r}, exist_ok=True)\nopen({str(lr.WORK / 'commit-message.txt')!r}, 'w').write('x')\n"
                 "json.dump({'date': '2026-11-19', 'papers': 162, 'requests': 9, 'seconds': 85, 'tokens': {'input': 20, "
                 "'cache_write': 1, 'cache_read': 2, 'output': 3}}, open(os.environ['MAPHUB_SUMMARY'], 'w'))\n")
    (work / "scorer" / "daily_table.py").write_text(body + f"sys.exit({code})\n")
def attempt(date):
    try:
        return lr.score(date)
    except lr.RunError as e:
        return e
scorer(1, [F + "detail", "Error: GET failed: HTTP Error 429"])
e, out, _ = captured(attempt, dt.date(2005, 6, 1))
ok(isinstance(e, lr.Said) and str(e) == "GET failed: HTTP Error 429" and out == F + "detail\nError: GET failed: HTTP Error 429\n", "Said, marks relayed")
scorer(2, [])
e, _, _ = captured(attempt, dt.date(2005, 6, 1))
ok(isinstance(e, lr.Incomplete) and e.limit and str(e) == "Stopped partway through 2005-06-01; the next run finishes it.", "Incomplete at a limit")
scorer(2, ["Error: stopped, 6 requests failed in a row"])
e, _, _ = captured(attempt, dt.date(2005, 6, 1))
ok(isinstance(e, lr.Incomplete) and not e.limit, "Incomplete at an outage is not hidden")
scorer(0, [], table=True)
s, _, _ = captured(attempt, None)
ok(s["papers"] == 162 and s["requests"] == 9, "summary read back")
done()
