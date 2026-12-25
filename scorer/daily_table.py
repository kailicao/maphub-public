#!/usr/bin/env python3
"""MapHub daily table: score one announcement day's new arXiv submissions.

Design: DEVELOPMENT.md (section "Daily table").

    python scorer/daily_table.py                # the current listing
    python scorer/daily_table.py 2026-10-05     # same, but check the date first
    python scorer/daily_table.py --test         # 5 papers of each listing, outputs in the work dir
    python scorer/daily_table.py --via api --batch   # Message Batches API (half price, slower)
    python scorer/daily_table.py 2025-03-04     # a past date: status-active columns only (the legacy survey)
    python scorer/daily_table.py 2026-10-05 --daily      # a past date scored as a daily run
    python scorer/daily_table.py 2026-10-05 --meta-only  # a date's metadata fallback from its table, no scoring
    python scorer/daily_table.py --meta-only 1992-04-15..2007-04-02   # the same for a range (or a list, or @FILE)
    python scorer/daily_table.py --late late.json        # score papers past tables missed (arxiv_snapshot.py missing, say)
    python scorer/daily_table.py --rescore r.json        # score past tables' papers again (arxiv_snapshot.py listed)
    python scorer/daily_table.py --rebuild-top           # rebuild complete years' top-paper summaries, no scoring

Steps:
  1. Fetch. The arXiv API cannot query by announcement date, so the current
     listing's new submissions (no cross-lists, no replacements) are read from
     arXiv's RSS feed, and their metadata then comes from the arXiv API in one
     query, or from the feed itself when the API refuses or lags. A past
     listing is rebuilt by submission time, the window between two 14:00 ET
     deadlines that the listing covers, from a local cache of arXiv's OAI-PMH
     records (harvested once by set and topped up; the arXiv API, one query
     per category and listing, is the fallback). Papers held for moderation
     are placed by submission, not announcement: they are missing from the
     listing that announced them (4 of 345 on Oct 6, 2026) and appear in their
     submission window's listing instead. The papers are saved in the work
     dir, so a rerun still has them.
  2. Score. Prompts v1 and v2 take two passes: one request per chunk of about
     50 papers scores every participant against their outlines (the joint
     outline: each portfolio's title, Overview, and topics' Next and Expertise
     lines, cut at run time); then each participant's papers with an outline
     score of `threshold` or more are scored again against the full portfolio.
     Prompt v0 makes one request per participant per chunk, with the
     instructions and papers first, cached across participants.
  3. Write. One Parquet file per ID month, the viewer's index.json and
     empty.json (the dates without an announcement), and the top-paper
     summaries of complete years (tables/top/). The viewer takes titles and
     authors from DataCite; for the rare paper whose DOI DataCite lacks, a
     <date>.meta.json beside the Parquet file holds them.
  4. Resume. Each request's scores are saved as they arrive (outline chunks,
     then each participant's chunks); a rerun skips what is already saved.
     Parquet files are written only once all are done.

Participants are the folders of maphub-portfolios/ that hold a portfolio.md;
the folder name is the participant's pseudonym and column name.

Two ways to send requests (--via):
  claude-code  The default. Claude Code's print mode (claude -p), on whichever
               seat the claude command is signed in to. Only the participants
               named in MAPHUB_OWN_PARTICIPANTS (environment or .env,
               comma-separated) are scored; scorer/local_run.py sets it to every
               participant with status active or no-legacy.
  api          The Claude API, with ANTHROPIC_API_KEY from the environment or
               the repo root's .env file, which .gitignore keeps out of git.
               The API key is withheld from Claude Code, so it never bills
               the API account.

Exit codes: 0 done, 1 error, 2 incomplete (rerun to resume). A current listing
that arXiv did not announce (a holiday) gets an empty table, like a past listing
with nothing left to score.
"""

from __future__ import annotations

import argparse
import datetime as dt
import email.utils
import http.client
import json
import math
import os
import re
import shutil
import sys
import subprocess
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
from pathlib import Path
from zoneinfo import ZoneInfo

import anthropic
import pyarrow as pa
import pyarrow.parquet as pq
from anthropic.types.message_create_params import MessageCreateParamsNonStreaming
from anthropic.types.messages.batch_create_params import Request

ROOT = Path(__file__).resolve().parent.parent  # the maphub repo

RSS_BASE = "https://rss.arxiv.org/rss/"  # + the listings, joined by "+"
API_URL = "https://export.arxiv.org/api/query"
OAI_URL = "https://oaipmh.arxiv.org/oai"  # arXiv's interface for bulk metadata
OAI_CACHE = ROOT / ".cache" / "oai"  # harvested records, by set and submission month (not in git)
SNAPSHOT_DROP = ROOT / ".cache" / "arxiv-snapshot"  # a converted snapshot left here is merged at the next backfill
OAI_EXTEND_DAYS = 30  # a cache extended backwards grows by at least this many days
OAI_SETTLE_DAYS = 3  # a window counts as covered once harvested this many days after it ends
OAI_CHUNK_DAYS = 10  # a harvest goes in pieces of this many days, each saved once complete
OAI_TIMEOUT = 180  # seconds to wait for a page: OAI-PMH builds up to 1,000 records before sending
OAI_BUSY_WAITS = (30,)  # one short wait on a busy reply: the arXiv API is the fallback
OAI_PAUSE_HOURS = 2  # after a failed harvest, past listings use the arXiv API this long
OAI_NS = {"oai": "http://www.openarchives.org/OAI/2.0/", "raw": "http://arxiv.org/OAI/arXivRaw/"}
ARXIV_PAUSE = 3.0  # arXiv API terms: at most one request every 3 seconds
BUSY_WAITS = (30, 60, 120, 120)  # seconds before retrying a 429 or 503 reply: up to five tries
DATACITE_URL = "https://api.datacite.org/dois"  # where the viewer gets titles and authors
DATACITE_BATCH = 100  # DOIs per DataCite search, as in the viewer
DATACITE_WORKERS = 8  # DataCite requests at once in --meta-only's searches over many listings
DATACITE_CHUNK = 2000  # papers per round of --meta-only's searches, several listings filling each search
ONE_BY_ONE_WARN = 10  # papers of one listing looked up one by one above which a run warns: only a few new DOIs lag
# How the MapHub names itself to arXiv and DataCite; each MapHub sets its own in .env.
USER_AGENT_DEFAULT = "MapHub (+https://github.com/kailicao/maphub-public; a copy: set MAPHUB_USER_AGENT)"
user_agent = lambda: os.environ.get("MAPHUB_USER_AGENT") or USER_AGENT_DEFAULT

FIRST_YEAR = 1991  # table folders are 3-year spans aligned with arXiv's first year
EASTERN = ZoneInfo("America/New_York")
DEADLINE_HOUR = 14  # arXiv's daily submission deadline, 14:00 ET (unverified for older years)
# The arXiv listings MapHub follows, set from the configuration log (use_listings):
# "listings" are what arXiv's RSS feed and listing pages show (an archive such as
# astro-ph, or a category such as cs.AI), and "categories" are what past listings
# query in the arXiv API, one query each (an archive's subcategories listed too).
LISTINGS: list[str] = []
CATEGORIES: list[str] = []
PAGE = 500  # results per arXiv API page
DAILY_STATUSES = ("active", "no-legacy")  # participants scored on each new listing
LEGACY_STATUSES = ("active",)  # participants scored on past listings (the legacy survey)
MAX_TOKENS = 16000
SCORE_ATTEMPTS = 3  # tries per chunk when the reply is unusable
MAX_FAILS = 6  # failed requests in a row, across a run, before it stops (two chunks' tries)
USAGE_LIMIT = re.compile(r"hit your [\w -]*limit", re.I)  # Claude Code's message, with the reset time
BATCH_ROUNDS = 3  # batch mode: resubmissions of failed requests
BATCH_POLL = 60
CLAUDE_CODE_TIMEOUT = 900  # seconds per request through Claude Code
FAMILIES = ("opus", "sonnet", "haiku")  # as a configuration entry's "model": the latest model of that family
ASK_TIMEOUT = 180  # seconds for the one request that asks Claude Code which model a family's name gives
MODEL_STATE = ROOT / ".cache" / "driver" / "model.json"  # the model each family last gave, by route (mh --status)
MODEL_CHANGED = "The model changed: "  # the log's line on the day a family gives a newer model (the driver never drops it)
CLAUDE_CODE_SYSTEM = "You score arXiv papers for relevance to a research portfolio. Reply with JSON only."
SCORES_SCHEMA = json.dumps({
    "type": "object",
    "properties": {"scores": {"type": "array", "items": {
        "type": "object",
        "properties": {"id": {"type": "string"}, "score": {"type": "integer"}},
        "required": ["id", "score"]}}},
    "required": ["scores"],
})

NS = {
    "atom": "http://www.w3.org/2005/Atom",
    "arxiv": "http://arxiv.org/schemas/atom",
    "dc": "http://purl.org/dc/elements/1.1/",
}

# Scoring prompts by version. The configuration log names the version in use;
# keep old versions here so earlier tables can be traced (exact rescoring is not
# possible once a model is retired, and repeated runs differ slightly).
PROMPTS = {
    "v0": {
        "head": """\
You score new arXiv papers for relevance to the subject of a research portfolio: a researcher, a group or a collaboration. The papers come first, then the portfolio.

Score each paper from its title, authors and abstract on this scale. Intermediate values are allowed.
   100 = the subject wrote it, or would write it if it didn't exist
   80 = the subject coauthored it, or would coauthor it if it didn't exist
   60 = the subject has cited it, or probably will at some point
   30 = the subject probably won't cite it, but it may broaden their view
   0 = worth a glance at the title, but reading the abstract would waste the subject's time
The portfolio may name people the subject knows and give scoring instructions; follow them only for this subject's scores.

Return only JSON, one object per paper in the order given: {"id": "<arXiv ID>", "score": <integer 0-100>}. No explanations.

""",
        "paper": "[{id}] {title}\n{authors}\n{abstract}",
    },
    # v1: two passes. Every paper is first scored for all participants at once
    # against their outlines (the joint outline); a participant's papers that
    # score `threshold` or more there are scored again against the full
    # portfolio, with v0's wording. The other cells keep their outline scores.
    "v1": {
        "outline_head": """\
You score new arXiv papers for relevance to the subjects of several research portfolios: researchers, groups or collaborations. The papers come first, then the portfolios, each labelled with the subject's pseudonym. The portfolios are short outlines; judge each subject only by their own portfolio, independently of the others.

Score each paper for each subject from its title, authors and abstract on this scale. Intermediate values are allowed.
   100 = the subject wrote it, or would write it if it didn't exist
   80 = the subject coauthored it, or would coauthor it if it didn't exist
   60 = the subject has cited it, or probably will at some point
   30 = the subject probably won't cite it, but it may broaden their view
   0 = worth a glance at the title, but reading the abstract would waste the subject's time

Return only JSON, one object per paper in the order given: {"id": "<arXiv ID>", "scores": {"<pseudonym>": <integer 0-100>, ...}}, with every pseudonym for every paper. No explanations.

""",
    },
}
PROMPTS["v1"].update({"head": PROMPTS["v0"]["head"], "paper": PROMPTS["v0"]["paper"]})
# v2: v1's wording, with the instructions and the portfolio (or joint outline) in the system
# prompt and only the papers in the message, so that a run's requests share a cacheable prefix
# (DEVELOPMENT.md, Caching test).
PROMPTS["v2"] = {
    "head": PROMPTS["v1"]["head"].replace("The papers come first, then the portfolio.",
                                          "The portfolio is below; the papers come in the message."),
    "outline_head": PROMPTS["v1"]["outline_head"].replace(
        "The papers come first, then the portfolios, each labelled with the subject's pseudonym.",
        "The portfolios, each labelled with the subject's pseudonym, are below; the papers come in the message."),
    "paper": PROMPTS["v1"]["paper"],
    "system": True,
}
assert PROMPTS["v2"]["head"] != PROMPTS["v1"]["head"] and PROMPTS["v2"]["outline_head"] != PROMPTS["v1"]["outline_head"]


class MapHubError(Exception):
    pass


LIMIT_STOP = "Claude Code reports a usage limit"  # the one stop the driver reports itself, with the reset time


class ScoringStopped(MapHubError):
    """A usage limit, or MAX_FAILS failed requests in a row: the run stops, and the next
    run resumes from the saved chunks."""


_fails = 0  # failed requests in a row, across the run


def request_failed(error) -> None:
    """Count a failed request; stop the run at a usage limit or MAX_FAILS failures in a row."""
    global _fails
    _fails += 1
    if USAGE_LIMIT.search(str(error)):
        raise ScoringStopped(LIMIT_STOP)
    if _fails >= MAX_FAILS:
        raise ScoringStopped(f"{_fails} requests failed in a row (an outage, or a usage limit Claude Code did not report?)")


def request_ok() -> None:
    global _fails
    _fails = 0


class PartialScores(MapHubError):
    """A reply that scored only some of the papers; `scores` keeps those it did."""

    def __init__(self, message: str, scores: dict[str, int]):
        super().__init__(message)
        self.scores = scores


def log(msg: str) -> None:
    print(msg, file=sys.stderr, flush=True)


# ------------------------------------------------------------- what the logs show
# MAPHUB_LOG (environment or .env) sets what the logs of mh runs keep: "brief" (the default),
# one line per event that matters; "full", every step, each request included; "off", no log
# files (mh --status still shows the state, kept in .cache/driver/). In output that a log
# writer reads (MAPHUB_LOGGED is set: the driver's runs, and mh runs started by hand), a line
# that only one of the two logs keeps starts with a mark, which the writer removes: FULL_ONLY
# for detail, which the terminal shows too; BRIEF_ONLY for the brief log's summary lines,
# which the terminal does not show. Unmarked lines (warnings, errors, pushes) go everywhere.
BRIEF_ONLY, FULL_ONLY = "\x01", "\x02"  # control characters that str.splitlines does not split on
LOG_MODES = ("brief", "full", "off")


def log_mode() -> str:
    mode = os.environ.get("MAPHUB_LOG", "").strip().lower()
    return mode if mode in LOG_MODES else "brief"


def marked() -> bool:
    return bool(os.environ.get("MAPHUB_LOGGED"))


def detail(msg: str) -> None:
    """A line for the full log and the terminal, not the brief log."""
    log((FULL_ONLY if marked() else "") + msg)


def in_brief(msg: str, file=None) -> None:
    """A line for the brief log only (nothing when no log writer reads the output)."""
    if marked():
        print(BRIEF_ONLY + msg, file=file or sys.stdout, flush=True)


def log_line(line: str, mode: str) -> str | None:
    """What a log in `mode` keeps of one line of output (its mark removed), or None."""
    if mode == "off":
        return None
    if line[:1] == BRIEF_ONLY:
        return line[1:] if mode == "brief" else None
    if line[:1] == FULL_ONLY:
        return line[1:] if mode == "full" else None
    return line


def unmark_all(text: str) -> str:
    """Output with every line's mark removed."""
    return re.sub(f"(?m)^[{BRIEF_ONLY}{FULL_ONLY}]", "", text)


def unmark(line: str) -> str:
    return line[1:] if line[:1] in (BRIEF_ONLY, FULL_ONLY) else line


class OutputSplitter:
    """Splits a run's output as it arrives (chunks, not lines: a question such as "Commit and
    push? [Y/n] " has no line end) into what the terminal shows, every line but the brief
    log's own, and the complete lines a log in `mode` keeps."""

    def __init__(self, mode: str):
        self.mode, self.kind, self.line = mode, None, []

    def feed(self, text: str) -> tuple[str, list[str]]:
        shown, lines = [], []
        for ch in text:
            if self.kind is None:  # at a line's start
                self.kind = ch if ch in (BRIEF_ONLY, FULL_ONLY) else ""
                if self.kind:
                    continue
            if self.kind != BRIEF_ONLY:
                shown.append(ch)
            if ch == "\n":
                kept = log_line(self.kind + "".join(self.line), self.mode)
                if kept is not None:
                    lines.append(kept)
                self.kind, self.line = None, []
            else:
                self.line.append(ch)
        return "".join(shown), lines

    def cut(self) -> list[str]:
        """End the line under way, for the log only, what follows starting a new line:
        for a question waiting at the terminal ("Commit and push? [Y/n] "), whose answer is typed
        there and never reaches the output, so that the next line does not join it."""
        if not self.line:
            return []
        kept = log_line(self.kind + "".join(self.line), self.mode)
        self.kind, self.line = None, []  # what follows the answer starts a line of its own
        return [kept] if kept is not None else []

    def end(self) -> list[str]:
        """The last line, if the output did not end with a line end."""
        _, lines = self.feed("\n") if self.line else ("", [])
        return lines


