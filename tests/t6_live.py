"""The scorer's queries to DataCite and arXiv, against the live services: the one test file that needs the network.

    python3 tests/t6_live.py      (about ten seconds; run by hand, not by run_all.sh)

The other tests use fake services, so they cannot tell a query the real service reads wrongly: Escaped as \\/, the
slash of old-style IDs (astro-ph/0601234) matched nothing at DataCite, every old paper was looked up one by one, and
searches of more than 27 were refused, which no offline test showed. Run this before committing a change to a query
that the scorer sends to DataCite or arXiv (DEVELOPMENT.md, Daily table). It checks, for both kinds of ID:

  - DataCite's search finds each paper itself, with no one-by-one lookup;
  - a full search (DATACITE_BATCH old-style IDs) is answered in one request, not refused and split;
  - arXiv's API returns each paper's title and primary category.
"""
from common import *  # noqa: F401,F403

OLD, NEW = "astro-ph/9805201", "1807.06209"  # Riess et al. 1998; Planck 2018 results VI

lacking, missed = dtab.datacite_check([OLD, NEW])
ok(lacking == [] and missed == [], f"DataCite's search finds an old-style and a new-style ID itself: missed {missed}")

calls = []
real_get = dtab.http_get
def counted(url, **kw):
    calls.append(url)
    return real_get(url, **kw)
dtab.http_get = counted
batch = [f"astro-ph/0301{n:03d}" for n in range(1, dtab.DATACITE_BATCH + 1)]  # each exists: January 2003 had more
lacking, missed = dtab.datacite_check(batch)
dtab.http_get = real_get
ok(len(calls) == 1, f"a full search of {len(batch)} old-style IDs in one request, not refused and split: {len(calls)} requests")
ok(len(missed) <= dtab.ONE_BY_ONE_WARN, f"the full search finds the papers itself: {len(missed)} looked up one by one")

papers = dtab.fetch_metadata([OLD, NEW])
ok(all(papers.get(i, {}).get("title") and papers[i].get("primary") for i in (OLD, NEW)),
   f"arXiv's API returns both kinds: {sorted(papers)}")
done()
