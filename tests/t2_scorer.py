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

# A family's name as the model ("opus"): asked once per run and kept in the run's folder; a change is said once
real_cc, real_api, real_state = dtab.ask_claude_code, dtab.ask_api, dtab.MODEL_STATE
dtab.MODEL_STATE = TMP / "model" / "state" / "model.json"
asked = []
def gives(answer):
    def ask(family):
        asked.append(family)
        if isinstance(answer, Exception):
            raise answer
        return answer
    dtab.ask_claude_code = dtab.ask_api = ask
def run_dir(n):
    return TMP / "model" / f"run{n}"
def stopped(*a):
    try:
        return dtab.latest_model(*a)
    except dtab.MapHubError as e:
        return e
entry = {"effective": "2026-12-24", "model": "opus", "effort": "low", "prompt": "v2"}
gives("claude-opus-5-6")
named = {**entry, "model": "claude-opus-5-5"}
ok(dtab.latest_model(named, "claude-code", run_dir(1)) == named and not asked and dtab.model_text(named) == "claude-opus-5-5",
   "a named model: nothing asked, and the commit names it")
cfg, _, err = captured(dtab.latest_model, entry, "claude-code", run_dir(1))
ok(cfg == {**entry, "model": "claude-opus-5-6", "family": "opus"} and asked == ["opus"]
   and err == F + "The latest opus, via claude-code: claude-opus-5-6\n", f"a family: asked once, the first answer in the full log only: {err!r}")
ok(dtab.model_text(cfg) == "claude-opus-5-6, the latest opus" and dtab.model_text(entry) == "opus", "the commit's words for the model")
def save_request(n, model, who="a", k=0, prompt="v2"):  # a saved request of a run, as the scorer writes it, with its model
    dtab.write_json(run_dir(n) / "scores" / who / f"chunk{k}.json", {"ids": [], "scores": {}, "model": model, "prompt": prompt})
def state():
    return json.loads(dtab.MODEL_STATE.read_text())
save_request(1, "claude-opus-5-6")
gives("claude-opus-5-7")
cfg, _, err = captured(dtab.latest_model, entry, "claude-code", run_dir(1))
ok(cfg == {**entry, "model": "claude-opus-5-6", "family": "opus"} and asked == ["opus"] and not err,
   "a run that resumes: the model of its saved requests, nothing asked")
cfg, _, err = captured(dtab.latest_model, entry, "claude-code", run_dir(2))
ok(cfg["model"] == "claude-opus-5-7" and err == "The model changed: claude-opus-5-6 to claude-opus-5-7 (the latest opus, via claude-code)\n"
   and err.startswith(dtab.MODEL_CHANGED), f"a newer model: one line in every log: {err!r}")
save_request(2, "claude-opus-5-7")
cfg, _, err = captured(dtab.latest_model, entry, "claude-code", run_dir(3))
ok(cfg["model"] == "claude-opus-5-7" and not err and asked == ["opus"] * 3, "the same model at the next run: no line; a run with no saved request asks again")
cfg, _, err = captured(dtab.latest_model, entry, "claude-code", run_dir(1))
ok(cfg == {**entry, "model": "claude-opus-5-6"} and dtab.model_text(cfg) == "claude-opus-5-6" and state()["claude-code"]["opus"]["model"] == "claude-opus-5-7"
   and err == F + "Resuming with claude-opus-5-6, the model of this run's saved requests\n",
   f"an older run that resumes after a change: its own model, named alone in the commit, and no change said: {err!r}")
save_request(7, "claude-opus-5-5")
cfg, _, err = captured(dtab.latest_model, entry, "claude-code", run_dir(7))
ok(cfg == {**entry, "model": "claude-opus-5-5"} and asked == ["opus"] * 3,
   "a run left unfinished under a named model, resumed under the family: it finishes on its model (one model per table)")