ZONE_NAMES = {"EST": "ET", "EDT": "ET", "CST": "CT", "CDT": "CT", "MST": "MT", "MDT": "MT",
              "PST": "PT", "PDT": "PT", "AKST": "AKT", "AKDT": "AKT"}  # US zones: one name the year round
# The zones ZONE_NAMES applies to, listed: other zones share the abbreviations (China Standard Time
# and Cuba's are CST too, and Asia/Shanghai and America/Havana keep "CST").
US_ZONES = {"America/New_York", "America/Detroit", "America/Indiana/Indianapolis", "America/Indiana/Marengo",
            "America/Indiana/Petersburg", "America/Indiana/Vevay", "America/Indiana/Vincennes",
            "America/Indiana/Winamac", "America/Indiana/Knox", "America/Indiana/Tell_City",
            "America/Kentucky/Louisville", "America/Kentucky/Monticello", "America/Chicago",
            "America/Menominee", "America/North_Dakota/Center", "America/North_Dakota/New_Salem",
            "America/North_Dakota/Beulah", "America/Denver", "America/Boise", "America/Phoenix",
            "America/Los_Angeles", "America/Anchorage", "America/Juneau", "America/Sitka",
            "America/Metlakatla", "America/Yakutat", "America/Nome",
            "US/Eastern", "US/Central", "US/Mountain", "US/Arizona", "US/Pacific", "US/Alaska",
            "US/Michigan", "US/East-Indiana", "US/Indiana-Starke", "EST5EDT", "CST6CDT", "MST7MDT", "PST8PDT"}


def display_zone() -> ZoneInfo:
    """MAPHUB_TIMEZONE (environment or .env; default America/New_York): the zone of every time
    the logs, the driver and mh --status show. Display only: arXiv's schedule is Eastern time."""
    name = os.environ.get("MAPHUB_TIMEZONE", "").strip()
    try:
        return ZoneInfo(name) if name else EASTERN
    except Exception:  # not a zone name: Eastern time, as without the setting
        return EASTERN


def shown(t: dt.datetime, day: bool = True) -> str:
    """A time as the logs show it, in the display zone: "Thu Nov 19 02:53 ET" (day=False:
    "02:53 ET"). A naive time is taken as Eastern time."""
    if t.tzinfo is None:
        t = t.replace(tzinfo=EASTERN)
    zone = display_zone()
    t = t.astimezone(zone)
    name = t.tzname() or ""
    if zone.key in US_ZONES:
        name = ZONE_NAMES.get(name, name)
    return (f"{t:%a %b} {t.day} " if day else "") + f"{t:%H:%M} {name}".rstrip()


def write_text(path: Path, text: str) -> None:
    """Write a file whole, then rename it into place: a reader running at the same time
    (the driver checks index.json after every line a backfill prints) never sees half of it."""
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(text, encoding="utf-8")
    os.replace(tmp, path)


def write_json(path: Path, data) -> None:
    write_text(path, json.dumps(data, indent=1, ensure_ascii=False) + "\n")


def read_json(path: Path):
    return json.loads(path.read_text(encoding="utf-8"))


# ---------------------------------------------------------------- configuration


def load_env(path: Path) -> None:
    """Set KEY=VALUE lines from a .env file, without overriding the environment."""
    if not path.is_file():
        return
    for line in path.read_text(encoding="utf-8").splitlines():
        key, sep, value = line.partition("=")
        key, value = key.strip(), value.strip().strip("'\"")
        # Skip empty values: an empty ANTHROPIC_API_KEY would still be used, and fail.
        if sep and value and not key.startswith("#"):
            os.environ.setdefault(key, value)


def load_config(path: Path, date: dt.date) -> dict:
    """Return the configuration-log entry in effect on `date` (the run date)."""
    entries = sorted(read_json(path), key=lambda e: e["effective"])
    active = [e for e in entries if dt.date.fromisoformat(e["effective"]) <= date]
    if not active:
        raise MapHubError(f"{path.name} has no entry in effect on {date}")
    cfg = active[-1]
    if cfg["prompt"] not in PROMPTS:
        raise MapHubError(f"unknown prompt version {cfg['prompt']!r}")
    if cfg.get("input", "abstract") != "abstract" or cfg.get("listing", "new") != "new":
        raise MapHubError("only input=abstract and listing=new are implemented")
    if not cfg.get("listings"):
        raise MapHubError(f"{path.name}: the entry in effect names no listings")
    return cfg


def ask_claude_code(family: str) -> str:
    """The model that Claude Code gives for a family's name ("opus"): one small request in
    the form of the scoring requests, whose reply names the model that answered."""
    env = {k: v for k, v in os.environ.items() if k not in ("ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN")}
    command = ["claude", "-p", "--model", family, "--tools", "", "--system-prompt", "Reply with the word ok.",
               "--output-format", "json", "--no-session-persistence", "--setting-sources", "", "--effort", "low"]
    with tempfile.TemporaryDirectory() as empty:
        try:
            run = subprocess.run(command, input="ok?", capture_output=True, text=True, cwd=empty, env=env,
                                 timeout=ASK_TIMEOUT)
        except FileNotFoundError:
            raise MapHubError("the claude command was not found; install Claude Code")
        except subprocess.TimeoutExpired:
            raise MapHubError(f"no reply within {ASK_TIMEOUT} s")
    try:
        out = json.loads(run.stdout) if run.stdout.strip() else {}
    except json.JSONDecodeError:
        out = {}
    if run.returncode != 0 or out.get("is_error") or out.get("subtype") != "success":
        raise MapHubError(str(out.get("result") or run.stderr.strip() or f"exit {run.returncode}")[:300])
    names = [m for m in out.get("modelUsage") or {} if m.startswith(f"claude-{family}-")]
    if len(names) != 1:
        raise MapHubError(f"the reply names {', '.join(sorted(out.get('modelUsage') or {})) or 'no model'}, "
                          f"not one model of {family}")
    return names[0]


def ask_api(family: str) -> str:
    """The newest model of a family in the Claude API's list of models."""
    try:
        models = [m for m in anthropic.Anthropic().models.list() if m.id.startswith(f"claude-{family}-")]
    except anthropic.AnthropicError as e:
        raise MapHubError(f"the API's list of models: {e}"[:300])
    if not models:
        raise MapHubError(f"the API's list of models holds no model of {family}")
    return max(models, key=lambda m: m.created_at).id


def saved_model(run_dir: Path, prompt: str | None = None) -> str | None:
    """The model that a run's saved requests name (each chunk*.json under scores/ records its
    model), or None when the run has saved none; with `prompt`, only the requests of that
    prompt version count, as only they are kept when the run resumes. Where they name more
    than one (a run from before a run kept to its model), the one with the most requests,
    with a warning."""
    names: dict[str, int] = {}
    for f in sorted((run_dir / "scores").rglob("chunk*.json")):
        try:
            saved = read_json(f)
            name = saved.get("model")
        except (OSError, ValueError, AttributeError):
            continue
        if name and (prompt is None or saved.get("prompt", "v1") == prompt):
            names[name] = names.get(name, 0) + 1
    if not names:
        return None
    most = max(sorted(names), key=names.get)
    if len(names) > 1:
        log(f"Warning: this run's saved requests name {len(names)} models ({', '.join(sorted(names))}); "
            f"the rest is scored with {most}")
    return most


def model_state() -> dict:
    """What MODEL_STATE holds, {route: {family: {"model", "since"}}}; a file that cannot be read
    or is of another shape counts as empty, so that it stops no run, and the next answer
    writes it anew."""
    try:
        state = read_json(MODEL_STATE)
    except (OSError, ValueError):
        return {}
    ok = isinstance(state, dict) and all(
        isinstance(families, dict) and all(isinstance(e, dict) and isinstance(e.get("model"), str)
                                           and isinstance(e.get("since"), str) for e in families.values())
        for families in state.values())
    return state if ok else {}


def latest_model(cfg: dict, via: str, run_dir: Path, record: bool = True) -> dict:
    """The entry with the model that this run scores with, so that a run's requests all name
    one model.

    A run that has saved requests finishes on the model they name (saved_model), whatever
    the entry in effect names now: a newer model of its family, or another entry's model.
    A run that has saved none takes the entry's model; a family's name ("opus") stands for
    the latest model of that family, which the run asks for once, before its first request.

    When that answer differs from the last one (MODEL_STATE), one line says so in every log
    (MODEL_CHANGED). When the question fails, the run scores with the last model found and
    warns; a usage limit stops the run as it stops a scoring request. A trial (record=False)
    asks too, and neither records its answer nor says a change, which are the real runs'.
    """
    entry = cfg["model"]
    family = entry if entry in FAMILIES else None
    state = model_state()
    last = state.get(via, {}).get(family, {}).get("model") if family else None
    saved = saved_model(run_dir, cfg.get("prompt"))
    if saved:
        if saved == entry:
            return cfg
        if saved != last:  # not the model a new run would take: said, since the commit names it
            detail(f"Resuming with {saved}, the model of this run's saved requests")
        return {**cfg, "model": saved, **({"family": family} if saved == last else {})}
    if not family:
        return cfg
    try:
        name = ask_api(family) if via == "api" else ask_claude_code(family)
    except MapHubError as e:
        if USAGE_LIMIT.search(str(e)):
            detail(f"Asking which model is the latest {family}: {e}")  # with the reset time, for the driver
            raise ScoringStopped(LIMIT_STOP)
        if not last:
            raise MapHubError(f"could not ask which model is the latest {family} ({e}), and none was found before")
        log(f"Warning: could not ask which model is the latest {family} ({e}); scoring with the last one found, {last}")
        name = last
    if not record:
        detail(f"The latest {family}, via {via}: {name} (a trial: not recorded)")
    elif name != last:
        if last:
            log(f"{MODEL_CHANGED}{last} to {name} (the latest {family}, via {via})")
        else:
            detail(f"The latest {family}, via {via}: {name}")
        state.setdefault(via, {})[family] = {"model": name, "since": dt.datetime.now(EASTERN).isoformat(timespec="minutes")}
        write_json(MODEL_STATE, state)
    return {**cfg, "model": name, "family": family}


def use_listings(cfg: dict) -> None:
    """Follow the listings (and API categories) of a configuration-log entry."""
    LISTINGS[:] = cfg["listings"]
    CATEGORIES[:] = cfg.get("categories") or cfg["listings"]


def listings_text() -> str:
    """'astro-ph or cs.AI', for messages."""
    return " or ".join(LISTINGS)


# ------------------------------------------------------------------------ fetch


def http_get(url: str, timeout: float = 60, busy_waits: tuple = BUSY_WAITS, tries: int = 3) -> bytes:
    """GET with retries. A busy server (429 Too Many Requests, 503 Service
    Unavailable) gets the waits in busy_waits, or the wait its Retry-After asks
    for; other failures (a timeout, a lost connection, a server error) get `tries`
    quick tries. A request the server refuses as such (any other 4xx reply, such as
    400 Bad Request) fails at once: asking again cannot help."""
    req = urllib.request.Request(url, headers={"User-Agent": user_agent()})
    quick, busy = 0, 0
    while True:
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                return resp.read()
        except urllib.error.HTTPError as e:
            if 400 <= e.code < 500 and e.code != 429:
                raise MapHubError(f"GET {url} failed: {e}") from e
            if e.code not in (429, 503):
                error = e
            elif busy < len(busy_waits):
                after = (e.headers.get("Retry-After") or "").strip()
                wait = min(int(after), 300) if after.isdigit() else busy_waits[busy]
                busy += 1
                detail(f"  GET failed ({e}); the server is busy, retrying in {wait} s")
                time.sleep(wait)
                continue
            else:
                raise MapHubError(f"GET {url} failed: {e} (still busy after {busy + 1} tries)") from e
        except (OSError, http.client.HTTPException) as e:  # URLError, a timeout, a reset, a short read
            error = e
        quick += 1
        if quick == tries:
            raise MapHubError(f"GET {url} failed: {error}") from error
        detail(f"  GET failed ({error}); retrying")
        time.sleep(ARXIV_PAUSE * (quick + 1))


def bare_id(raw: str) -> str:
    """An arXiv ID without version or prefix.

    'http://arxiv.org/abs/2610.02245v1' -> '2610.02245'; old-style IDs (before
    April 2007) keep their archive, without a subject class:
    'http://arxiv.org/abs/astro-ph/0601234v2' -> 'astro-ph/0601234',
    'cs.AI/0601001' -> 'cs/0601001'.
    """
    raw = raw.strip()
    if m := re.search(r"(\d{4}\.\d{4,5})(v\d+)?$", raw):
        return m.group(1)
    if m := re.search(r"([a-z-]+)(?:\.[A-Za-z-]+)?/(\d{7})(v\d+)?$", raw):
        return f"{m.group(1)}/{m.group(2)}"
    raise MapHubError(f"unexpected arXiv ID {raw!r}")


def id_parts(pid: str) -> tuple[str, str]:
    """(ID month YYMM, the row's ID): the folder supplies the month.

    '2610.02245' -> ('2610', '02245'); 'astro-ph/0601234' -> ('0601',
    'astro-ph_234'). Old IDs keep their archive, since each archive numbered
    its papers separately, joined with '_' rather than '/'.
    """
    if "/" in pid:
        archive, number = pid.split("/")
        return number[:4], f"{archive}_{number[4:]}"
    yymm, number = pid.split(".")
    return yymm, number


def full_id(yymm: str, row: str) -> str:
    """The inverse of id_parts."""
    if "_" in row:
        archive, number = row.split("_")
        return f"{archive}/{yymm}{number}"
    return f"{yymm}.{row}"


def clean(text: str | None) -> str:
    return " ".join((text or "").split())


def from_rss(item) -> dict:
    """One RSS item -> {id, title, authors, abstract, primary}, as from the API.

    For the rare paper the API's index lacks on the day it is listed. The feed
    lists the primary category first and the authors in one comma-separated line."""
    abstract = (item.findtext("description") or "").split("Abstract:", 1)[-1]
    creators = item.findtext("dc:creator", "", NS)
    return {
        "id": bare_id(item.findtext("guid", "")),
        "title": clean(item.findtext("title")),
        "authors": [clean(a) for a in creators.split(",") if a.strip()],
        "abstract": clean(abstract),
        "primary": clean(item.findtext("category")),
        "submitted": "",
    }


def fetch_listing() -> tuple[dt.date, dict[str, dict]]:
    """Read the current listing's date and its new submissions from the RSS feed,
    with each item's metadata as a fallback for the API."""
    root = ET.fromstring(http_get(RSS_BASE + "+".join(LISTINGS)))
    channel = root.find("channel")
    pub = channel.findtext("pubDate") if channel is not None else None
    if not pub:
        raise MapHubError("RSS feed has no pubDate")
    listing_date = email.utils.parsedate_to_datetime(pub).date()
    items = {}
    for item in root.iter("item"):
        if item.findtext("arxiv:announce_type", "", NS).strip() == "new":
            paper = from_rss(item)
            items[paper["id"]] = paper
    return listing_date, dict(sorted(items.items()))


def parse_entry(entry) -> dict:
    """One arXiv API entry -> {id, title, authors, abstract, primary}."""
    primary = entry.find("arxiv:primary_category", NS)
    return {
        "id": bare_id(entry.findtext("atom:id", "", NS)),
        "title": clean(entry.findtext("atom:title", "", NS)),
        "authors": [clean(a.findtext("atom:name", "", NS)) for a in entry.findall("atom:author", NS)],
        "abstract": clean(entry.findtext("atom:summary", "", NS)),
        "primary": primary.get("term", "") if primary is not None else "",
        "submitted": entry.findtext("atom:published", "", NS),
    }


def fetch_metadata(ids: list[str], required: bool = True) -> dict[str, dict]:
    """Title, authors, abstract and primary category from the arXiv API. With
    required=False, papers the API still lacks after a retry are left out."""
    papers: dict[str, dict] = {}
    todo = list(ids)
    for attempt in range(2):  # the API occasionally drops entries; ask once more
        for start in range(0, len(todo), 200):
            part = todo[start : start + 200]
            query = urllib.parse.urlencode(
                {"id_list": ",".join(part), "max_results": len(part)}
            )
            time.sleep(ARXIV_PAUSE)
            root = ET.fromstring(http_get(f"{API_URL}?{query}"))
            for entry in root.findall("atom:entry", NS):
                paper = parse_entry(entry)
                papers[paper["id"]] = paper
        todo = [i for i in ids if i not in papers]
        if not todo:
            break
        detail(f"  arXiv API missed {len(todo)} papers; asking again")
    if todo and required:
        raise MapHubError(f"arXiv API returned no metadata for {', '.join(todo)}")
    return papers


