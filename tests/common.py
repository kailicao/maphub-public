"""Shared setup for the log-review tests: the scorer's modules, a scratch folder, the driver's
state pointed there, and ok(). Run each test file alone: python3 <file> (from any folder)."""
import datetime as dt, io, json, os, subprocess, sys, tempfile, contextlib
from pathlib import Path

# The checkout under test: MAPHUB_REPO if set, else the repository these tests are in (the folder above tests/)
REPO = Path(os.environ.get("MAPHUB_REPO") or Path(__file__).resolve().parent.parent)
sys.path.insert(0, str(REPO / "scorer"))
import daily_table as dtab  # noqa: E402
import driver  # noqa: E402
import local_run as lr  # noqa: E402

TMP = Path(tempfile.mkdtemp(prefix="logreview-", dir=os.environ.get("TMPDIR")))
B, F = dtab.BRIEF_ONLY, dtab.FULL_ONLY
E = dtab.EASTERN
FAILS = []


def ok(cond, what):
    print(("PASS " if cond else "FAIL ") + what)
    if not cond:
        FAILS.append(what)


def done():
    print(f"{'all passed' if not FAILS else str(len(FAILS)) + ' FAILED'} ({Path(sys.modules["__main__"].__file__).name})")
    sys.exit(1 if FAILS else 0)


def driver_state(name="driver"):
    """The driver's state and logs in a fresh scratch folder."""
    d = TMP / name
    d.mkdir()
    driver.STATE, driver.LOGS = d / "state", d / "logs"
    driver.STATE.mkdir()
    for attr, file in (("STATUS", "status.json"), ("PID", "driver.pid"), ("LIMIT", "limit.json"),
                       ("PROBLEM", "problem.json"), ("STOP", "stop"), ("HOLD", "hold"), ("YIELD", "yield"),
                       ("PUSH_DUE", "push-due")):
        setattr(driver, attr, driver.STATE / file)
    driver.due_now = lambda: False


def logtext():
    p = driver.log_path()
    return p.read_text() if p.exists() else ""


def fake_runner(body, name="fake.py"):
    """driver.RUNNER as a script with this body."""
    f = TMP / name
    f.write_text(body)
    driver.RUNNER = [sys.executable, str(f)]
    return f


def printing(lines):
    return "import sys\n" + "".join(f"print({l!r}, flush=True)\n" for l in lines)


def git(repo, *a, check=True):
    r = subprocess.run(["git", "-C", str(repo), *a], capture_output=True, text=True)
    if check and r.returncode:
        raise RuntimeError(f"git {a}: {r.stderr}")
    return r.stdout.strip()


def new_repo(path, branch="tables"):
    path.mkdir(parents=True)
    git(path, "init", "-q", "-b", branch)
    for k, v in (("user.name", "T"), ("user.email", "t@example.org"), ("commit.gpgsign", "false")):
        git(path, "config", k, v)
    return path


def captured(fn, *a, **k):
    """fn's result, stdout, and stderr."""
    out, err = io.StringIO(), io.StringIO()
    with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
        result = fn(*a, **k)
    return result, out.getvalue(), err.getvalue()