cfg, _, err = captured(dtab.latest_model, named, "claude-code", run_dir(2))
ok(cfg == {**named, "model": "claude-opus-5-7"} and asked == ["opus"] * 3, "the entry changed to a named model with a run unfinished: the run finishes on its model")
cfg, _, err = captured(dtab.latest_model, {**entry, "model": "sonnet"}, "claude-code", run_dir(2))
ok(dtab.model_text(cfg) == "claude-opus-5-7" and asked == ["opus"] * 3, "the entry changed to another family: the run's model, not called the latest of that family")
save_request(8, "claude-opus-5-5", k=0); save_request(8, "claude-opus-5-6", k=1); save_request(8, "claude-opus-5-6", who="b")
cfg, _, err = captured(dtab.latest_model, entry, "claude-code", run_dir(8))
ok(cfg["model"] == "claude-opus-5-6" and err.startswith("Warning: this run's saved requests name 2 models (claude-opus-5-5, claude-opus-5-6); the rest is scored with claude-opus-5-6"),
   "saved requests of two models (a run from before this rule): the one with more, with a warning")
save_request(11, "claude-opus-5-5", prompt="v1")
cfg, _, err = captured(dtab.latest_model, entry, "claude-code", run_dir(11))
ok(cfg["model"] == "claude-opus-5-7" and asked == ["opus"] * 4, "saved requests of another prompt version, which a resumed run scores again, do not set the model")
gives(dtab.MapHubError("exit 1"))
cfg, _, err = captured(dtab.latest_model, entry, "claude-code", run_dir(4))
ok(cfg["model"] == "claude-opus-5-7"
   and err == "Warning: could not ask which model is the latest opus (exit 1); scoring with the last one found, claude-opus-5-7\n",
   f"the question fails: the last model found, with a warning: {err!r}")
e, _, err = captured(stopped, entry, "api", run_dir(5))
ok(isinstance(e, dtab.MapHubError) and not isinstance(e, dtab.ScoringStopped) and "none was found before" in str(e)
   and "api" not in state(), "the question fails with no model found before (each route has its own): an error")
gives(dtab.MapHubError("You've hit your session limit · resets 3am (America/New_York)"))
e, _, err = captured(stopped, entry, "claude-code", run_dir(6))
ok(isinstance(e, dtab.ScoringStopped) and str(e) == dtab.LIMIT_STOP and err.startswith(F + "Asking which model is the latest opus: You've hit")
   and "resets 3am" in err, "a usage limit at the question: the run stops as at a scoring request")
gives("claude-opus-5-8")
cfg, _, err = captured(dtab.latest_model, entry, "claude-code", run_dir(9), record=False)
ok(cfg["model"] == "claude-opus-5-8" and err == F + "The latest opus, via claude-code: claude-opus-5-8 (a trial: not recorded)\n"
   and state()["claude-code"]["opus"]["model"] == "claude-opus-5-7", f"a trial asks, and records nothing: {err!r}")
cfg, _, err = captured(dtab.latest_model, {**entry, "model": "sonnet"}, "claude-code", run_dir(9), record=False)
ok("sonnet" not in state()["claude-code"], "a trial of another family leaves no line for mh --status")
cfg, _, err = captured(dtab.latest_model, entry, "claude-code", run_dir(10))
ok(err.startswith("The model changed: claude-opus-5-7 to claude-opus-5-8"), "the change that a trial saw first is still said by the next run")
gives("claude-opus-5-7")
captured(dtab.latest_model, entry, "api", run_dir(5))
real_load = dtab.load_config
dtab.load_config = lambda *a: entry
lines = driver.model_lines()
ok(len(lines) == 2 and lines[0].startswith("Model: claude-opus-5-7, the latest opus in the API's list (since ")
   and lines[1].startswith("Model: claude-opus-5-8, the latest opus (since "), f"mh --status's lines: {lines}")
dtab.load_config = lambda *a: named
ok(driver.model_lines() == [], "mh --status: no line on a family while the entry in effect names a model")
dtab.load_config = lambda *a: entry
good = dtab.MODEL_STATE.read_text()
for bad in ("[]", "{not json", '{"claude-code": []}', '{"claude-code": {"opus": "claude-opus-5-7"}}'):
    dtab.MODEL_STATE.write_text(bad)
    ok(dtab.model_state() == {} and driver.model_lines() == [], f"a state file of another shape counts as empty: {bad}")