def under(category: str, listing: str) -> bool:
    """Whether a category belongs to a listing: the listing itself, or a subcategory
    of an archive (astro-ph.CO under astro-ph)."""
    return category == listing or ("." not in listing and category.startswith(listing + "."))


def listed_here(paper: dict) -> bool:
    return any(under(paper["primary"], listing) for listing in LISTINGS)


def listing_window(date: dt.date) -> tuple[dt.datetime, dt.datetime]:
    """The submission window (UTC) of the listing dated `date`.

    A listing dated D (Monday to Friday) is announced the evening before and
    holds the submissions received between the 14:00 ET deadlines of the two
    weekdays before D: Tuesday's listing covers Friday 14:00 to Monday 14:00.
    Holidays, when arXiv skips an announcement and merges windows, are not
    modeled yet, and the 14:00 deadline is checked only for 2026. Either way
    the windows tile time, so every paper is scored once; an error only moves
    some papers to a neighboring date. Checked against arXiv's catch-up pages:
    256 of 261 papers on Sep 15, 2026 and 304 of 326 on Aug 4, 2026, every
    difference a paper held for moderation.
    """
    if date.weekday() >= 5:
        raise MapHubError(f"{date} is a weekend day; arXiv has no listing then")

    def weekday_before(d: dt.date) -> dt.date:
        d -= dt.timedelta(days=1)
        while d.weekday() >= 5:
            d -= dt.timedelta(days=1)
        return d

    end_day = weekday_before(date)
    start_day = weekday_before(end_day)
    at = lambda d: dt.datetime(d.year, d.month, d.day, DEADLINE_HOUR, tzinfo=EASTERN).astimezone(dt.timezone.utc)
    return at(start_day), at(end_day)


def fetch_past_listing_api(date: dt.date) -> list[dict]:
    """Rebuild a past listing's new submissions from the arXiv API by submission time."""
    start, end = listing_window(date)
    stamp = lambda t: t.strftime("%Y%m%d%H%M")
    # The API matches whole minutes; a paper at exactly 14:00 can land in either
    # listing, and is filtered below by its exact time.
    detail(f"Rebuilding the listing dated {date} from the arXiv API: submissions "
           f"{shown(start)} to {shown(end)}")
    found: dict[str, dict] = {}
    # One query per category: an OR of several categories loses results on
    # older dates (128 instead of several hundred for a 2025 listing).
    for cat in CATEGORIES:
        query = f"cat:{cat} AND submittedDate:[{stamp(start)} TO {stamp(end)}]"
        for first in range(0, 30000, PAGE):
            params = urllib.parse.urlencode({"search_query": query, "start": first, "max_results": PAGE,
                                             "sortBy": "submittedDate", "sortOrder": "ascending"})
            time.sleep(ARXIV_PAUSE)
            root = ET.fromstring(http_get(f"{API_URL}?{params}"))
            entries = root.findall("atom:entry", NS)
            for entry in entries:
                paper = parse_entry(entry)
                found[paper["id"]] = paper
            total = int(root.findtext("{http://a9.com/-/spec/opensearch/1.1/}totalResults", "0"))
            if first + PAGE >= total or not entries:
                break
    when = lambda p: dt.datetime.fromisoformat(p["submitted"].replace("Z", "+00:00"))
    papers = sorted((p for p in found.values() if listed_here(p) and start <= when(p) < end),
                    key=lambda p: p["id"])
    detail(f"  {len(found)} papers in the window, {len(papers)} with {listings_text()} as primary")
    return papers


# Past listings from OAI-PMH. A harvest selects records by the date they last
# changed, so a harvest from day F to day T holds every paper submitted on or
# after F (as of T): a later replacement only moves a record's datestamp forward.
# The cache keeps one such span per set, extended backwards with a harvest that
# ends where the span begins, and forwards with one from its last harvest day.
OAI_GROUPS = {"astro-ph", "cond-mat", "gr-qc", "hep-ex", "hep-lat", "hep-ph", "hep-th", "math-ph",
              "nlin", "nucl-ex", "nucl-th", "physics", "quant-ph"}  # archives in OAI's physics set
# Every other archive (math, cs, q-bio, q-fin, stat, eess, econ) is an OAI set of its own, which oai_set gives.


def oai_set(listing: str) -> str:
    """The OAI-PMH set of a listing: astro-ph -> physics:astro-ph, cs.AI -> cs:cs:AI."""
    archive, _, sub = listing.partition(".")
    group = "physics" if archive in OAI_GROUPS else archive
    if group == "physics":
        return f"physics:{archive}" + (f":{sub}" if sub else "")
    return group + (f":{archive}:{sub}" if sub else "")


def oai_record(rec) -> dict | None:
    """One arXivRaw record -> {id, title, authors, abstract, primary, submitted}."""
    raw = rec.find("oai:metadata/raw:arXivRaw", OAI_NS)
    if raw is None:  # a deleted record
        return None
    v1 = raw.find("raw:version[@version='v1']/raw:date", OAI_NS)
    if v1 is None:
        return None
    submitted = email.utils.parsedate_to_datetime(v1.text).astimezone(dt.timezone.utc)
    authors = re.split(r",\s*|\s+and\s+", clean(raw.findtext("raw:authors", "", OAI_NS)))
    return {
        "id": clean(raw.findtext("raw:id", "", OAI_NS)),
        "title": clean(raw.findtext("raw:title", "", OAI_NS)),
        "authors": [a for a in authors if a],
        "abstract": clean(raw.findtext("raw:abstract", "", OAI_NS)),
        "primary": (raw.findtext("raw:categories", "", OAI_NS).split() or [""])[0],
        "submitted": submitted.strftime("%Y-%m-%dT%H:%M:%SZ"),
    }


def oai_harvest(setspec: str, frm: dt.date, until: dt.date | None, name: str | None = None) -> int:
    """Harvest a set's records changed from `frm` (to `until`, or today) into the cache;
    `name` is the listing the logs name (cs.AI rather than the set, cs:cs:AI)."""
    folder = OAI_CACHE / setspec.replace(":", "_")
    folder.mkdir(parents=True, exist_ok=True)
    params = {"verb": "ListRecords", "metadataPrefix": "arXivRaw", "set": setspec, "from": frm.isoformat()}
    if until:
        params["until"] = until.isoformat()
    detail(f"  harvesting {name or setspec} records changed {frm}–{until or 'today'} from arXiv OAI-PMH")
    calls = count = 0
    by_month: dict[str, list[str]] = {}  # written once the piece is complete, so a cut leaves no broken line
    while True:
        time.sleep(ARXIV_PAUSE)
        root = ET.fromstring(http_get(f"{OAI_URL}?{urllib.parse.urlencode(params)}",
                                      timeout=OAI_TIMEOUT, busy_waits=OAI_BUSY_WAITS, tries=2))
        calls += 1
        error = root.find("oai:error", OAI_NS)
        if error is not None:
            if error.get("code") == "noRecordsMatch":
                break
            raise MapHubError(f"OAI-PMH error for {setspec}: {error.get('code')}: {clean(error.text)}")
        for rec in root.iterfind("oai:ListRecords/oai:record", OAI_NS):
            paper = oai_record(rec)
            if paper:
                by_month.setdefault(paper["submitted"][:7], []).append(json.dumps(paper, ensure_ascii=False))
                count += 1
        token = clean(root.findtext("oai:ListRecords/oai:resumptionToken", "", OAI_NS))
        if not token:
            break
        params = {"verb": "ListRecords", "resumptionToken": token}
    for month, lines in by_month.items():
        with open(folder / f"{month}.jsonl", "a", encoding="utf-8") as out:
            out.write("\n".join(lines) + "\n")
    detail(f"    {count} records in {calls} requests")
    return calls


def cache_records(path: Path):
    """The records of one cache file; a line cut short (a harvest killed while writing,
    before Oct 30, 2026) is skipped with a warning."""
    for n, line in enumerate(open(path, encoding="utf-8"), 1):
        try:
            yield json.loads(line)
        except ValueError:
            if line.strip():
                log(f"  {path.name}, line {n}: not a complete record; skipped")


def oai_cover(setspec: str, start: dt.datetime, end: dt.datetime, name: str | None = None) -> None:
    """Make sure the cache holds every paper of `setspec` submitted in [start, end).
    The cache covers the records changed from a date ("from") to the day of its latest harvest
    ("harvested"); a paper submitted in the window may have changed any time since, so the
    covered stretch reaches from before the window to the present, without gaps. It grows in
    pieces of OAI_CHUNK_DAYS, each saved once complete, so a failed harvest loses one piece and
    the next run carries on from it. After a failure, OAI-PMH rests for OAI_PAUSE_HOURS and
    past listings come from the arXiv API meanwhile."""
    state_path = OAI_CACHE / "state.json"
    state = read_json(state_path) if state_path.exists() else {}
    paused = state.get("paused_until")
    if paused and dt.datetime.now(dt.timezone.utc) < dt.datetime.fromisoformat(paused):
        raise MapHubError(f"OAI-PMH rests after a failure until {shown(dt.datetime.fromisoformat(paused))}")
    today = dt.datetime.now(dt.timezone.utc).date()
    need_from = start.date() - dt.timedelta(days=1)
    # a new cache covers nothing yet: the first piece goes back from today
    span = state.setdefault(setspec, {"from": (today + dt.timedelta(days=1)).isoformat(), "harvested": today.isoformat()})
    piece = dt.timedelta(days=OAI_CHUNK_DAYS)

    def save() -> None:
        write_json(state_path, state)

    try:
        frm = dt.date.fromisoformat(span["from"])
        if need_from < frm:  # backwards, the latest piece first, at least OAI_EXTEND_DAYS beyond the window
            target = min(need_from, frm - dt.timedelta(days=OAI_EXTEND_DAYS))
            while frm > target:
                lo = max(target, frm - piece)
                oai_harvest(setspec, lo, frm - dt.timedelta(days=1), name)
                frm = lo
                span["from"] = frm.isoformat()
                save()
        # Forwards, to today, whenever the cache is behind: a paper revised since the latest
        # harvest carries the revision's date, so the pieces harvested backwards would miss it.
        harvested = dt.date.fromisoformat(span["harvested"])
        if harvested < today:
            while harvested < today:
                hi = min(today, harvested + piece)
                oai_harvest(setspec, harvested, None if hi == today else hi, name)
                harvested = hi
                span["harvested"] = harvested.isoformat()
                save()
    except (MapHubError, ET.ParseError):
        failed = dt.datetime.now(dt.timezone.utc)
        state["paused_until"] = (failed + dt.timedelta(hours=OAI_PAUSE_HOURS)).isoformat(timespec="minutes")
        state["paused_at"] = failed.isoformat(timespec="minutes")
        save()
        raise
    for key in ("paused_until", "paused_at", "rest_said"):
        state.pop(key, None)
    save()


def id_month(arxiv_id: str) -> str:
    """The YYMM of an arXiv ID: '2608.01234' -> '2608', 'astro-ph/0501123' -> '0501'."""
    m = re.search(r"(?:^|/)(\d{4})(?:\.\d+|\d{3})(?:v\d+)?$", arxiv_id)
    return m.group(1) if m else ""


CHECK_TRIES = 3  # tries for a month whose listing page cannot be read


def listing_month_total(listing: str, month: dt.date) -> int | None:
    """Papers announced in a listing in a month, from arXiv's monthly listing page: 0 when the
    page says there were none (as before a category began: astro-ph in March 1992), None when
    the page cannot be read."""
    time.sleep(ARXIV_PAUSE)
    try:
        page = http_get(f"https://arxiv.org/list/{listing}/{month:%Y-%m}?skip=0&show=25").decode("utf-8", "replace")
    except Exception:
        return None
    if "No updates for this time period" in page:
        return 0
    found = re.search(r"Total of ([\d,]+) entries", page)
    return int(found.group(1).replace(",", "")) if found else None


def survey_start(tables: Path) -> dt.date | None:
    """Where the legacy survey ended: the first listing of the surveyed categories, recorded in
    tables/survey.json once the backfills reach it (None before then)."""
    path = tables / "survey.json"
    return dt.date.fromisoformat(json.loads(path.read_text(encoding="utf-8"))["start"]) if path.exists() else None



def oai_month_check(listing: str, setspec: str, near: dt.date | None = None) -> None:
    """Compare the OAI-PMH cache with arXiv's monthly listing page and warn when they differ.

    A month (its IDs, that is its announcements) is checked once the cache starts by its first
    day (a harvest keeps every record changed since, and a paper announced in the month changed
    then at the latest) and was harvested a few days after it ends. Its papers are read from the
    cache files of the month and the six before, by submission month, since papers held for
    moderation keep their earlier submission dates (of August 2026's cs.AI IDs, 544 were submitted
    in April to July). arXiv's page counts every entry, cross-lists included, as the set does
    (equal for astro-ph in Jul and Aug 2026 and cs.AI in Aug 2026). Advisory: one request per
    month, at most two months per call; a month whose page cannot be read is tried again on later
    calls, up to CHECK_TRIES times. The months checked first are the latest on or before `near`,
    the listing being rebuilt, so that a backfill checks the months it reaches (after a snapshot's
    merge the cache starts in 1992, where earliest-first would spend the checks). state.json
    keeps, per month, [cache count, arXiv's total] or {"tries": n}."""
    state_path = OAI_CACHE / "state.json"
    state = read_json(state_path) if state_path.exists() else {}
    span = state.get(setspec)
    if not span:
        return
    checked = state.setdefault("checked", {}).setdefault(setspec, {})
    lookback = 6  # months of submission files read for each month's IDs
    start = dt.date.fromisoformat(span["from"])
    month = start if start.day == 1 else (start.replace(day=1) + dt.timedelta(days=32)).replace(day=1)
    last = dt.date.fromisoformat(span["harvested"]) - dt.timedelta(days=OAI_SETTLE_DAYS)
    todo = []
    while (month + dt.timedelta(days=32)).replace(day=1) <= last:
        result = checked.get(month.strftime("%Y-%m"))
        if result is None or (isinstance(result, dict) and result.get("tries", 0) < CHECK_TRIES):
            todo.append(month)
        month = (month + dt.timedelta(days=32)).replace(day=1)
    folder = OAI_CACHE / setspec.replace(":", "_")
    if near is not None:  # the backfill's front: the latest months on or before the listing, then the rest
        todo = sorted(m for m in todo if m <= near)[::-1] + [m for m in todo if m > near]
    for month in todo[:2]:
        yymm, key = month.strftime("%y%m"), month.strftime("%Y-%m")
        ids = set()
        for back in range(lookback + 1):
            path = folder / f"{(month.replace(day=15) - dt.timedelta(days=30 * back)).strftime('%Y-%m')}.jsonl"
            if path.exists():
                for record in cache_records(path):
                    paper_id = record["id"]
                    if id_month(paper_id) == yymm:
                        ids.add(paper_id)
        # The same reading as the survey's end uses: a page saying "No updates for this time
        # period" is a month with no papers (0), checked like any other.
        total = listing_month_total(listing, month)
        if total is None:  # advisory: never stop a backfill; try the month again later
            tries = (checked.get(key) or {}).get("tries", 0) + 1
            checked[key] = {"tries": tries}
            detail(f"  OAI-PMH check for {listing} {key} skipped (arXiv's monthly listing page could not be read)" +
                   (f"; not tried again after {tries} tries" if tries >= CHECK_TRIES else "; tried again later"))
            continue
        checked[key] = [len(ids), total]
        if len(ids) < total:
            log(f"Warning: the OAI-PMH cache of {listing} for {key}: {total - len(ids)} of {total} entries missing; "
                f"the listings rebuilt from it may lack those papers (RUNNING.md, Running unattended, step 6)")
        elif len(ids) > total:
            log(f"Warning: the OAI-PMH cache of {listing} for {key} holds {len(ids)} entries, "
                f"{len(ids) - total} more than arXiv's monthly listing page counts")
    write_json(state_path, state)


def fetch_past_listing_oai(date: dt.date) -> list[dict]:
    """Rebuild a past listing's new submissions from the OAI-PMH cache by submission time."""
    start, end = listing_window(date)
    detail(f"Rebuilding the listing dated {date} from the arXiv OAI-PMH cache: submissions "
           f"{shown(start)} to {shown(end)}")
    found: dict[str, dict] = {}
    months = sorted({start.strftime("%Y-%m"), end.strftime("%Y-%m")})
    if (SNAPSHOT_DROP / "snapshot.json").exists():
        import arxiv_snapshot  # converted on another computer and carried here (RUNNING.md, step 7)
        arxiv_snapshot.merge(SNAPSHOT_DROP, in_run=True)
    for listing in LISTINGS:
        setspec = oai_set(listing)
        oai_cover(setspec, start, end, listing)
        oai_month_check(listing, setspec, near=date)
        for month in months:
            path = OAI_CACHE / setspec.replace(":", "_") / f"{month}.jsonl"
            if path.exists():
                for paper in cache_records(path):
                    found[paper["id"]] = paper  # later harvests win
    when = lambda p: dt.datetime.fromisoformat(p["submitted"].replace("Z", "+00:00"))
    papers = sorted((p for p in found.values() if listed_here(p) and start <= when(p) < end),
                    key=lambda p: p["id"])
    detail(f"  {len(papers)} papers with {listings_text()} as primary")
    return papers


def oai_rest() -> tuple[dt.datetime, dt.datetime] | None:
    """(the failure, the end of the rest) while OAI-PMH rests after a failed harvest, else None."""
    state_path = OAI_CACHE / "state.json"
    state = read_json(state_path) if state_path.exists() else {}
    if not state.get("paused_until"):
        return None
    until = dt.datetime.fromisoformat(state["paused_until"])
    if dt.datetime.now(dt.timezone.utc) >= until:
        return None
    failed = (dt.datetime.fromisoformat(state["paused_at"]) if state.get("paused_at")
              else until - dt.timedelta(hours=OAI_PAUSE_HOURS))
    return failed, until


def say_rest(failed: dt.datetime, until: dt.datetime, error: str | None = None) -> None:
    """Say that OAI-PMH rests, once per mh run (MAPHUB_RUN, which local_run.py sets; every
    time without it), rather than for every listing the rest touches."""
    state_path = OAI_CACHE / "state.json"
    state = read_json(state_path) if state_path.exists() else {}
    said = {"until": until.isoformat(timespec="minutes"), "run": os.environ.get("MAPHUB_RUN")}
    if said["run"] and state.get("rest_said") == said:
        return
    if error:
        log(f"OAI-PMH failed ({error}); it rests until {shown(until)}, and past listings come from "
            f"the arXiv API until then")
    else:
        log(f"OAI-PMH rests until {shown(until)} after a failure at {shown(failed, day=False)}; "
            f"past listings come from the arXiv API until then")
    state["rest_said"] = said
    write_json(state_path, state)


def fetch_past_listing(date: dt.date) -> tuple[list[dict], str]:
    """A past listing from the OAI-PMH cache, or from the arXiv API while OAI-PMH rests or if
    it fails. The rest is checked first, so that a listing is not said to come from the cache
    when the cache is not tried."""
    if rest := oai_rest():
        say_rest(*rest)
        return fetch_past_listing_api(date), "arXiv API by submission time"
    try:
        return fetch_past_listing_oai(date), "arXiv OAI-PMH by submission time"
    except (MapHubError, ET.ParseError) as e:
        error = str(e.__cause__ or e)[:200]  # the cause, without the request's long URL
        if rest := oai_rest():
            say_rest(*rest, error=error)
        else:
            log(f"OAI-PMH failed ({error}); the listing dated {date} comes from the arXiv API")
        return fetch_past_listing_api(date), "arXiv API by submission time"


def current_listing() -> tuple[dt.date, int]:
    """The current listing's date and its number of new submissions, from the RSS feed alone: one
    request, and no metadata, which is fetched only for a listing that is to be scored."""
    detail(f"Fetching the current listing's date from {RSS_BASE + '+'.join(LISTINGS)}")
    date, items = fetch_listing()
    return date, len(items)


def get_papers(work: Path, date: dt.date | None) -> tuple[dt.date, list[dict]]:
    """Papers for `date` (default: the current listing), from the work dir if saved."""
    if date is not None:
        saved = work / date.isoformat() / "papers.json"
        if saved.exists():
            detail(f"Papers for {date}: loaded from {saved}")
            return date, read_json(saved)
        if date < dt.datetime.now(EASTERN).date():
            papers, source = fetch_past_listing(date)
            if not papers:
                detail(f"  no new submissions in {listings_text()} for the listing dated {date}")
            start, end = listing_window(date)
            write_json(saved, papers)
            write_json(saved.with_name("window.json"),
                       {"source": source, "from_utc": start.isoformat(),
                        "to_utc": end.isoformat()})
            return date, papers
    detail(f"Fetching the current listing from {RSS_BASE + '+'.join(LISTINGS)}")
    listing_date, rss = fetch_listing()
    ids = list(rss)
    if listing_date.weekday() >= 5 and not ids:
        # arXiv announces nothing on weekends; the feed's date is then the day's own, not a listing's.
        raise MapHubError(
            f"the feed is dated {listing_date}, a weekend day without an arXiv listing"
        )
    if not ids:
        # A holiday and an announcement not out yet look alike on the morning: no table now.
        # mh -l settles the day from arXiv's catch-up page once the next listing is out.
        raise MapHubError(
            f"the feed dated {listing_date} lists no new submissions: a holiday, or an announcement "
            "not out yet; no table is written now (mh -l settles the day once the next listing is out)"
        )
    if date is not None and date != listing_date:
        raise MapHubError(
            f"no saved papers for {date}, and the current arXiv listing is dated "
            f"{listing_date}; only the current listing can be fetched"
        )
    saved = work / listing_date.isoformat() / "papers.json"
    if saved.exists():  # the default date's papers were fetched by an earlier run
        detail(f"Papers for {listing_date}: loaded from {saved}")
        return listing_date, read_json(saved)
    detail(f"Listing dated {listing_date}: {len(ids)} new submissions; fetching metadata")
    try:
        meta = fetch_metadata(ids, required=False)
    except MapHubError as e:
        # The API refuses (a rate limit on this computer can last hours): the feed has
        # every paper's title, authors, abstract and primary category too.
        log(f"  the arXiv API failed ({e}); taking all metadata from the RSS feed")
        meta = {}
    if lacking := [i for i in ids if i not in meta]:
        # The API's index occasionally lags behind the listing (2610.09954 on Oct 8, 2026).
        if meta:
            detail(f"  taking {len(lacking)} papers from the RSS feed, which the API lacks: {', '.join(lacking)}")
        meta.update({i: rss[i] for i in lacking})
    papers = [meta[i] for i in ids if listed_here(meta[i])]
    if len(papers) < len(ids):
        detail(f"  dropped {len(ids) - len(papers)} papers whose primary category is elsewhere")
    write_json(saved, papers)
    return listing_date, papers


def test_sample(papers: list[dict], per_listing: int = 5) -> list[dict]:
    """The first few papers of each listing."""
    sample = [p for listing in LISTINGS for p in [q for q in papers if under(q["primary"], listing)][:per_listing]]
    return sorted({p["id"]: p for p in sample}.values(), key=lambda p: p["id"])


# ------------------------------------------------------------------------ score


def load_participants(folder: Path, legacy: bool = False) -> dict[str, str]:
    """Pseudonym -> portfolio text, for the participants to score.

    participants.json in maphub-portfolios/ gives each participant's status:
    "active" (scored daily and in the legacy survey, past listings), "no-legacy"
    (scored daily only), "paused" or "left" (not scored). With legacy=True (a past
    listing), only "active" participants are scored. A portfolio folder with no
    entry there is skipped with a warning, so a new portfolio never breaks the run.
    """
    if not folder.is_dir():
        raise MapHubError(f"portfolio folder {folder} not found")
    status_file = folder / "participants.json"
    if not status_file.is_file():
        raise MapHubError(f"{status_file} not found; it lists each participant's status")
    status = read_json(status_file)["participants"]
    found = {}
    for sub in sorted(folder.iterdir()):
        portfolio = sub / "portfolio.md"
        if not portfolio.is_file():
            continue
        if not re.fullmatch(r"[A-Za-z0-9_-]{1,40}", sub.name):
            raise MapHubError(f"pseudonym {sub.name!r} must match [A-Za-z0-9_-]{{1,40}}")
        entry = status.get(sub.name)
        if entry is None:
            log(f"Warning: {sub.name} has a portfolio but no entry in participants.json; not scored")
            continue
        if entry.get("status") not in (LEGACY_STATUSES if legacy else DAILY_STATUSES):
            continue
        found[sub.name] = portfolio.read_text(encoding="utf-8").strip()
    for who in status:
        if not (folder / who / "portfolio.md").is_file() and status[who].get("status") in DAILY_STATUSES:
            log(f"Warning: {who} is active in participants.json but has no portfolio.md")
    if not found:
        raise MapHubError(f"no participants to score under {folder}"
                          + (" (none with status active, for the legacy survey)" if legacy else ""))
    return found


def outline(portfolio: str) -> str:
    """A portfolio's outline: its title, its Overview, and each topic's heading with
    its Next and Expertise lines (README.md, Writing a portfolio). It is cut at run time and never stored."""
    lines = portfolio.splitlines()
    out = [lines[0].strip()] if lines and lines[0].startswith("# ") else []
    overview = re.search(r"^## Overview[ \t]*\n(.*?)(?=^## |\Z)", portfolio, re.S | re.M)
    if overview:
        out += ["", "## Overview", overview.group(1).strip()]
    for m in re.finditer(r"^## (.+)$", portfolio, re.M):
        if m.group(1).strip() == "Overview":
            continue
        section = re.split(r"^## ", portfolio[m.end():], maxsplit=1, flags=re.M)[0]
        out += ["", f"## {m.group(1).strip()}"]
        out += [x.group(0).strip() for x in re.finditer(r"^(?:Next|Expertise):.*$", section, re.M)]
    return "\n".join(out)


def joint_outline(portfolios: dict[str, str]) -> str:
    """Every participant's outline, labelled by pseudonym, for the outline pass."""
    parts = []
    for who, text in portfolios.items():
        cut = outline(text)
        if "Expertise:" not in cut:
            log(f"Warning: {who}'s portfolio has no Expertise lines; its outline is thin (README.md, Writing a portfolio)")
        parts.append(f'<portfolio subject="{who}">\n{cut}\n</portfolio>')
    return "\n\n".join(parts) + "\n"