gives("claude-opus-5-8")
cfg, _, err = captured(dtab.latest_model, entry, "claude-code", run_dir(12))
ok(cfg["model"] == "claude-opus-5-8" and err == F + "The latest opus, via claude-code: claude-opus-5-8\n" and state()["claude-code"]["opus"]["model"] == "claude-opus-5-8",
   f"a state file of another shape stops no run, and the next answer writes it anew: {err!r}")
dtab.MODEL_STATE.write_text('{"claude-code": {"opus": {"model": "claude-opus-5-8", "since": "then"}}}')
ok(driver.model_lines() == [], "mh --status: a time that cannot be read gives no line, and no error")
dtab.MODEL_STATE.write_text(good)
dtab.load_config = real_load
dtab.ask_claude_code, dtab.ask_api = real_cc, real_api

# The question itself: Claude Code's reply names the model that answered; the API's list gives the newest
class Reply:
    def __init__(self, out, code=0):
        self.stdout, self.stderr, self.returncode = json.dumps(out), "", code
real_run, sent = subprocess.run, []
def replies(out, code=0):
    def run(command, **kw):
        sent.append((command, kw))
        return Reply(out, code)
    subprocess.run = run
def asking(fn, family="opus"):
    try:
        return fn(family)
    except dtab.MapHubError as e:
        return e
replies({"subtype": "success", "is_error": False, "modelUsage": {"claude-opus-5-6": {}}})
command, kw = (asking(dtab.ask_claude_code), sent[-1])[1]
ok(asking(dtab.ask_claude_code) == "claude-opus-5-6" and command[command.index("--model") + 1] == "opus"
   and command[command.index("--tools") + 1] == "" and "ANTHROPIC_API_KEY" not in kw["env"], "Claude Code: the family's name sent, the model that answered returned")
replies({"subtype": "success", "is_error": False, "modelUsage": {"claude-sonnet-5-6": {}}})
ok("names claude-sonnet-5-6, not one model of opus" in str(asking(dtab.ask_claude_code)), "Claude Code: an answer from another family is refused")
replies({"subtype": "success", "is_error": False})
ok("names no model" in str(asking(dtab.ask_claude_code)), "Claude Code: a reply that names no model is refused")
replies({"subtype": "error", "is_error": True, "result": "You've hit your weekly limit"}, 1)
ok(dtab.USAGE_LIMIT.search(str(asking(dtab.ask_claude_code))), "Claude Code: a failed request keeps its message")
subprocess.run = real_run
class Listed:
    def __init__(self, id, created_at):
        self.id, self.created_at = id, created_at
class Client:
    listed = [Listed("claude-opus-5-5", dt.datetime(2026, 9, 1)), Listed("claude-opus-5-6", dt.datetime(2026, 12, 1)),
              Listed("claude-sonnet-5-6", dt.datetime(2026, 12, 2)), Listed("claude-opus-4-8", dt.datetime(2026, 5, 1))]
    @property
    def models(self):
        return self
    def list(self):
        if Client.listed is None:
            raise dtab.anthropic.AnthropicError("no key")
        return iter(Client.listed)
real_client, dtab.anthropic.Anthropic = dtab.anthropic.Anthropic, Client
ok(asking(dtab.ask_api) == "claude-opus-5-6" and asking(dtab.ask_api, "sonnet") == "claude-sonnet-5-6", "the API: the newest model of the family in the list")
ok("holds no model of haiku" in str(asking(dtab.ask_api, "haiku")), "the API: a family with no model in the list")
Client.listed = None
ok("the API's list of models: no key" in str(asking(dtab.ask_api)), "the API: an error of the client keeps its message")
dtab.anthropic.Anthropic, dtab.MODEL_STATE = real_client, real_state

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