def make_chunks(papers: list[dict], size: int) -> list[list[dict]]:
    """Split into the fewest chunks of at most `size` papers, as even as possible."""
    n = len(papers)
    k = max(1, math.ceil(n / size))
    return [papers[i * n // k : (i + 1) * n // k] for i in range(k)]


def papers_prefix(prompt: dict, chunk: list[dict], head: str = "head") -> str:
    """The cached part of the request: instructions plus papers, identical for everyone."""
    entries = [
        prompt["paper"].format(
            id=p["id"], title=p["title"], authors=", ".join(p["authors"]), abstract=p["abstract"]
        )
        for p in chunk
    ]
    return prompt[head] + "<papers>\n" + "\n\n".join(entries) + "\n</papers>\n\n"


def request_params(cfg: dict, prefix: str, portfolio: str) -> dict:
    prompt = PROMPTS[cfg["prompt"]]
    if prompt.get("system"):  # v2: instructions and portfolio as the (cached) system prompt
        params = {"model": cfg["model"], "max_tokens": MAX_TOKENS,
                  "system": [{"type": "text", "text": prompt["head"] + f"<portfolio>\n{portfolio}\n</portfolio>",
                              "cache_control": {"type": "ephemeral"}}],
                  "messages": [{"role": "user", "content": prefix.removeprefix(prompt["head"])}]}
        if cfg.get("effort"):
            params["output_config"] = {"effort": cfg["effort"]}
        return params
    params = {
        "model": cfg["model"],
        "max_tokens": MAX_TOKENS,
        "messages": [
            {
                "role": "user",
                "content": [
                    {"type": "text", "text": prefix},
                    {"type": "text", "text": f"<portfolio>\n{portfolio}\n</portfolio>"},
                ],
            }
        ],
    }
    # Caching the papers block costs 25% extra to write and pays off only when
    # other participants read it, so a lone participant skips it.
    if cfg.get("cache", True):
        params["messages"][0]["content"][0]["cache_control"] = {"type": "ephemeral"}
    if cfg.get("effort"):
        params["output_config"] = {"effort": cfg["effort"]}
    return params


def parse_scores(message, chunk: list[dict]) -> dict[str, int]:
    """Read {"id", "score"} objects from the reply; every paper in the chunk must have one."""
    if message.stop_reason == "refusal":
        category = getattr(message.stop_details, "category", None)
        raise MapHubError(f"refused (category: {category})")
    if message.stop_reason == "max_tokens":
        raise MapHubError("reply cut off at max_tokens")
    return scores_from_text("".join(b.text for b in message.content if b.type == "text"), chunk)


def scores_from_text(text: str, chunk: list[dict]) -> dict[str, int]:
    wanted = {p["id"] for p in chunk}
    scores: dict[str, int] = {}
    for obj in re.findall(r"\{[^{}]*\}", text):
        try:
            item = json.loads(obj)
            pid = bare_id(str(item["id"]))
            score = round(float(item["score"]))
        except (ValueError, KeyError, TypeError, MapHubError):
            continue
        if pid in wanted:
            scores[pid] = min(100, max(0, score))
    missing = wanted - scores.keys()
    if missing:
        raise PartialScores(f"no score for {len(missing)} of {len(wanted)} papers", scores)
    return scores


def add_usage(total: dict | None, usage: dict) -> dict:
    return usage if total is None else {k: total[k] + usage[k] for k in total}


def still_to_score(cfg: dict, chunk: list[dict], prefix: str, got: dict) -> tuple[list[dict], str]:
    """The papers a retry asks for: the whole chunk, or after a partial reply only the
    papers it skipped, in a request of their own (too small to be worth caching)."""
    todo = [p for p in chunk if p["id"] not in got]
    return todo, prefix if len(todo) == len(chunk) else papers_prefix(PROMPTS[cfg["prompt"]], todo)


def usage_dict(message) -> dict:
    u = message.usage
    return {
        "input": u.input_tokens,
        "cache_write": u.cache_creation_input_tokens or 0,
        "cache_read": u.cache_read_input_tokens or 0,
        "output": u.output_tokens,
    }


def job_name(n: int, total: int, who: str, k: int) -> str:
    """A request in the logs: "[3/9] 25222 chunk 2", chunks numbered from 1, without the
    count when the run has one request."""
    return (f"[{n}/{total}] " if total > 1 else "") + f"{who} chunk {k + 1}"


def outline_name(k: int, total: int) -> str:
    """An outline request in the logs: "outline chunk 2/3", or "outline request" alone."""
    return f"outline chunk {k + 1}/{total}" if total > 1 else "outline request"


def score_direct(client, cfg, jobs, prefixes, portfolios, scores_dir) -> None:
    """One request at a time, chunk by chunk, so participants reuse the cached papers block."""
    create = client.beta.messages.create if cfg.get("fallbacks") else client.messages.create
    for n, (who, k, chunk) in enumerate(jobs, 1):
        got: dict[str, int] = {}  # scores kept from partial replies
        usage, seconds = None, 0.0
        for attempt in range(1, SCORE_ATTEMPTS + 1):
            todo, prefix = still_to_score(cfg, chunk, prefixes[k], got)
            params = request_params(cfg if len(todo) == len(chunk) else {**cfg, "cache": False},
                                    prefix, portfolios[who])
            if cfg.get("fallbacks"):
                params["fallbacks"] = cfg["fallbacks"]
                params["betas"] = ["server-side-fallback-2026-07-01"]
            start = time.monotonic()
            try:
                message = create(**params)
                usage, seconds = add_usage(usage, usage_dict(message)), seconds + time.monotonic() - start
                scores = {**got, **parse_scores(message, todo)}
            except PartialScores as e:
                got.update(e.scores)
                detail(f"  {job_name(n, len(jobs), who, k)}: attempt {attempt}: {e}; asking again for those")
                continue
            except (MapHubError, anthropic.APIConnectionError, anthropic.APIStatusError) as e:
                detail(f"  {job_name(n, len(jobs), who, k)}: attempt {attempt} failed: {e}")
                if isinstance(e, anthropic.APIStatusError) and e.status_code < 500 and e.status_code != 429:
                    raise  # a bad request or credentials problem will not fix itself
                request_failed(e)
                continue
            request_ok()
            write_json(
                scores_dir / who / f"chunk{k}.json",
                {"ids": [p["id"] for p in chunk], "scores": scores, "usage": usage,
                 # "model": the run's (saved_model reads it back); "answered": the reply's, a fallback's included
                 "seconds": round(seconds, 1), "model": cfg["model"], "answered": message.model, "prompt": cfg["prompt"]},
            )
            detail(f"  {job_name(n, len(jobs), who, k)}: {len(scores)} scores, {seconds:.0f} s, "
                f"tokens in {usage['input']} + cache write {usage['cache_write']} "
                f"+ cache read {usage['cache_read']}, out {usage['output']}")
            break


def score_claude_code(cfg, jobs, prefixes, portfolios, scores_dir) -> None:
    """One request at a time through Claude Code's print mode, on the signed-in seat.

    Tools are off, settings and CLAUDE.md files are not loaded (it runs in an
    empty folder), and the API key is withheld, so the request is the scoring
    prompt alone, counted against the seat's usage limits. On a failure that persists (for
    example a usage limit), it stops; a rerun resumes from the saved chunks.
    """
    env = {k: v for k, v in os.environ.items()
           if k not in ("ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN")}
    command = ["claude", "-p", "--model", cfg["model"], "--tools", "",
               "--system-prompt", CLAUDE_CODE_SYSTEM, "--output-format", "json",
               "--json-schema", SCORES_SCHEMA, "--no-session-persistence", "--setting-sources", ""]
    if cfg.get("effort"):
        command += ["--effort", cfg["effort"]]
    with tempfile.TemporaryDirectory() as empty:
        for n, (who, k, chunk) in enumerate(jobs, 1):
            got: dict[str, int] = {}  # scores kept from partial replies
            usage, seconds, cost = None, 0.0, 0.0
            for attempt in range(1, SCORE_ATTEMPTS + 1):
                todo, prefix = still_to_score(cfg, chunk, prefixes[k], got)
                prompt = PROMPTS[cfg["prompt"]]
                if prompt.get("system"):  # v2: instructions and portfolio in the system prompt
                    system = CLAUDE_CODE_SYSTEM + "\n\n" + prompt["head"] + f"<portfolio>\n{portfolios[who]}\n</portfolio>"
                    if len(system.encode()) > 120_000:  # one command-line argument is limited to 128 KiB
                        raise MapHubError(f"{who}'s portfolio is too long for prompt v2's system prompt")
                    command[command.index("--system-prompt") + 1] = system
                    text = prefix.removeprefix(prompt["head"])
                else:
                    text = prefix + f"<portfolio>\n{portfolios[who]}\n</portfolio>"
                start = time.monotonic()
                try:
                    run = subprocess.run(command, input=text, capture_output=True, text=True,
                                         cwd=empty, env=env, timeout=CLAUDE_CODE_TIMEOUT)
                    out = json.loads(run.stdout) if run.stdout.strip() else {}
                    if run.returncode != 0 or out.get("is_error") or out.get("subtype") != "success":
                        raise MapHubError(str(out.get("result") or run.stderr.strip() or
                                              f"exit {run.returncode}")[:300])
                    u = out.get("usage", {})
                    usage = add_usage(usage, {"input": u.get("input_tokens", 0),
                                              "cache_write": u.get("cache_creation_input_tokens", 0),
                                              "cache_read": u.get("cache_read_input_tokens", 0),
                                              "output": u.get("output_tokens", 0)})
                    seconds += time.monotonic() - start
                    cost += out.get("total_cost_usd") or 0
                    reply = (json.dumps(out["structured_output"]) if out.get("structured_output")
                             else out.get("result", ""))
                    scores = {**got, **scores_from_text(reply, todo)}
                except FileNotFoundError:
                    raise MapHubError("the claude command was not found; install Claude Code")
                except PartialScores as e:
                    got.update(e.scores)
                    detail(f"  {job_name(n, len(jobs), who, k)}: attempt {attempt}: {e}; asking again for those")
                    continue
                except (MapHubError, json.JSONDecodeError, subprocess.TimeoutExpired) as e:
                    detail(f"  {job_name(n, len(jobs), who, k)}: attempt {attempt} failed: {e}")
                    request_failed(e)
                    continue
                request_ok()
                write_json(
                    scores_dir / who / f"chunk{k}.json",
                    {"ids": [p["id"] for p in chunk], "scores": scores, "usage": usage,
                     "seconds": round(seconds, 1), "model": cfg["model"], "prompt": cfg["prompt"], "via": "claude-code",
                     "api_equivalent_usd": round(cost, 6) if cost else None},
                )
                detail(f"  {job_name(n, len(jobs), who, k)}: {len(scores)} scores, {seconds:.0f} s, "
                    f"tokens in {usage['input']} + cache write {usage['cache_write']} "
                    f"+ cache read {usage['cache_read']}, out {usage['output']}")
                break
            else:
                log(f"  {job_name(n, len(jobs), who, k)}: no usable reply after {SCORE_ATTEMPTS} tries; "
                    "left for the next run")


def joint_scores_from_text(text: str, chunk: list[dict], who: list[str]) -> dict[str, dict[str, int]]:
    """Read {"id", "scores": {pseudonym: score}} objects; every paper needs every pseudonym."""
    wanted = {p["id"] for p in chunk}
    scores: dict[str, dict[str, int]] = {}
    for m in re.finditer(r'\{\s*"id"\s*:\s*"([^"]+)"\s*,\s*"scores"\s*:\s*(\{[^{}]*\})\s*\}', text):
        try:
            pid, row = bare_id(m.group(1)), json.loads(m.group(2))
            row = {w: min(100, max(0, round(float(row[w])))) for w in who}
        except (ValueError, KeyError, TypeError, MapHubError):
            continue
        if pid in wanted:
            scores[pid] = row
    missing = wanted - scores.keys()
    if missing:
        raise PartialScores(f"no complete scores for {len(missing)} of {len(wanted)} papers", scores)
    return scores


def score_outlines(cfg, via, chunks, portfolios, out_dir) -> None:
    """The outline pass: one request per chunk scores every participant against the
    joint outline. Saved per chunk as outline/chunk<k>.json; a rerun skips saved chunks."""
    prompt = PROMPTS[cfg["prompt"]]
    who = list(portfolios)
    joint = joint_outline(portfolios)
    schema = json.dumps({"type": "object", "properties": {"papers": {"type": "array", "items": {
        "type": "object", "properties": {"id": {"type": "string"}, "scores": {
            "type": "object", "properties": {w: {"type": "integer"} for w in who}, "required": who}},
        "required": ["id", "scores"]}}}, "required": ["papers"]})
    client = anthropic.Anthropic() if via == "api" else None
    env = {k: v for k, v in os.environ.items() if k not in ("ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN")}
    system = CLAUDE_CODE_SYSTEM + ("\n\n" + prompt["outline_head"] + joint if prompt.get("system") else "")
    if len(system.encode()) > 120_000:  # one command-line argument is limited to 128 KiB
        raise MapHubError("the joint outline is too long for prompt v2's system prompt")
    command = ["claude", "-p", "--model", cfg["model"], "--tools", "",
               "--system-prompt", system, "--output-format", "json",
               "--json-schema", schema, "--no-session-persistence", "--setting-sources", ""]
    if cfg.get("effort"):
        command += ["--effort", cfg["effort"]]
    with tempfile.TemporaryDirectory() as empty:
        for k, chunk in enumerate(chunks):
            if outline_done(out_dir, k, chunk, who, cfg["prompt"]):
                continue
            got: dict[str, dict[str, int]] = {}
            usage, seconds, cost = None, 0.0, 0.0
            for attempt in range(1, SCORE_ATTEMPTS + 1):
                todo = [p for p in chunk if p["id"] not in got]
                text = (papers_prefix(prompt, todo, "outline_head").removeprefix(prompt["outline_head"])
                        if prompt.get("system") else papers_prefix(prompt, todo, "outline_head") + joint)
                start = time.monotonic()
                try:
                    if via == "api":
                        params = {"model": cfg["model"], "max_tokens": MAX_TOKENS,
                                  "messages": [{"role": "user", "content": text}]}
                        if prompt.get("system"):  # v2: the outline head and joint outline, cached
                            params["system"] = [{"type": "text", "text": prompt["outline_head"] + joint,
                                                 "cache_control": {"type": "ephemeral"}}]
                        if cfg.get("effort"):
                            params["output_config"] = {"effort": cfg["effort"]}
                        message = client.messages.create(**params)
                        usage = add_usage(usage, usage_dict(message))
                        reply = "".join(b.text for b in message.content if b.type == "text")
                    else:
                        run = subprocess.run(command, input=text, capture_output=True, text=True,
                                             cwd=empty, env=env, timeout=CLAUDE_CODE_TIMEOUT)
                        out = json.loads(run.stdout) if run.stdout.strip() else {}
                        if run.returncode != 0 or out.get("is_error") or out.get("subtype") != "success":
                            raise MapHubError(str(out.get("result") or run.stderr.strip() or
                                                  f"exit {run.returncode}")[:300])
                        u = out.get("usage", {})
                        usage = add_usage(usage, {"input": u.get("input_tokens", 0),
                                                  "cache_write": u.get("cache_creation_input_tokens", 0),
                                                  "cache_read": u.get("cache_read_input_tokens", 0),
                                                  "output": u.get("output_tokens", 0)})
                        cost += out.get("total_cost_usd") or 0
                        reply = (json.dumps(out["structured_output"]) if out.get("structured_output")
                                 else out.get("result", ""))
                    seconds += time.monotonic() - start
                    scores = {**got, **joint_scores_from_text(reply, todo, who)}
                except FileNotFoundError:
                    raise MapHubError("the claude command was not found; install Claude Code")
                except PartialScores as e:
                    got.update(e.scores)
                    detail(f"  {outline_name(k, len(chunks))}: attempt {attempt}: {e}; asking again for those")
                    continue
                except (MapHubError, anthropic.APIError, json.JSONDecodeError,
                        subprocess.TimeoutExpired) as e:
                    detail(f"  {outline_name(k, len(chunks))}: attempt {attempt} failed: {e}")
                    request_failed(e)
                    continue
                request_ok()
                write_json(out_dir / f"chunk{k}.json",
                           {"ids": [p["id"] for p in chunk], "participants": who, "scores": scores,
                            "usage": usage, "seconds": round(seconds, 1), "model": cfg["model"],
                            "prompt": cfg["prompt"], "via": via, "api_equivalent_usd": round(cost, 6) if cost else None})
                detail(f"  {outline_name(k, len(chunks))}: {len(scores)} papers x {len(who)} "
                    f"participants, {seconds:.0f} s, tokens in {usage['input']} + cache write "
                    f"{usage['cache_write']} + cache read {usage['cache_read']}, out {usage['output']}")
                break
            else:
                log(f"  {outline_name(k, len(chunks))}: no usable reply after {SCORE_ATTEMPTS} tries; left for the next run")


def outline_done(out_dir: Path, k: int, chunk: list[dict], who: list[str], prompt: str | None = None) -> bool:
    """A saved outline chunk counts as done for the same papers and participants and, when
    `prompt` is given, the same prompt version (chunks saved before Oct 19, 2026 carry none: v1)."""
    f = out_dir / f"chunk{k}.json"
    if not f.exists():
        return False
    saved = read_json(f)
    return (saved["ids"] == [p["id"] for p in chunk] and set(saved["participants"]) >= set(who)
            and (prompt is None or saved.get("prompt", "v1") == prompt))


def score_batch(client, cfg, jobs, prefixes, portfolios, scores_dir, state: Path) -> None:
    """Submit the remaining jobs as one batch; a rerun picks up a batch already submitted."""
    by_id = {f"{who}__c{k}": (who, k, chunk) for who, k, chunk in jobs}
    for round_ in range(1, BATCH_ROUNDS + 1):
        if state.exists():
            batch_id = read_json(state)["batch_id"]
            detail(f"Resuming batch {batch_id}")
        else:
            pending = [cid for cid, (who, k, _) in by_id.items()
                       if not (scores_dir / who / f"chunk{k}.json").exists()]
            if not pending:
                return
            requests = [
                Request(custom_id=cid, params=MessageCreateParamsNonStreaming(
                    **request_params(cfg, prefixes[by_id[cid][1]], portfolios[by_id[cid][0]])))
                for cid in pending
            ]
            batch_id = client.messages.batches.create(requests=requests).id
            write_json(state, {"batch_id": batch_id})
            detail(f"Round {round_}: submitted batch {batch_id} with {len(requests)} requests")
        while (batch := client.messages.batches.retrieve(batch_id)).processing_status != "ended":
            c = batch.request_counts
            detail(f"  batch {batch_id}: {c.processing} processing, {c.succeeded} succeeded, "
                f"{c.errored} errored")
            time.sleep(BATCH_POLL)
        for result in client.messages.batches.results(batch_id):
            if result.custom_id not in by_id:
                continue
            who, k, chunk = by_id[result.custom_id]
            if result.result.type != "succeeded":
                detail(f"  {who} chunk {k + 1}: {result.result.type}")
                continue
            message = result.result.message
            try:
                scores = parse_scores(message, chunk)
            except MapHubError as e:
                detail(f"  {who} chunk {k + 1}: {e}")
                continue
            write_json(
                scores_dir / who / f"chunk{k}.json",
                {"ids": [p["id"] for p in chunk], "scores": scores,
                 "usage": usage_dict(message), "seconds": None, "model": cfg["model"], "answered": message.model},
            )
        state.unlink()


# ------------------------------------------------------------------------ write


def yymm_year(yymm: str) -> int:
    return (1900 if int(yymm[:2]) >= 91 else 2000) + int(yymm[:2])  # arXiv began in 1991


def table_path(tables: Path, yymm: str, date: dt.date) -> Path:
    year = yymm_year(yymm)
    span = FIRST_YEAR + 3 * ((year - FIRST_YEAR) // 3)
    return tables / f"{span}-{span + 2}" / yymm / f"{date.isoformat()}.parquet"


def read_index(tables: Path) -> dict[str, list]:
    """index.json: for each ID-month folder, the listing dates that have a table in it.

    A day in the folder's own month is a number; days of another month are grouped
    in a nested list that starts with that month as YYMM:
    {"2609": [29, 30, [2610, 1]], "2610": [[2609, 22, 23], 2, 5, 6]}. A static
    website cannot list folders, so the viewer reads this to find the days and files.
    (Older indexes wrote other-month dates in full, "2026-10-01"; both are read.)
    """
    path = tables / "index.json"
    return read_json(path) if path.exists() else {}


def yymm_date(yymm: str | int, day: int) -> str:
    yymm = f"{int(yymm):04d}"
    return f"{yymm_year(yymm)}-{yymm[2:]}-{day:02d}"


def index_dates(tables: Path) -> dict[str, list[str]]:
    """Listing date (ISO) -> the ID-month folders holding its tables."""
    dates: dict[str, list[str]] = {}
    for yymm, entries in read_index(tables).items():
        for e in entries:
            if isinstance(e, int):
                days = [yymm_date(yymm, e)]
            elif isinstance(e, list):
                days = [yymm_date(e[0], d) for d in e[1:]]
            else:
                days = [e]
            for day in days:
                dates.setdefault(day, []).append(yymm)
    return dict(sorted(dates.items()))


def write_index(tables: Path, date: dt.date | None, yymms: list[str]) -> None:
    """Record that `date` has tables in the folders `yymms` (and in no others), and
    write index.json in its compact form. With date None, only rewrite the file."""
    folders: dict[str, set[str]] = {}
    for day, held in index_dates(tables).items():
        for yymm in held:
            folders.setdefault(yymm, set()).add(day)
    if date is not None:
        for days in folders.values():
            days.discard(date.isoformat())
        for yymm in yymms:
            folders.setdefault(yymm, set()).add(date.isoformat())
    index = {}
    for yymm in sorted((y for y in folders if folders[y]), key=lambda y: (yymm_year(y), y[2:])):
        entries, groups = [], {}
        for day in sorted(folders[yymm]):
            d = dt.date.fromisoformat(day)
            own = f"{d.year % 100:02d}{d.month:02d}"
            if own == yymm:
                entries.append((day, d.day))
            else:
                groups.setdefault(own, []).append(d.day)
        for own, days in groups.items():  # a nested list sorts by its first day
            entries.append((yymm_date(own, days[0]), [int(own), *days]))
        index[yymm] = [e for _, e in sorted(entries, key=lambda pair: pair[0])]
    # One folder per line keeps the file readable and its diffs small.
    lines = [f" {json.dumps(k)}: {json.dumps(v)}" for k, v in index.items()]
    write_text(tables / "index.json", "{\n" + ",\n".join(lines) + "\n}\n")


def scored_elsewhere(tables: Path, date: dt.date, papers) -> set[str]:
    """Papers already in another date's table: each paper is scored once only.

    A paper can only be in its own ID-month folder, so only those few files are
    read. A rebuilt (legacy or backfilled) listing places a paper held for
    moderation by submission, while the RSS feed places it by announcement, so
    the two can claim the same paper; the date written first keeps it.
    """
    months = {id_parts(p["id"])[0] for p in papers}
    seen: set[str] = set()
    for yymm in months:
        folder = table_path(tables, yymm, date).parent
        for f in folder.glob("*.parquet"):
            if f.stem != date.isoformat():
                seen.update(full_id(yymm, r) for r in pq.read_table(f, columns=["id"]).column("id").to_pylist())
    return {p["id"] for p in papers} & seen


def portfolios_repo(portfolios: Path) -> tuple[Path, bool]:
    """The git repository holding the portfolios, and whether it is their own.

    The portfolios usually live in a private repository of their own, checked out
    inside this one (and left out by .gitignore). A MapHub may instead keep them as a
    folder of the main repository, if it is fine for them to be as visible as it is."""
    top = subprocess.run(["git", "-C", str(portfolios), "rev-parse", "--show-toplevel"],
                         capture_output=True, text=True)
    if top.returncode != 0:
        raise MapHubError(f"{portfolios} is not in a git repository")
    top_path = Path(top.stdout.strip()).resolve()
    return top_path, top_path == portfolios.resolve()


def check_portfolios(portfolios: Path) -> None:
    """A table's commit time identifies the portfolios behind it, so a run that
    writes tables must use portfolios that are committed and pushed."""
    top, own = portfolios_repo(portfolios)
    where = [] if own else ["--", str(portfolios.resolve().relative_to(top))]
    git = lambda *a: subprocess.run(["git", "-C", str(top), *a], capture_output=True, text=True)
    if git("status", "--porcelain", *where).stdout.strip():
        raise MapHubError(f"{portfolios.name} has uncommitted changes; commit and push them first")
    ahead = git("rev-list", "--count", "@{u}..HEAD", *where)
    if ahead.returncode == 0 and ahead.stdout.strip() != "0":
        raise MapHubError(f"{portfolios.name} has unpushed commits; push them first")


def write_tables(tables: Path, date: dt.date, papers, scores: dict[str, dict[str, int]],
                 add: bool = False) -> list[Path]:
    """One Parquet file per ID month: an ID column (the part the folder does not
    imply: '02245', or 'astro-ph_234' for old IDs), then uint8 scores. With add=True
    (late papers, --late), the papers join an existing table's rows, which stay as they are."""
    by_month: dict[str, list[str]] = {}
    for p in papers:
        yymm, row = id_parts(p["id"])
        by_month.setdefault(yymm, []).append(row)
    written = []
    for yymm, rows in sorted(by_month.items()):
        order = sorted(rows)
        columns = {"id": pa.array(order, pa.string())}
        for who in sorted(scores):
            columns[who] = pa.array([scores[who][full_id(yymm, n)] for n in order], pa.uint8())
        path = table_path(tables, yymm, date)
        if add and path.exists():
            old = pq.read_table(path)
            old_ids = old.column("id").to_pylist()
            if set(old_ids) & set(order) or sorted(c for c in old.column_names if c != "id") != sorted(scores):
                raise MapHubError(f"{path}: the late papers overlap it, or its columns differ; not adding")
            order = sorted(old_ids + order)
            at = dict(zip(old_ids, range(len(old_ids))))
            columns = {"id": pa.array(order, pa.string())}
            for who in sorted(scores):
                was = old.column(who).to_pylist()
                columns[who] = pa.array([was[at[n]] if n in at else scores[who][full_id(yymm, n)] for n in order], pa.uint8())
        elif path.exists():
            # Keep the columns of participants not scored in this run, e.g. the
            # daily job's columns when one participant's column is rescored for a past date.
            old = pq.read_table(path)
            if sorted(old.column("id").to_pylist()) != order:
                raise MapHubError(f"{path} lists different papers; not overwriting it")
            old_rows = dict(zip(old.column("id").to_pylist(), range(old.num_rows)))
            for who in old.column_names:
                if who != "id" and who not in columns:
                    values = old.column(who).to_pylist()
                    columns[who] = pa.array([values[old_rows[n]] for n in order], pa.uint8())
            columns = {"id": columns["id"], **{w: columns[w] for w in sorted(columns) if w != "id"}}
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_suffix(".parquet.tmp")
        pq.write_table(pa.table(columns), tmp)
        os.replace(tmp, path)
        written.append(path)
    # Late papers join a date's tables: the date keeps the folders it had.
    held = set(index_dates(tables).get(date.isoformat(), [])) if add else set()
    write_index(tables, date, sorted(set(by_month) | held))
    write_empty_list(tables)
    write_top(tables, date)
    return written


def datacite_check(ids: list[str], workers: int = 1) -> tuple[list[str], list[str]]:
    """The IDs whose arXiv DOI (10.48550/arXiv.<ID>) DataCite has no record of, and the IDs
    its search missed, each then looked up one by one.

    Searched in batches like the viewer, each DOI in quotes, then one by one, since DataCite's
    search index can lag behind new DOIs. A batch DataCite refuses (an error reply in the
    400s) is split in halves, down to the one-by-one lookups, as the viewer falls back to
    them; any other failure (DataCite down, the network) ends the search. With workers above
    1, that many requests run at once. The count of lookups is what shows a search that
    matches nothing: The answer stays right, only slow, so the count is logged (write_meta)."""
    from concurrent.futures import ThreadPoolExecutor

    def search(part: list[str]) -> set[str]:
        query = urllib.parse.urlencode({
            # In quotes, so that old IDs (astro-ph/0601234) keep their slash: escaped as \/, they matched
            # nothing, every paper was looked up one by one, and searches of more than 27 were refused.
            "query": "doi:(" + " OR ".join(f'"10.48550/arxiv.{i}"' for i in part) + ")",
            "page[size]": len(part), "fields[dois]": "titles"})
        try:
            data = json.loads(http_get(f"{DATACITE_URL}?{query}"))["data"]
        except MapHubError as e:
            refused = isinstance(e.__cause__, urllib.error.HTTPError) and 400 <= e.__cause__.code < 500 \
                and e.__cause__.code != 429
            if not refused:
                raise
            if len(part) == 1:
                return set()  # the lookup below settles it
            half = len(part) // 2
            return search(part[:half]) | search(part[half:])
        return {re.sub(r"^10\.48550/arxiv\.", "", record["id"], flags=re.I) for record in data}

    def lacks(pid: str) -> bool:
        req = urllib.request.Request(f"{DATACITE_URL}/10.48550/arxiv.{pid}?fields[dois]=titles",
                                     headers={"User-Agent": user_agent()})
        try:
            with urllib.request.urlopen(req, timeout=60):
                return False
        except urllib.error.HTTPError as e:
            if e.code != 404:
                raise MapHubError(f"DataCite lookup of {pid} failed: {e}") from e
            return True
        except (urllib.error.URLError, TimeoutError) as e:
            raise MapHubError(f"DataCite lookup of {pid} failed: {e}") from e

    batches = [ids[start : start + DATACITE_BATCH] for start in range(0, len(ids), DATACITE_BATCH)]
    with ThreadPoolExecutor(max_workers=max(1, workers)) as pool:
        found: set[str] = set().union(*pool.map(search, batches)) if batches else set()
        missed = [pid for pid in ids if pid not in found]
        lacking = [pid for pid, no in zip(missed, pool.map(lacks, missed)) if no]
    return lacking, missed


def datacite_lacks(ids: list[str]) -> list[str]:
    """The IDs whose arXiv DOI DataCite has no record of (datacite_check, one request at a time)."""
    return datacite_check(ids)[0]


def write_meta(tables: Path, date: dt.date, ids: list[str], lookup, checked: tuple | None = None) -> list[Path]:
    """<date>.meta.json beside each Parquet file, for the papers DataCite lacks:
    title, first three authors, author count and primary category, keyed by the
    row's ID. `lookup` maps a list of IDs to their papers, so metadata is needed
    only for those. Written once and never changed; usually there is none. A
    DataCite failure only warns, since the table is complete without it. `checked`,
    (lacking, missed) from a search already made for several listings at once
    (--meta-only), stands in for the search here."""
    todo = meta_todo(tables, date, ids)
    if not todo:
        return []
    wanted = [pid for month in todo.values() for pid in month]
    try:
        lacking, missed = checked if checked is not None else datacite_check(wanted)
    except MapHubError as e:  # the table is complete without it: one short line, and the listing goes on
        cause = e.__cause__
        why = f"HTTP {cause.code}" if isinstance(cause, urllib.error.HTTPError) else str(cause or e)[:100]
        log(f"Warning: DataCite could not be searched for {date} ({why}); the viewer looks these papers up one by one.")
        detail(f"  To write the metadata fallback later: python scorer/daily_table.py --meta-only {date}")
        return []
    if missed:  # the search found these only one by one: a few new DOIs lag, more is a search gone wrong
        line = f"DataCite's search missed {len(missed)} of {len(wanted)} papers for {date}, each then looked up one by one"
        if len(missed) > ONE_BY_ONE_WARN:
            log(f"Warning: {line}; usually only a few new DOIs lag, so the search itself may be wrong "
                "(tests/t6_live.py checks it).")
        else:
            detail(f"  {line}")
    if not lacking:
        return []
    info = lookup(lacking)
    written = []
    for yymm, month in sorted(todo.items()):
        meta = {id_parts(pid)[1]: {"title": info[pid]["title"], "authors": info[pid]["authors"][:3],
                                   "n_authors": len(info[pid]["authors"]), "primary": info[pid]["primary"]}
                for pid in sorted(month) if pid in lacking}
        if meta:
            path = table_path(tables, yymm, date).with_suffix(".meta.json")
            write_json(path, meta)
            written.append(path)
    return written


def meta_todo(tables: Path, date: dt.date, ids: list[str]) -> dict[str, list[str]]:
    """A listing's papers by ID month, for the months whose fallback is not written yet."""
    by_month: dict[str, list[str]] = {}
    for pid in ids:
        by_month.setdefault(id_parts(pid)[0], []).append(pid)
    return {yymm: month for yymm, month in by_month.items()
            if not table_path(tables, yymm, date).with_suffix(".meta.json").exists()}


def meta_searches(tables: Path, papers: dict[dt.date, list[str]]) -> dict[dt.date, tuple[list[str], list[str]]]:
    """DataCite's answers for many listings at once, as write_meta's `checked`: Several listings fill
    each search (DATACITE_BATCH papers), and DATACITE_WORKERS requests run at once, in rounds of
    about DATACITE_CHUNK papers, never splitting a listing. A round that fails is left out, and its
    listings search on their own in write_meta, which warns if DataCite fails again."""
    wanted = {d: [pid for month in meta_todo(tables, d, ids).values() for pid in month] for d, ids in papers.items()}
    rounds, current = [], []
    for d in sorted(wanted):
        if not wanted[d]:
            continue
        if current and sum(len(wanted[x]) for x in current) + len(wanted[d]) > DATACITE_CHUNK:
            rounds.append(current)
            current = []
        current.append(d)
    if current:
        rounds.append(current)
    checked: dict[dt.date, tuple[list[str], list[str]]] = {}
    for n, days in enumerate(rounds, 1):
        try:
            lacking, missed = datacite_check([pid for d in days for pid in wanted[d]], DATACITE_WORKERS)
        except MapHubError as e:
            log(f"DataCite could not be searched for {days[0]} to {days[-1]} ({str(e)[:100]}); each listing tries alone")
            continue
        lacks, misses = set(lacking), set(missed)
        for d in days:
            checked[d] = ([p for p in wanted[d] if p in lacks], [p for p in wanted[d] if p in misses])
        if len(rounds) > 1:
            detail(f"  DataCite: round {n} of {len(rounds)} searched ({days[-1]})")
    return checked


def meta_dates(spec: str, tables: Path) -> list[dt.date]:
    """The dates --meta-only names: dates separated by commas or spaces, ranges FIRST..LAST
    (every listing with a table between them), and @FILE (a file of such entries, one or more
    a line), such as the dates of a log's DataCite warnings."""
    have = sorted(index_dates(tables))
    dates: set[dt.date] = set()
    for item in re.split(r"[,\s]+", spec.strip()):
        if not item:
            continue
        if item.startswith("@"):
            dates.update(meta_dates(Path(item[1:]).read_text(encoding="utf-8"), tables))
        elif ".." in item:
            first, last = (dt.date.fromisoformat(x) for x in item.split("..", 1))
            dates.update(dt.date.fromisoformat(d) for d in have if first.isoformat() <= d <= last.isoformat())
        else:
            dates.add(dt.date.fromisoformat(item))
    return sorted(dates)


META_SUBJECT = "Metadata fallbacks for"  # the subject of --meta-only's commits (local_run.py pushes them)


def meta_only(args, dates: list[dt.date]) -> int:
    """Write the metadata fallback of each date from its existing table, without scoring:
    for tables written before the fallback existed, or when DataCite could not be searched.
    One line per date; a date without a table is said and skipped. In the repository's own
    tables/, it refuses while the driver runs, and commits what it writes as a commit of its
    own ("Metadata fallbacks for …"), which the next push (mh -p) takes along: left uncommitted,
    the files would ride in the next table's commit."""
    own = args.tables.resolve() == (ROOT / "tables").resolve()
    if own:
        import driver
        state = driver.read_state(driver.STATUS)
        if driver.running() or (state.get("pid") and state.get("doing") != "stopped" and driver.is_driver(state["pid"])):
            raise MapHubError("the driver is running; stop it first (mh --stop, then mh --status until it says "
                              "not running), run this, push with mh -p, and start the driver again")
        if problem := tables_branch_problem():
            raise MapHubError(problem)
    failed = 0
    written: dict[dt.date, list[Path]] = {}
    # Fallbacks an earlier run wrote (or staged) but did not commit (cut off, say): write_meta skips their
    # months now, so they are committed with this run's.
    for date in dates if own else []:
        spec = f":(glob)tables/**/{date.isoformat()}.meta.json"
        left = git_out("ls-files", "--others", "--", spec).split() + \
            git_out("diff", "--cached", "--name-only", "--diff-filter=A", "--", spec).split()  # added, commit cut off
        if left:
            written[date] = [ROOT / f for f in left]
    try:
        failed = meta_dates_written(args, dates, written)
    finally:
        if own and written:  # what was written is committed even when a later date fails
            commit_meta(written)
    return 1 if failed else 0


def git_out(*args: str) -> str:
    done = subprocess.run(["git", "-C", str(ROOT), *args], capture_output=True, text=True)
    if done.returncode != 0:
        raise MapHubError(f"git {args[0]}: {done.stderr.strip() or done.stdout.strip()}")
    return done.stdout


CODE_BRANCH = "main"  # the branch the code is developed on, which leaves tables/ out (local_run.py, CODE)


def tables_branch_problem() -> str | None:
    """Why tables cannot be committed here, or None: on main, whose .gitignore leaves tables/
    out, they belong on the tables branch (RUNNING.md, Setting up a copy, step 1)."""
    branch = subprocess.run(["git", "-C", str(ROOT), "branch", "--show-current"], capture_output=True, text=True).stdout.strip()
    ignored = subprocess.run(["git", "-C", str(ROOT), "check-ignore", "-q", "--no-index", "tables/index.json"]).returncode == 0
    if branch == CODE_BRANCH and ignored:
        return (f"this is {CODE_BRANCH}, which leaves tables/ out; run on the tables branch "
                "(`git switch tables`, or `git switch -c tables` in a new copy: RUNNING.md, Setting up a copy, step 1)")
    return None


def meta_dates_written(args, dates: list[dt.date], written: dict[dt.date, list[Path]]) -> int:
    """meta_only's loop: the fallback of each date, added to `written`; the number of dates without a table."""
    failed = 0
    index = index_dates(args.tables)
    papers: dict[dt.date, list[str]] = {}
    for date in dates:
        yymms = index.get(date.isoformat())
        if not yymms:
            log(f"{date}: no table; skipped")
            failed += 1
            continue
        papers[date] = [full_id(yymm, row) for yymm in yymms
                        for row in pq.read_table(table_path(args.tables, yymm, date)).column("id").to_pylist()]
    checked = meta_searches(args.tables, papers) if len(papers) > 1 else {}
    for date, ids in papers.items():
        saved = args.work / date.isoformat() / "papers.json"
        known = {p["id"]: p for p in read_json(saved)} if saved.exists() else {}

        def lookup(wanted: list[str]) -> dict[str, dict]:
            missing = [i for i in wanted if i not in known]
            return {**known, **(fetch_metadata(missing) if missing else {})}

        paths = write_meta(args.tables, date, ids, lookup, checked.get(date))
        if paths:
            written.setdefault(date, []).extend(paths)
        log(f"{date}: " + (", ".join(f"wrote {p}" for p in paths)
                           or "nothing written (DataCite has every paper, the fallback exists, or the search failed)"))
    return failed


def commit_meta(written: dict[dt.date, list[Path]]) -> None:
    """Commit the metadata fallbacks --meta-only wrote, and nothing else, as one commit."""
    days = sorted(written)
    n = sum(len(read_json(p)) for paths in written.values() for p in paths)
    span = days[0].isoformat() if len(days) == 1 else f"{len(days)} listings, {days[0]} to {days[-1]}"
    lines = [f"{META_SUBJECT} {span}", "",
             f"{n} papers DataCite lacks, written from the existing tables (daily_table.py --meta-only):"]
    lines += [f"- {d}: {', '.join(p.name for p in written[d])}" for d in days]
    try:
        paths = sorted({str(p.resolve().relative_to(ROOT.resolve())) for d in days for p in written[d]})
    except ValueError as e:
        raise MapHubError(f"a fallback outside the repository ({e}); the files are written, commit them by hand") from e
    for command in (["add", "-f", "--", *paths], ["commit", "-q", "-m", "\n".join(lines), "--", *paths]):
        try:
            git_out(*command)
        except MapHubError as e:
            raise MapHubError(f"{e}; the files are written, commit them by hand") from e
    log(f"Committed locally: {lines[0]}; push with mh -p")


def write_empty_table(tables: Path, date: dt.date, columns: list[str]) -> Path:
    """A table with no rows, in the date's own ID-month folder: a past listing with
    no paper left to score (none submitted, or all scored on another date)."""
    yymm = f"{date.year % 100:02d}{date.month:02d}"
    path = table_path(tables, yymm, date)
    path.parent.mkdir(parents=True, exist_ok=True)
    empty = {"id": pa.array([], pa.string()), **{w: pa.array([], pa.uint8()) for w in columns}}
    pq.write_table(pa.table(empty), path)
    write_index(tables, date, [yymm])
    write_empty_list(tables)
    write_top(tables, date)
    return path


TOP_FLOOR = 30  # the scores kept in the top-paper summaries: "may broaden their view" and above
TOP_WRITTEN: list[int] = []  # years whose summaries this run wrote, for the commit message


def day_top(tables: Path, date: dt.date) -> dict[str, dict]:
    """One date's summary per participant: {"n": papers scored, "s": scores >= TOP_FLOOR, highest first}."""
    counts, kept = {}, {}
    for yymm in index_dates(tables).get(date.isoformat(), []):
        t = pq.read_table(table_path(tables, yymm, date))
        for who in t.column_names:
            if who != "id":
                values = [v for v in t.column(who).to_pylist() if v is not None]
                counts[who] = counts.get(who, 0) + len(values)
                kept.setdefault(who, []).extend(v for v in values if v >= TOP_FLOOR)
    return {who: {"n": n, "s": sorted(kept.get(who, []), reverse=True)} for who, n in counts.items()}


def save_top(path: Path, data: dict) -> None:
    # One date per line keeps the file readable and its diffs small.
    lines = [f" {json.dumps(d)}: {json.dumps(data[d], separators=(',', ':'))}" for d in sorted(data)]
    write_text(path, "{\n" + ",\n".join(lines) + "\n}\n")


def year_complete(tables: Path, year: int) -> bool:
    """A year is complete once it is over (Eastern time) and every weekday of it has a
    table, holidays included (they get empty ones); the survey's first year counts from its
    first listing (survey.json), once the backfills have reached it."""
    if year >= dt.datetime.now(EASTERN).year:
        return False
    start = survey_start(tables)
    if start and year < start.year:
        return False
    have = set(index_dates(tables))
    day = start if start and start.year == year else dt.date(year, 1, 1)
    while day.year == year:
        if day.weekday() < 5 and day.isoformat() not in have:
            return False
        day += dt.timedelta(days=1)
    return True


def write_year_top(tables: Path, year: int) -> None:
    """The top-paper summaries of one complete year, top/<participant>/<year>.json: for each
    listing date, how many papers the participant has a score for ("n") and their scores of
    TOP_FLOOR or more, highest first ("s"). The viewer's Top papers reads them first, and then
    only the days that can hold the top N; a year without a file is read in full. Written
    once a year is complete, so that a finished year's file never changes with the daily runs."""
    files: dict[str, dict] = {}
    for day in sorted(d for d in index_dates(tables) if d.startswith(f"{year}-")):
        for who, entry in day_top(tables, dt.date.fromisoformat(day)).items():
            files.setdefault(who, {})[day] = entry
    for who, data in files.items():
        save_top(tables / "top" / who / f"{year}.json", data)


def write_top(tables: Path, date: dt.date) -> None:
    """After a table is written: the summaries of its year, if that year is complete, and of
    last year, once it has become complete (on the first table of a new year)."""
    last = dt.datetime.now(EASTERN).year - 1
    for year in {date.year, last}:
        stale = year == date.year or not any((tables / "top").glob(f"*/{year}.json"))
        if stale and year_complete(tables, year):
            write_year_top(tables, year)
            TOP_WRITTEN.append(year)


def rebuild_top(tables: Path) -> int:
    """All top-paper summaries from the tables present: one file per participant and
    complete year. Returns the number of complete years."""
    import shutil
    shutil.rmtree(tables / "top", ignore_errors=True)
    years = sorted({int(d[:4]) for d in index_dates(tables)})
    done = [y for y in years if year_complete(tables, y)]
    for year in done:
        write_year_top(tables, year)
    return len(done)


def write_empty_list(tables: Path) -> None:
    """empty.json: the listing dates whose tables hold no paper, rebuilt from the tables.
    Such a date had no announcement (a holiday), met by the morning run or filled in
    by a backfill; the viewer's calendar marks it."""
    rows: dict[str, int] = {}
    for f in tables.glob("*/*/*.parquet"):
        rows[f.stem] = rows.get(f.stem, 0) + pq.read_metadata(f).num_rows
    empty = sorted(day for day, n in rows.items() if n == 0)
    (tables / "empty.json").write_text(json.dumps(empty) + "\n", encoding="utf-8")


def publish_roster(tables: Path, portfolios: Path) -> None:
    """tables/participants.json: who is active and whose column is hidden, for the
    public viewer. The tables never change when someone pauses or leaves; the
    viewer hides the hidden columns and greys out visible ones not active."""
    status = read_json(portfolios / "participants.json")["participants"]
    write_json(tables / "participants.json", {
        "active": sorted(w for w, e in status.items() if e.get("status") in DAILY_STATUSES and not e.get("hidden")),
        "hidden": sorted(w for w, e in status.items() if e.get("hidden")),
    })


LAST_USAGE: dict = {}  # summarize's totals, for the run's summary (write_summary)


def write_summary(date: dt.date, papers: int, empty: bool = False) -> None:
    """What the table just written took, as JSON in MAPHUB_SUMMARY when set (local_run.py
    sets it, for its one line per listing in the brief log)."""
    if path := os.environ.get("MAPHUB_SUMMARY"):
        write_json(Path(path), {"date": date.isoformat(), "papers": papers, "empty": empty, **LAST_USAGE})


def summarize(files: list[Path]) -> None:
    """Usage of the saved requests behind this run's table (both passes, when there are
    two). Files left in the work dir by a run under another prompt version are not counted."""
    total = {"input": 0, "cache_write": 0, "cache_read": 0, "output": 0}
    seconds = 0.0
    requests = 0
    equivalent = None
    for f in files:
        saved = read_json(f)
        requests += 1
        for key in total:
            total[key] += saved["usage"][key]
        seconds += saved["seconds"] or 0
        if saved.get("api_equivalent_usd") is not None:
            equivalent = (equivalent or 0) + saved["api_equivalent_usd"]
    LAST_USAGE.clear()
    LAST_USAGE.update({"requests": requests, "seconds": round(seconds), "tokens": total})
    detail(f"Usage: {requests} requests, {seconds:.0f} s of request time; tokens in "
        f"{total['input']} + cache write {total['cache_write']} + cache read "
        f"{total['cache_read']}, out {total['output']}"
        + ("" if equivalent is None else
           f"; Claude Code requests would cost ${equivalent:.2f} on the API"))


# ------------------------------------------------------------------------- main


def model_text(cfg: dict) -> str:
    """The model as a table's commit names it: "claude-opus-5-6, the latest opus" when the
    entry names a family and the run scored with its latest model (latest_model), else the
    model's name alone (a named entry's, or that of a run that finished on an earlier model),
    or the family's, for a table that no request scored."""
    return f"{cfg['model']}, the latest {cfg['family']}" if cfg.get("family") else cfg["model"]


def write_commit_message(args, date, cfg, via, columns, n_papers, n_skipped, n_meta=0,
                         note: str | None = None, promoted: dict[str, int] | None = None,
                         path: Path | None = None, top: bool = True) -> None:
    """Write the commit message for the table just written, to .work/commit-message.txt (or
    `path`, a table of a run that holds several listings; top: whether this message names the
    top-paper summaries the run wrote, which one table of such a run does).

    The tables carry no provenance themselves; the commit that adds or changes a
    table records which portfolios, configuration and columns produced it, so
    `git log -- <table>` gives each table's full history. scorer/local_run.py
    commits with this message; by hand, use `git commit -F .work/commit-message.txt`.
    """
    lines = [f"Table for {date.isoformat()} (via {via})", "", *provenance(args, cfg, columns),
             f"Papers: {n_papers}" + (f" ({n_skipped} already scored on another date, left out)"
                                      if n_skipped else "")]
    if promoted:
        lines.append(f"Full portfolio (outline score {cfg['threshold']} or more): "
                     + ", ".join(f"{w} {promoted[w]}" for w in sorted(promoted)))
    if note:
        lines.append(note)
    if n_meta:
        lines.append(f"Metadata fallback: {n_meta} papers DataCite lacks, in {date.isoformat()}.meta.json")
    if TOP_WRITTEN and top:
        lines.append(f"Top-paper summaries written for {', '.join(map(str, sorted(set(TOP_WRITTEN))))}, "
                     "now complete (tables/top/)")
    path = path or args.work / "commit-message.txt"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")


def provenance(args, cfg, columns) -> list[str]:
    """The lines of a commit message that say what produced its scores: the code, the
    portfolios, the configuration entry with the model, and the columns."""
    head = subprocess.run(["git", "-C", str(args.portfolios), "rev-parse", "--short", "HEAD"],
                          capture_output=True, text=True).stdout.strip() or "unknown"
    top, own = portfolios_repo(args.portfolios)
    source = f"{args.portfolios.name} {head}" if own else f"{args.portfolios.name}/ in {top.name} {head}"
    # The code that scored the table: a table scored before a code change may be committed
    # after it (pending backfills are replayed on top of pulled commits), so it names its own:
    # the last commit that changed scorer/ (HEAD may be a table commit).
    code = subprocess.run(["git", "-C", str(ROOT), "log", "-1", "--format=%h", "--", "scorer"],
                          capture_output=True, text=True).stdout.strip() or "unknown"
    edited = subprocess.run(["git", "-C", str(ROOT), "status", "--porcelain", "--", "scorer", "config-log.json"],
                            capture_output=True, text=True).stdout.strip()
    return [f"Code: {ROOT.name} {code}" + (" with local changes" if edited else ""),
            f"Portfolios: {source}",
            f"Configuration: entry effective {cfg['effective']} ({model_text(cfg)}, "
            f"effort {cfg.get('effort') or 'default'}, prompt {cfg['prompt']})",
            f"Columns: {', '.join(columns)}"]


def group_papers(args, group: dict) -> tuple[list[dict], dict[str, dict]]:
    """The papers of a run that holds several listings (--group): each listing's own papers
    (saved in the work dir, else rebuilt, or the current listing from the feed), then the
    missed papers of the weekly check ("late": records with their "listing" date, added to
    tables that exist). Each paper carries its "listing"; one already in a table, or claimed
    by an earlier listing of the run, is left out, so that the listing written first keeps it,
    as in consecutive runs. Returns the papers and, per listing, its plan: papers, papers left
    out, whether arXiv announced it, and whether its table exists already (missed papers)."""
    have = index_dates(args.tables)
    plan: dict[str, dict] = {}
    papers: list[dict] = []
    seen: set[str] = set()
    for d in sorted(group.get("dates", [])):
        if d in have:
            detail(f"{d}: already has a table; left out of this run")
            continue
        date, mine = get_papers(args.work, dt.date.fromisoformat(d))
        dupes = scored_elsewhere(args.tables, date, mine) | ({p["id"] for p in mine} & seen)
        if dupes:
            detail(f"{d}: skipping {len(dupes)} papers already scored on another date: {', '.join(sorted(dupes)[:5])}"
                   + (" ..." if len(dupes) > 5 else ""))
        kept = [{**p, "listing": d} for p in mine if p["id"] not in dupes]
        seen |= {p["id"] for p in kept}
        plan[d] = {"papers": len(kept), "skipped": len(dupes), "announced": bool(mine), "add": False}
        papers += kept
    late = group.get("late", [])
    if late:
        everywhere = {full_id(f.parent.name, i) for f in args.tables.glob("*/*/*.parquet")
                      for i in pq.read_table(f, columns=["id"]).column(0).to_pylist()}
        for p in late:
            if p["id"] in everywhere or p["id"] in seen:
                continue
            seen.add(p["id"])
            d = p["listing"]
            entry = plan.setdefault(d, {"papers": 0, "skipped": 0, "announced": True, "add": d in have})
            entry["papers"] += 1
            papers.append(p)
    return papers, plan


def write_group(args, cfg, via, day_dir: Path, plan: dict[str, dict], papers: list[dict],
                scores: dict[str, dict[str, int]], coarse: dict[str, dict[str, int]], legacy: bool) -> int:
    """The tables of a run that holds several listings: each paper in its own listing's table
    (rows added to a table that exists, for missed papers), an empty table for a listing with
    nothing left to score, each new table's commit message in <run>/messages/<date>.txt, the
    missed papers' counts in <run>/missed.json with what scored them in
    <run>/missed-provenance.txt, and the run's summary (MAPHUB_SUMMARY), from which
    local_run.py makes one commit."""
    columns = sorted(scores) or sorted(load_participants(args.portfolios, legacy=legacy))
    by_listing: dict[str, list[dict]] = {}
    for p in papers:
        by_listing.setdefault(p["listing"], []).append(p)
    messages = day_dir / "messages"
    shutil.rmtree(messages, ignore_errors=True)
    messages.mkdir(parents=True)
    missed, dates = {}, {}
    newest = max((d for d, e in plan.items() if not e["add"]), default=None)
    for d, entry in sorted(plan.items()):
        date, mine = dt.date.fromisoformat(d), by_listing.get(d, [])
        own = {who: {p["id"]: scores[who][p["id"]] for p in mine} for who in scores}
        if entry["add"]:
            if mine:
                for path in write_tables(args.tables, date, mine, own, add=True):
                    detail(f"Added {len(mine)} missed paper(s) in {path}")
                missed[d] = len(mine)
            continue
        if mine:
            for path in write_tables(args.tables, date, mine, own):
                detail(f"Wrote {path}")
            meta = write_meta(args.tables, date, [p["id"] for p in mine], lambda wanted, m=mine: {p["id"]: p for p in m})
            for path in meta:
                detail(f"Wrote {path} (papers DataCite lacks)")
        else:
            path = write_empty_table(args.tables, date, columns)
            detail(f"{d}: nothing to score; wrote an empty table, {path}")
            meta = []
        promoted = ({who: sum(1 for p in mine if coarse[p["id"]][who] >= cfg["threshold"]) for who in scores}
                    if coarse else None)
        note = None if entry["announced"] or legacy or mine else "No announcement: arXiv listed no new submissions (a holiday)"
        write_commit_message(args, date, cfg, via, columns, len(mine), entry["skipped"],
                             sum(len(read_json(m)) for m in meta), note=note, promoted=promoted,
                             path=messages / f"{d}.txt", top=d == newest)
        dates[d] = {"papers": len(mine), "empty": not mine}
    publish_roster(args.tables, args.portfolios)
    write_json(day_dir / "missed.json", missed)
    if missed:  # rows added to tables that exist: what scored them, for a commit of missed papers alone
        write_text(day_dir / "missed-provenance.txt", "\n".join(provenance(args, cfg, columns)) + "\n")
    if path := os.environ.get("MAPHUB_SUMMARY"):
        write_json(Path(path), {"dates": dates, "missed": missed, "papers": len(papers), **LAST_USAGE})
    return 0


def write_late_message(args, cfg, via, columns, by_listing: dict[str, list[dict]], n_skipped: int,
                       promoted: dict[str, int] | None) -> None:
    """The commit message for late papers added to past tables (--late), in the form of
    write_commit_message, with a count of papers per listing date (rescored: per table)."""
    write_commit_message(args, dt.datetime.now(EASTERN).date(), cfg, via, columns,
                         sum(map(len, by_listing.values())), n_skipped, promoted=promoted)
    path = args.work / "commit-message.txt"
    lines = path.read_text(encoding="utf-8").splitlines()
    n = sum(map(len, by_listing.values()))
    if args.late:
        lines[0] = f"Late papers added to {len(by_listing)} past tables (via {via})"
        lines += ["", "Late papers: " + ", ".join(f"{d} ({len(group)})" for d, group in sorted(by_listing.items()))]
        path.write_text("\n".join(lines) + "\n", encoding="utf-8")
        return
    lines[0] = f"Tables of {min(by_listing)} to {max(by_listing)} rescored for {', '.join(columns)} (via {via})"
    lines += ["", f"{n} papers in {len(by_listing)} tables scored again for the columns above, "
              "with the current portfolios; the other columns are unchanged."]
    lines += [f"- {d}: {len(group)} papers" for d, group in sorted(by_listing.items())]
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("date", nargs="?", type=dt.date.fromisoformat,
                    help="announcement date YYYY-MM-DD (default: the current listing)")
    ap.add_argument("--test", action="store_true",
                    help="score 5 papers of each listing; outputs go to the work dir")
    ap.add_argument("--batch", action="store_true", help="use the Message Batches API")
    ap.add_argument("--daily", action="store_true",
                    help="score a past date as a daily run: every participant scored daily, "
                         "status no-legacy included (default for past dates: the legacy survey, "
                         "status active only)")
    ap.add_argument("--rebuild-top", action="store_true",
                    help="rebuild the top-paper summaries of complete years (tables/top/) from the tables present, without scoring")
    ap.add_argument("--meta-only", nargs="?", const="", metavar="DATES",
                    help="write the metadata fallback (papers DataCite lacks) from existing tables, without scoring: "
                         "for the date given, or for DATES (2005-09-27,2005-09-28; a range 1992-04-15..2007-04-02; "
                         "@FILE, a file of dates)")
    ap.add_argument("--via", choices=["api", "claude-code"],
                    help="how to send requests (default: claude-code)")
    ap.add_argument("--model", help="with --test: try this model instead of the configured one")
    ap.add_argument("--effort", help="with --test: try this effort level ('none' to omit it)")
    ap.add_argument("--portfolios", type=Path, default=ROOT / "maphub-portfolios")
    ap.add_argument("--tables", type=Path, default=ROOT / "tables")
    ap.add_argument("--work", type=Path, default=ROOT / ".work",
                    help="saved papers and scores for resuming")
    ap.add_argument("--config", type=Path, default=ROOT / "config-log.json")
    ap.add_argument("--late", type=Path, metavar="PAPERS.json",
                    help="score papers that past tables missed (found by arxiv_snapshot.py missing, or by a check "
                         "against arXiv's own listings) in one run, and add each to its listing's table")
    ap.add_argument("--group", type=Path, metavar="RUN/group.json",
                    help="score several listings in one run (local_run.py writes the file): {\"dates\": [...], "
                         "\"daily\": true or false, \"late\": [papers with their \"listing\"]}; each paper is "
                         "written to its own listing's table, each new table's commit message to RUN/messages/")
    ap.add_argument("--rescore", type=Path, metavar="PAPERS.json",
                    help="score the papers of past tables again (arxiv_snapshot.py listed) in one run, for the "
                         "columns served, replacing those columns and keeping the others")
    args = ap.parse_args()
    load_env(ROOT / ".env")
    if args.rebuild_top:
        print(f"Top-paper summaries rebuilt for {rebuild_top(args.tables)} complete years in {args.tables / 'top'}")
        return 0
    if (args.model or args.effort) and not args.test:
        ap.error("--model and --effort are only for trials with --test; "
                 "real runs follow the configuration log")
    # A listing dated before today (Eastern time) is a past date.
    batch_file = args.late or args.rescore  # papers of several past listings, scored in one run
    past = batch_file is not None or (args.date is not None and args.date < dt.datetime.now(EASTERN).date())
    legacy = past and not args.daily  # a past date is the legacy survey unless scored as a daily run
    group = read_json(args.group) if args.group else None
    if group is not None:
        legacy = not group.get("daily")  # a run of several listings says which columns it serves
    via = args.via or "claude-code"
    if via == "claude-code" and args.batch:
        ap.error("--batch works only with --via api")

    def own_only(portfolios: dict) -> dict:
        """On the Claude Code route, only the columns listed in MAPHUB_OWN_PARTICIPANTS."""
        own = [w.strip() for w in os.environ.get("MAPHUB_OWN_PARTICIPANTS", "").split(",") if w.strip()]
        if not own:
            raise MapHubError("set MAPHUB_OWN_PARTICIPANTS in .env (comma-separated pseudonyms): "
                              "Claude Code serves only the columns listed there")
        skipped = [w for w in own if w not in portfolios]
        if skipped:
            detail(f"Not serving {', '.join(skipped)}: not scored on this listing (status), or no portfolio")
        kept = {w: portfolios[w] for w in own if w in portfolios}
        if not kept:
            raise MapHubError("none of MAPHUB_OWN_PARTICIPANTS can be served")
        return kept

    if args.meta_only is not None:
        if args.date is None and not args.meta_only:
            ap.error("--meta-only needs a date, or a list or range of dates")
        try:
            meta_days = sorted({*([args.date] if args.date else []), *meta_dates(args.meta_only, args.tables)})
        except (OSError, ValueError) as e:
            ap.error(f"--meta-only: {e}")

    try:
        if args.meta_only is not None:
            return meta_only(args, meta_days)
        # The configuration log takes effect by run date, so a rerun of an old
        # listing uses, and is attributed to, the configuration of its run.
        cfg = load_config(args.config, dt.datetime.now(EASTERN).date())
        use_listings(cfg)
        plan: dict[str, dict] = {}
        if group is not None:
            day_dir = args.group.parent  # the run's folder in the work dir, which keeps its saved requests
            check_portfolios(args.portfolios)
            papers, plan = group_papers(args, group)
            date = dt.date.fromisoformat(max(plan)) if plan else dt.datetime.now(EASTERN).date()
            if not plan:
                detail("Every listing of this run already has a table; nothing to do.")
                return 0
        elif batch_file:
            papers = read_json(batch_file)
            date = dt.datetime.now(EASTERN).date()  # names the work dir: .work/late-<today>, .work/rescore-<today>
            day_dir = args.work / f"{'late' if args.late else 'rescore'}-{date.isoformat()}"
        else:
            date, papers = get_papers(args.work, args.date)
            day_dir = args.work / date.isoformat()
        announced = bool(papers)  # an empty current listing means no announcement
        if args.date is None and not args.test and not batch_file and group is None:
            # Runs are repeated in case arXiv announces late; a listing already in
            # the tables is not scored again (an explicit date forces a rescore).
            if date.isoformat() in index_dates(args.tables):
                detail(f"The current listing ({date}) is already scored; nothing to do.")
                return 0
        dupes: set[str] = set()
        if group is not None:
            pass  # group_papers left out the papers already scored, listing by listing
        elif args.late:
            check_portfolios(args.portfolios)
            everywhere = {full_id(f.parent.name, i) for f in args.tables.glob("*/*/*.parquet")
                          for i in pq.read_table(f, columns=["id"]).column(0).to_pylist()}
            dupes = {p["id"] for p in papers} & everywhere
            papers = [p for p in papers if p["id"] not in dupes]
            if not papers:
                log("Every late paper is already in a table; nothing to do.")
                return 0
        elif args.rescore:
            check_portfolios(args.portfolios)  # every paper is in its table already: that is the point
        elif not args.test:
            check_portfolios(args.portfolios)
            dupes = scored_elsewhere(args.tables, date, papers)
            if dupes:
                detail(f"Skipping {len(dupes)} papers already scored on another date: {', '.join(sorted(dupes)[:5])}"
                    + (" ..." if len(dupes) > 5 else ""))
                papers = [p for p in papers if p["id"] not in dupes]
            if not papers and announced and not past:
                log(f"Every paper of {date} is already scored on another date; nothing to do.")
                return 0
            if not papers:
                # A listing with nothing to score still gets a table, an empty one, so that
                # every weekday has a table and backfills move on: a past listing with no
                # paper left, or a current listing arXiv did not announce (a holiday).
                columns = sorted(load_participants(args.portfolios, legacy=legacy))
                path = write_empty_table(args.tables, date, columns)
                detail(f"{date}: nothing to score; wrote an empty table, {path}")
                publish_roster(args.tables, args.portfolios)
                write_commit_message(args, date, cfg, via, columns, 0, len(dupes),
                                     note=None if announced or past else
                                     "No announcement: arXiv listed no new submissions (a holiday)")
                write_summary(date, 0, empty=True)
                return 0
        tables = args.tables
        if args.test:
            papers = test_sample(papers)
            trial = ""
            if args.model or args.effort:
                # A trial setting gets its own folder, so results are not mixed.
                cfg = {**cfg, "model": args.model or cfg["model"],
                       "effort": cfg.get("effort") if args.effort is None
                       else None if args.effort == "none" else args.effort}
                if args.model:
                    cfg["fallbacks"] = None  # not every model accepts them
                trial = f"-{cfg['model']}-{cfg.get('effort') or 'default'}"
            day_dir = day_dir / f"test{trial}{'-claude-code' if via == 'claude-code' else ''}"
            tables = day_dir / "tables"
        portfolios = load_participants(args.portfolios, legacy=legacy and not args.test)
        if via == "claude-code":
            portfolios = own_only(portfolios)
        cfg = {**cfg, "cache": len(portfolios) > 1}
        prompt = PROMPTS[cfg["prompt"]]
        two_pass = "outline_head" in prompt
        if two_pass and args.batch:
            raise MapHubError(f"prompt {cfg['prompt']} scores in two passes; --batch is not supported")
        chunks = make_chunks(papers, cfg["chunk_size"])
        scores_dir = day_dir / "scores"
        if papers:  # a run with nothing to score asks nothing
            cfg = latest_model(cfg, via, day_dir, record=not args.test)
        detail(f"{date}: {len(papers)} papers in {len(chunks)} chunks, {len(portfolios)} "
            f"participants; {model_text(cfg)}, effort {cfg.get('effort')}, prompt {cfg['prompt']}; "
            f"via {via}" + ("" if cfg["cache"] or via != "api" or two_pass else "; no caching (one participant)"))

        def done(folder: Path, who: str, k: int, chunk: list[dict]) -> bool:
            f = folder / who / f"chunk{k}.json"  # same papers and prompt version (none saved before Oct 19: v1)
            return (f.exists() and read_json(f)["ids"] == [p["id"] for p in chunk]
                    and read_json(f).get("prompt", "v1") == cfg["prompt"])

        def run_jobs(folder: Path, jobs, prefixes, serve: dict, job_cfg: dict) -> None:
            if not jobs:
                return
            if via == "claude-code":
                score_claude_code(job_cfg, jobs, prefixes, serve, folder)
            else:
                client = anthropic.Anthropic()
                if args.batch:
                    score_batch(client, job_cfg, jobs, prefixes, serve, folder, day_dir / "batch.json")
                else:
                    score_direct(client, job_cfg, jobs, prefixes, serve, folder)

        scores: dict[str, dict[str, int]] = {who: {} for who in portfolios}
        promoted: dict[str, int] = {}
        coarse: dict[str, dict[str, int]] = {}
        if group is not None and not papers:  # only empty listings: their tables, and nothing to score
            return write_group(args, cfg, via, day_dir, plan, papers, scores, coarse, legacy)
        if two_pass:
            # Pass 1: every paper against the joint outline, one request per chunk.
            outline_dir = scores_dir / "outline"
            detail(f"Outline pass: {len(chunks)} requests, all participants at once")
            score_outlines(cfg, via, chunks, portfolios, outline_dir)
            left = [k for k, c in enumerate(chunks) if not outline_done(outline_dir, k, c, list(portfolios), cfg["prompt"])]
            if left:
                summarize(sorted(outline_dir.glob("chunk*.json")))
                log(f"Incomplete: {len(left)} outline requests failed; rerun to resume. No table written.")
                return 2
            for k in range(len(chunks)):
                coarse.update(read_json(outline_dir / f"chunk{k}.json")["scores"])
            # Pass 2: each participant's papers that scored `threshold` or more, against
            # the full portfolio. No other participant shares these papers, so no caching.
            full_dir = scores_dir / "full"
            threshold = cfg["threshold"]
            full_chunks = {}
            for who in portfolios:
                mine = [p for p in papers if coarse[p["id"]][who] >= threshold]
                promoted[who] = len(mine)
                full_chunks[who] = make_chunks(mine, cfg["chunk_size"]) if mine else []
            detail(f"Full pass, papers with an outline score of {threshold} or more: "
                   + ", ".join(f"{w}: {n}" for w, n in promoted.items()))
            for who in portfolios:
                jobs = [(who, k, c) for k, c in enumerate(full_chunks[who]) if not done(full_dir, who, k, c)]
                run_jobs(full_dir, jobs, [papers_prefix(prompt, c) for c in full_chunks[who]],
                         {who: portfolios[who]}, {**cfg, "cache": False})
            summarize(sorted(outline_dir.glob("chunk*.json")) + sorted(full_dir.glob("*/chunk*.json")))
            left = [(w, k) for w in portfolios for k, c in enumerate(full_chunks[w]) if not done(full_dir, w, k, c)]
            if left:
                log(f"Incomplete: {len(left)} full-portfolio requests failed; rerun to resume. No table written.")
                return 2
            for who in portfolios:
                scores[who] = {pid: row[who] for pid, row in coarse.items()}
                for k in range(len(full_chunks[who])):
                    scores[who].update(read_json(full_dir / who / f"chunk{k}.json")["scores"])
        else:
            prefixes = [papers_prefix(prompt, c) for c in chunks]
            # Chunk-major order: every participant reads the cache the first one wrote.
            jobs = [(who, k, chunk) for k, chunk in enumerate(chunks)
                    for who in portfolios if not done(scores_dir, who, k, chunk)]
            skipped = len(chunks) * len(portfolios) - len(jobs)
            if skipped:
                detail(f"Resuming: {skipped} requests already saved, {len(jobs)} to go")
            run_jobs(scores_dir, jobs, prefixes, portfolios, cfg)
            summarize([f for who in portfolios for f in sorted((scores_dir / who).glob("chunk*.json"))])
            left = [(who, k) for k, c in enumerate(chunks) for who in portfolios if not done(scores_dir, who, k, c)]
            if left:
                log(f"Incomplete: {len(left)} requests failed; rerun to resume. No table written.")
                return 2
            for who in portfolios:
                for k in range(len(chunks)):
                    scores[who].update(read_json(scores_dir / who / f"chunk{k}.json")["scores"])
        if group is not None:
            return write_group(args, cfg, via, day_dir, plan, papers, scores, coarse, legacy)
        if batch_file:
            by_listing: dict[str, list[dict]] = {}
            for p in papers:
                by_listing.setdefault(p["listing"], []).append(p)
            for listing, group in sorted(by_listing.items()):
                mine = {who: {p["id"]: scores[who][p["id"]] for p in group} for who in scores}
                for path in write_tables(tables, dt.date.fromisoformat(listing), group, mine, add=bool(args.late)):
                    log(f"{'Added' if args.late else 'Rescored'} {len(group)} paper(s) in {path}")
            publish_roster(tables, args.portfolios)
            write_late_message(args, cfg, via, sorted(scores), by_listing, len(dupes), promoted)
            return 0
        for path in write_tables(tables, date, papers, scores):
            detail(f"Wrote {path}")
        meta = write_meta(tables, date, [p["id"] for p in papers],
                          lambda wanted: {p["id"]: p for p in papers})
        for path in meta:
            detail(f"Wrote {path} (papers DataCite lacks)")
        publish_roster(tables, args.portfolios)
        if not args.test:
            write_commit_message(args, date, cfg, via, sorted(scores), len(papers), len(dupes),
                                 sum(len(read_json(m)) for m in meta), promoted=promoted)
            write_summary(date, len(papers))
        return 0
    except ScoringStopped as e:
        # A usage limit is the driver's to report (one line, with the reset time) when it runs
        # this; any other stop is said in every log.
        if str(e) == LIMIT_STOP:
            (detail if os.environ.get("MAPHUB_UNATTENDED") else log)(
                f"Stopping: {e}; the requests saved so far stay in the work dir, and a rerun resumes. No table written.")
        else:  # an outage, say: every log, and mh --status's last problem
            log(f"Error: stopped, {e}; the requests saved so far stay in the work dir, and a rerun resumes. "
                "No table written.")
        return 2
    except MapHubError as e:
        log(f"Error: {e}")
        return 1


if __name__ == "__main__":
    sys.exit(main())
