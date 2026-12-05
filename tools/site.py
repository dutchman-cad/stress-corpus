#!/usr/bin/env python3
"""Build the public results page: site/index.html and site/data.json, and the same numbers as
tables for other programs: site/releases.csv and site/results-by-release.csv.

Reads items.jsonl and results/*.jsonl from the repository root. Standard library only.
"""
import csv
import glob
import json
import os
import re
import statistics
import subprocess
import sys
from datetime import datetime, timezone

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from cluster import display, kind, load_known, normalise  # noqa: E402
from common import FAILURES, volume_matches  # noqa: E402

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
AXES = ["operation", "surface", "topology", "gap", "placement", "scale", "order"]
OUTCOMES = ["correct", "correct-refusal", "wrong-result", "wrong-refusal", "hang", "crash", "skipped", "source-failed"]
BATCH = 100
SNAPSHOT = "before-stress-test"
SNAPSHOT_LABEL = "Before stress test (2026-11-17, SolidCraft 0.43.0)"
# A release is on the trend when its lines cover at least this share of the corpus.
FULL_RUN = 0.9
REPO = "https://github.com/dutchman-cad/stress-corpus"
# The issues the page lists: SolidCraft's, and this corpus's own (items whose expectation is wrong).
ISSUE_REPOS = ("tangency-labs/solidcraft", "dutchman-cad/stress-corpus")
# Issues about the other routes (FreeCAD or Fusion through a converter) are left off the page.
OTHER_ROUTES = re.compile(r"freecad|fusion|dutchman", re.I)
# One run of the corpus in SolidWorks, one line per item, for the page's comparison tab.
SOLIDWORKS = os.path.join("comparisons", "solidworks.jsonl")
NOT_RUN = ("skipped", "source-failed")


def short_brief(text, limit=120):
    text = " ".join((text or "").split())
    if len(text) <= limit:
        return text
    return text[: limit - 1].rstrip() + "\u2026"


def build():
    items = read_items()
    index = {it["id"]: n for n, it in enumerate(items)}
    values = {a: sorted({it[a] for it in items}) for a in AXES}
    pos = {a: {v: n for n, v in enumerate(values[a])} for a in AXES}
    rows = [[it["id"]] + [pos[a][it[a]] for a in AXES] + [short_brief(it.get("brief"))] for it in items]

    results = {}
    builds = {}    # pipeline -> item index -> build of the newest re-run
    earlier = {}   # (pipeline, id) -> every first-run record
    reruns = []
    latest = {}
    for path in sorted(glob.glob(os.path.join(ROOT, "results", "*.jsonl"))):
        with open(path, encoding="utf-8") as f:
            for line in f:
                if not line.strip():
                    continue
                r = json.loads(line)
                n = index.get(r.get("id"))
                if n is None or r.get("outcome") not in OUTCOMES or not ours(r):
                    continue
                if r.get("rerun_of"):
                    reruns.append(r)
                else:
                    earlier.setdefault((r.get("pipeline") or "solidcraft", r["id"]), []).append(r)
                    put(results, index, r)
                    latest[(r.get("pipeline") or "solidcraft", r["id"])] = r
    for r in reruns:  # a re-check is newer than the result it re-checks
        put(results, index, r)
        latest[(r.get("pipeline") or "solidcraft", r["id"])] = r
        builds.setdefault(r.get("pipeline") or "solidcraft", {})[str(index[r["id"]])] = (
            r.get("build") or r.get("version") or "")
    issues = load_issues()
    fixed = fixed_since(reruns, earlier, issues)
    comparison = compare(index, results, builds, issues)
    lines = solidcraft_lines(index)
    return {
        "updated": datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M UTC"),
        "batch": BATCH,
        "outcomes": OUTCOMES,
        "axes": AXES,
        "values": values,
        "items": rows,
        "results": results,
        "issues": issues,
        "fixed": fixed,
        "causes": current_causes(latest.values(), issues),
        "history": history_totals(latest.values()),
        "trend": trend(items, lines),
        "solidworks": solidworks_comparison(items, lines),
        "compare": comparison,
        "progress": progress_totals(comparison, results),
        "repo": REPO,
    }


def ours(record):
    """Whether a results line is SolidCraft's own: the page reports SolidCraft only."""
    return (record.get("pipeline") or "solidcraft") == "solidcraft"


def release_of(record):
    """The release a results line was run on, as the trend names it: the version number in its
    `build` or `version` ("solidcraft-cli 0.53.0" and "solidcraft 0.53.0" are both 0.53.0), or
    that text without the program's name where it holds no version number (a commit)."""
    text = str(record.get("build") or record.get("version") or "").strip()
    m = re.search(r"\d+\.\d+\.\d+(?:-[0-9A-Za-z.]+)?", text)
    if m:
        return m.group(0)
    return re.sub(r"^solidcraft(-cli)?\s+", "", text)


def release_key(label):
    return [int(t) for t in re.findall(r"\d+", label)] + [label]


def rejudged(record, item):
    """A line's outcome by the item's expectations as they are now. Expectations are corrected over
    time (a refusal comes to be accepted, a volume is added), and a line keeps the outcome it was
    given when it ran; judging every release's lines against today's expectations keeps a
    correction to the corpus out of the trend. A refusal is right or wrong by today's `refusal_ok`;
    a built result with its measurements is right or wrong by today's `bodies` and `volume_mm3`.
    Anything else (a hang, a crash, a result without the measurements to judge it) stays as it is."""
    outcome = record["outcome"]
    exp = item.get("expected") or {}
    if outcome in ("correct-refusal", "wrong-refusal"):
        if "refusal_ok" not in exp:
            return outcome
        return "correct-refusal" if exp["refusal_ok"] else "wrong-refusal"
    measured = record.get("measured")
    if outcome in ("correct", "wrong-result") and isinstance(measured, dict):
        checks = []
        for key in ("bodies", "volume_mm3"):
            if key not in exp:
                continue
            got = measured.get(key)
            if isinstance(got, bool) or not isinstance(got, (int, float)):
                return outcome
            checks.append(got == exp[key] if key == "bodies" else volume_matches(got, exp[key]))
        if checks:
            return "correct" if all(checks) else "wrong-result"
    return outcome


def percentile(sorted_values, q):
    """The nearest-rank percentile of an ascending list."""
    if not sorted_values:
        return None
    rank = max(1, -(-q * len(sorted_values) // 100))
    return sorted_values[int(rank) - 1]


def trend(items, lines):
    """Per release with a full run: outcome counts and failure rate by today's expectations and as
    recorded, what changed since the release before it, and how long the items took where the
    lines say (`seconds`). A release whose lines cover under FULL_RUN of the corpus (a re-check of
    some failures) is left out and named in `partial`."""
    by_id = {it["id"]: it for it in items}
    runs, partial = full_runs(items, lines)
    full = []
    for label, recs in runs:
        now = {iid: rejudged(r, by_id[iid]) for iid, r in recs.items()}
        counts = {o: 0 for o in OUTCOMES}
        recorded = {o: 0 for o in OUTCOMES}
        for iid, r in recs.items():
            counts[now[iid]] += 1
            recorded[r["outcome"]] += 1
        run = sum(v for o, v in counts.items() if o not in ("skipped", "source-failed"))
        entry = {"release": label, "run": run, "counts": counts,
                 "failed": sum(counts[o] for o in FAILURES),
                 "recorded_failed": sum(recorded[o] for o in FAILURES),
                 "recorded_run": sum(v for o, v in recorded.items() if o not in ("skipped", "source-failed")),
                 "fixed": None, "broke": None, "times": times(recs.values(), run), "_now": now}
        if full:
            before = full[-1]["_now"]
            both = [i for i in now if i in before and "skipped" not in (now[i], before[i])
                    and "source-failed" not in (now[i], before[i])]
            entry["fixed"] = sum(before[i] in FAILURES and now[i] not in FAILURES for i in both)
            entry["broke"] = sum(before[i] not in FAILURES and now[i] in FAILURES for i in both)
        full.append(entry)
    for entry in full:
        del entry["_now"]
    return {"releases": full, "partial": partial}


def full_runs(items, lines):
    """The lines by release, oldest release first: ([(release, {item id: its newest line})] for
    the releases whose lines cover at least FULL_RUN of the corpus, and the rest as
    [{release, items}])."""
    releases = {}
    for r in lines:
        label = release_of(r)
        if label:
            releases.setdefault(label, {})[r["id"]] = r
    full, partial = [], []
    for label in sorted(releases, key=release_key):
        recs = releases[label]
        if len(recs) < FULL_RUN * len(items):
            partial.append({"release": label, "items": len(recs)})
        else:
            full.append((label, recs))
    return full, partial


RELEASE_COLUMNS = ["release", "items_run", "failed", "failure_rate_pct", "correct", "correct_refusal",
                   "wrong_refusal", "wrong_result", "hang", "crash", "skipped", "failed_as_recorded",
                   "items_run_as_recorded", "failure_rate_as_recorded_pct", "newly_passing", "newly_failing",
                   "items_timed", "median_s", "p90_s", "p99_s", "slowest_s", "over_10_s", "total_s", "jobs"]
ITEM_COLUMNS = ["id", "release", "outcome", "outcome_as_recorded", "seconds", "jobs", "signature"] + AXES


def csv_tables(items, lines):
    """The trend as two tables, each a list of rows under its header: one row per release on the
    trend (RELEASE_COLUMNS: the page's two tables side by side), and one row per item and release
    (ITEM_COLUMNS: the outcome by today's expectations and as recorded, how long the item took
    where the line says, the failure's signature, and the item's axes). An empty cell is a value
    that is not there: a release with no times, a line with no `seconds`."""
    by_id = {it["id"]: it for it in items}
    pct = lambda a, b: "%.2f" % (100 * a / b) if b else ""
    blank = lambda v: "" if v is None else v
    releases = []
    for r in trend(items, lines)["releases"]:
        c, t = r["counts"], r["times"] or {}
        releases.append([r["release"], r["run"], r["failed"], pct(r["failed"], r["run"]), c["correct"],
                         c["correct-refusal"], c["wrong-refusal"], c["wrong-result"], c["hang"], c["crash"],
                         c["skipped"], r["recorded_failed"], r["recorded_run"],
                         pct(r["recorded_failed"], r["recorded_run"]), blank(r["fixed"]), blank(r["broke"]),
                         blank(t.get("timed")), blank(t.get("median")), blank(t.get("p90")), blank(t.get("p99")),
                         blank(t.get("slowest")), blank(t.get("over10")),
                         "" if not t else round(t["total"], 2), " ".join(str(j) for j in t.get("jobs", []))])
    rows = []
    for label, recs in full_runs(items, lines)[0]:
        for iid in sorted(recs):
            r, item = recs[iid], by_id[iid]
            number = lambda v: v if isinstance(v, (int, float)) and not isinstance(v, bool) else ""
            rows.append([iid, label, rejudged(r, item), r["outcome"], number(r.get("seconds")),
                         number(r.get("jobs")), " ".join(str(r.get("signature") or "").split())]
                        + [item.get(a, "") for a in AXES])
    return [RELEASE_COLUMNS] + releases, [ITEM_COLUMNS] + rows


def solidcraft_lines(index):
    """Every SolidCraft results line with an item of the corpus and a known outcome, in the order
    the files hold them: within a release a later line is the newer one."""
    lines = []
    for path in sorted(glob.glob(os.path.join(ROOT, "results", "*.jsonl"))):
        with open(path, encoding="utf-8") as f:
            for line in f:
                if not line.strip():
                    continue
                r = json.loads(line)
                if r.get("id") in index and r.get("outcome") in OUTCOMES and ours(r):
                    lines.append(r)
    return lines


def read_items():
    items = []
    with open(os.path.join(ROOT, "items.jsonl"), encoding="utf-8") as f:
        for line in f:
            if line.strip():
                items.append(json.loads(line))
    items.sort(key=lambda i: i["id"])
    return items


def times(records, run):
    """How long a release's items took, from the lines that say (`seconds`, the checker's wall
    clock for the item's script); None unless at least FULL_RUN of the `run` items that were run
    have a time or hung (a few failures timed in a re-check say nothing about the release). A
    hang is counted, not timed: it ran to the limit."""
    took = sorted(r["seconds"] for r in records
                  if r["outcome"] not in ("hang", "skipped", "source-failed")
                  and isinstance(r.get("seconds"), (int, float)) and not isinstance(r.get("seconds"), bool))
    hangs = sum(r["outcome"] == "hang" for r in records)
    if not took or len(took) + hangs < FULL_RUN * run:
        return None
    jobs = sorted({r["jobs"] for r in records if isinstance(r.get("jobs"), int) and not isinstance(r.get("jobs"), bool)})
    return {"timed": len(took), "median": statistics.median(took), "p90": percentile(took, 90),
            "p99": percentile(took, 99), "slowest": took[-1], "total": sum(took),
            "over10": sum(t > 10 for t in took),
            "hangs": hangs, "jobs": jobs}


def solidworks_lines():
    """SolidWorks' results lines by item id ({} when the file is not there); a later line for an item
    replaces an earlier one."""
    lines = {}
    try:
        with open(os.path.join(ROOT, SOLIDWORKS), encoding="utf-8") as f:
            for line in f:
                if line.strip():
                    r = json.loads(line)
                    if r.get("outcome") in OUTCOMES:
                        lines[r["id"]] = r
    except OSError:
        return {}
    return lines


def solidworks_pairs(items, lines, sw):
    """SolidCraft's newest full run (its release) and, per item, (item, SolidWorks line, SolidCraft line),
    each line's outcome by today's expectations; a line is None where that program has none. None when
    there is no SolidWorks line or no full SolidCraft run."""
    runs = full_runs(items, lines)[0]
    if not sw or not runs:
        return None
    release, sc = runs[-1]
    judged = lambda r, it: dict(r, outcome=rejudged(r, it)) if r else None
    return release, [(it, judged(sw.get(it["id"]), it), judged(sc.get(it["id"]), it)) for it in items]


def solidworks_comparison(items, lines, sw=None):
    """SolidWorks' one run against SolidCraft's newest full run, on the items both ran, both judged by
    today's expectations: outcome counts, the items one passes and the other fails, failure rates along
    each axis, and run times. None without SolidWorks results or a full SolidCraft run."""
    sw = solidworks_lines() if sw is None else sw
    paired = solidworks_pairs(items, lines, sw)
    if paired is None:
        return None
    release, pairs = paired
    ran = lambda r: r is not None and r["outcome"] not in NOT_RUN
    counts = {p: {o: 0 for o in OUTCOMES} for p in ("solidworks", "solidcraft")}
    agree = {"both_pass": 0, "solidworks_fails": [], "solidcraft_fails": [], "both_fail": []}
    axes = {a: {} for a in AXES}
    left_out = {"solidworks": 0, "solidcraft": 0}
    shared = []
    for it, a, b in pairs:
        if not ran(a) or not ran(b):
            left_out["solidworks"] += not ran(a)
            left_out["solidcraft"] += ran(a) and not ran(b)
            continue
        shared.append((it, a, b))
        counts["solidworks"][a["outcome"]] += 1
        counts["solidcraft"][b["outcome"]] += 1
        fa, fb = a["outcome"] in FAILURES, b["outcome"] in FAILURES
        if fa or fb:
            agree["both_fail" if fa and fb else "solidworks_fails" if fa else "solidcraft_fails"].append(it["id"])
        else:
            agree["both_pass"] += 1
        for axis in AXES:
            t = axes[axis].setdefault(it.get(axis, ""), [0, 0, 0])
            t[0] += 1
            t[1] += fa
            t[2] += fb
    steps = lambda r: dict(r, seconds=(r.get("phases") or {}).get("build"))
    took = lambda recs: [r["seconds"] for r in recs if r["outcome"] != "hang" and isinstance(r.get("seconds"), (int, float))
                         and not isinstance(r.get("seconds"), bool)]
    by_op = {}
    for it, a, b in shared:
        by_op.setdefault(it.get("operation", ""), ([], []))
        by_op[it.get("operation", "")][0].append(steps(a))
        by_op[it.get("operation", "")][1].append(b)
    op_times = []
    for op, (ra, rb) in sorted(by_op.items()):
        ta, tb = took(ra), took(rb)
        op_times.append([op, len(ra), statistics.median(ta) if ta else None, statistics.median(tb) if tb else None])
    versions = sorted({r.get("version") or r.get("build") or "" for r in sw.values()} - {""})
    return {"solidworks": ", ".join(versions) or "SolidWorks", "solidcraft": release, "items": len(shared),
            "counts": counts, "agree": agree, "left_out": left_out,
            "axes": {a: [[v] + t for v, t in sorted(axes[a].items())] for a in AXES},
            "times": {"solidworks_steps": times([steps(a) for _, a, _ in shared], len(shared)),
                      "solidworks": times([a for _, a, _ in shared], len(shared)),
                      "solidcraft": times([b for _, _, b in shared], len(shared))},
            "op_times": op_times}


SOLIDWORKS_COLUMNS = (["id", "solidworks_outcome", "solidworks_s", "solidworks_steps_s", "solidworks_signature",
                       "solidcraft_release", "solidcraft_outcome", "solidcraft_s", "solidcraft_signature"] + AXES)


def solidworks_table(items, lines, sw=None):
    """One row per item (SOLIDWORKS_COLUMNS): SolidWorks' outcome, time and error beside SolidCraft's on
    its newest full run, both by today's expectations; empty cells where a program has no line or no
    time. Only the header when there is nothing to compare."""
    sw = solidworks_lines() if sw is None else sw
    paired = solidworks_pairs(items, lines, sw)
    if paired is None:
        return [SOLIDWORKS_COLUMNS]
    release, pairs = paired
    number = lambda v: v if isinstance(v, (int, float)) and not isinstance(v, bool) else ""
    text = lambda r: " ".join(str(r.get("signature") or "").split())
    rows = [SOLIDWORKS_COLUMNS]
    for it, a, b in pairs:
        a, b = a or {}, b or {}
        rows.append([it["id"], a.get("outcome", ""), number(a.get("seconds")),
                     number((a.get("phases") or {}).get("build")), text(a), release if b else "",
                     b.get("outcome", ""), number(b.get("seconds")), text(b)] + [it.get(x, "") for x in AXES])
    return rows


def snapshot_results(index):
    """Results frozen in the snapshot tag, read with git show. None when the tag is not there."""
    def git(*args):
        return subprocess.run(["git", "-C", ROOT] + list(args), capture_output=True, text=True,
                              encoding="utf-8", check=True).stdout
    try:
        names = [n for n in git("ls-tree", "-r", "--name-only", SNAPSHOT, "results/").split("\n")
                 if n.endswith(".jsonl")]
        blobs = [git("show", "%s:%s" % (SNAPSHOT, n)) for n in sorted(names)]
    except (OSError, subprocess.CalledProcessError):
        return None
    then, recs = {}, {}
    for blob in blobs:
        for line in blob.splitlines():
            if not line.strip():
                continue
            r = json.loads(line)
            n = index.get(r.get("id"))
            if n is None or r.get("outcome") not in OUTCOMES or not ours(r):
                continue
            pipe = r.get("pipeline") or "solidcraft"
            put(then, index, r)
            recs[(pipe, r["id"])] = r
    return then, recs


def newest_build(builds):
    seen = {b for per in builds.values() for b in per.values() if b}
    def key(b):
        return [int(t) if t.isdigit() else 0 for t in re.findall(r"\d+", b)] + [b]
    return max(seen, key=key) if seen else ""


def compare(index, results, builds, issues):
    """The snapshot against now: the per-cause table, and the data for the two grids."""
    snap = snapshot_results(index)
    if snap is None:
        return None
    then, recs = snap
    known_urls = {k: str(v).split() for k, v in load_known(os.path.join(ROOT, "known.json")).items()}
    titles = {i["url"]: "%s#%d %s" % (i["repo"].split("/")[1], i["number"], i["title"])
              for i in issues.get("issues", [])}
    ids = sorted(index, key=index.get)
    causes = {}
    for (pipe, iid), rec in recs.items():
        if rec["outcome"] not in FAILURES:
            continue
        key, url, text = cause_of(rec, known_urls)
        c = causes.setdefault((pipe, key), {"pipeline": pipe, "issue": url,
                                            "cause": titles.get(url) or text or url,
                                            "then": 0, "now": 0, "builds": set()})
        c["then"] += 1
        n = str(index[iid])
        now = results.get(pipe, {}).get(n)
        if now and now[0] in (0, 1):
            c["now"] += 1
            if builds.get(pipe, {}).get(n):
                c["builds"].add(builds[pipe][n])
    out = sorted(causes.values(), key=lambda c: (-c["then"], c["cause"]))
    for c in out:
        c["builds"] = sorted(c["builds"])
    return {"label": SNAPSHOT_LABEL, "then": then, "builds": builds,
            "newest": newest_build(builds), "causes": out}


def progress_totals(comparison, results):
    """Snapshot failures now passing, and regressions, shared by every progress display."""
    out = {}
    if not comparison:
        return out
    for pipe, then in comparison['then'].items():
        now = results.get(pipe, {})
        builds = comparison['builds'].get(pipe, {})
        st = dict(fixed=0, reg=0, still=0, rerun=0, notyet=0, thenFail=0,
                  fixedIds=[], regIds=[], changes={})
        for n, old in then.items():
            a, b = old[0], now.get(n, [6])[0]
            rerun = bool(builds.get(n))
            st['rerun'] += rerun
            if a in (2, 3, 4, 5):
                st['thenFail'] += 1
                st['notyet'] += not rerun
                if b in (0, 1):
                    st['fixed'] += 1
                    st['fixedIds'].append(int(n))
                    st['changes'][n] = 'fix'
                else:
                    st['still'] += 1
            elif a in (0, 1) and b in (2, 3, 4, 5):
                st['reg'] += 1
                st['regIds'].append(int(n))
                st['changes'][n] = 'reg'
            elif a != b and rerun:
                st['changes'][n] = 'chg'
        out[pipe] = st
    return out


def put(results, index, r):
    sig = short_brief(r.get("signature") or "", 160)
    results.setdefault(r.get("pipeline") or "solidcraft", {})[str(index[r["id"]])] = [
        OUTCOMES.index(r["outcome"]), sig, r.get("link") or ""]


def load_issues():
    try:
        with open(os.path.join(ROOT, "site", "issues.json"), encoding="utf-8") as f:
            data = json.load(f)
        data["issues"] = [i for i in data.get("issues", []) if i.get("repo") in ISSUE_REPOS
                          and not OTHER_ROUTES.search(i.get("title") or "")]
        return data
    except (OSError, ValueError):
        return {"updated": "", "issues": []}


def cause_of(rec, known_urls):
    """Name the cause behind a failing result: its issue when it has one, else its signature."""
    key = " | ".join((rec.get("pipeline", ""), kind(rec["outcome"]), normalise(rec.get("signature") or "")))
    urls = known_urls.get(key, [])
    if rec.get("link"):
        urls = [rec["link"]]
    if urls:
        return urls[0], urls[0], ""
    return key, "", display(rec.get("signature") or "") or rec["outcome"]


def current_causes(records, issues):
    """Current failures by pipeline and cause, including routes absent from the snapshot."""
    known = {k: str(v).split() for k, v in load_known(os.path.join(ROOT, "known.json")).items()}
    titles = {i["url"]: i["title"] for i in issues.get("issues", [])}
    groups = {}
    for r in records:
        if r["outcome"] not in FAILURES:
            continue
        key, url, text = cause_of(r, known)
        pipe = r.get("pipeline") or "solidcraft"
        g = groups.setdefault((pipe, key), {"pipeline": pipe, "issue": url,
                                            "cause": titles.get(url) or text or url, "items": []})
        g["items"].append(r["id"])
    for g in groups.values():
        g["items"].sort()
    return sorted(groups.values(), key=lambda g: (-len(g["items"]), g["cause"]))


def history_totals(records):
    totals = {}
    for r in records:
        h = r.get("history")
        if not h:
            continue
        t = totals.setdefault(r["pipeline"], {"mapped": 0, "total": 0})
        for k in t:
            t[k] += h[k]
    return totals


def fixed_since(reruns, earlier, issues):
    """Items that failed on an earlier build and pass on the build a re-run used."""
    known_urls = {k: str(v).split() for k, v in load_known(os.path.join(ROOT, "known.json")).items()}
    titles = {i["url"]: "%s#%d %s" % (i["repo"].split("/")[1], i["number"], i["title"])
              for i in issues.get("issues", [])}
    groups, checked, still = {}, 0, 0
    per_pipeline = {}
    for r in reruns:
        pipe = r.get("pipeline") or "solidcraft"
        olds = [o for o in earlier.get((pipe, r["id"]), []) if o.get("outcome") in FAILURES]
        want = str(r["rerun_of"]).strip().lower()
        match = [o for o in olds if want in (str(o.get("version", "")).lower(), str(o.get("build", "")).lower())]
        old = (match or olds or [None])[-1]
        if old is None:
            continue
        checked += 1
        per_pipeline[pipe] = per_pipeline.get(pipe, 0) + 1
        if r["outcome"] not in ("correct", "correct-refusal"):
            still += 1
            continue
        key, url, text = cause_of(old, known_urls)
        to = r.get("build") or r.get("version") or ""
        g = groups.setdefault((pipe, key, str(r["rerun_of"]), to), {
            "pipeline": pipe, "issue": url, "cause": titles.get(url) or text or url,
            "from": str(r["rerun_of"]), "to": to, "items": []})
        g["items"].append(r["id"])
    out = sorted(groups.values(), key=lambda g: (-len(g["items"]), g["cause"]))
    for g in out:
        g["items"].sort()
    return {"checked": checked, "still": still, "groups": out, "per_pipeline": per_pipeline}


DOWNLOADS = ('<p class="mut downloads">As tables for a spreadsheet or a script: <a href="releases.csv">releases.csv</a> '
             '(one row per release: these numbers and the run times) and <a href="results-by-release.csv">'
             'results-by-release.csv</a> (one row per item and release: its outcome, how long it took where that was '
             'recorded, the error and the item\'s axes).</p>')


def static_content(data):
    """Readable, complete result sections for browsers without JavaScript."""
    from html import escape
    e = lambda value: escape(str(value), quote=True)
    names = ["Correct", "Correct refusal", "Wrong result", "Wrong refusal", "Hang", "Crash", "Skipped", "Source failed"]

    def table(heads, rows):
        if len(rows) > 10:
            return table(heads, rows[:10]) + '<details><summary class="table-toggle">Show all %d rows</summary>%s</details>' % (len(rows), table_full(heads, rows[10:]))
        return table_full(heads, rows)

    def table_full(heads, rows):
        return '<div class="card scroll"><table><thead><tr>' + ''.join(
            '<th scope="col">' + e(h) + '</th>' for h in heads
        ) + '</tr></thead><tbody>' + ''.join(
            '<tr>' + ''.join('<td style="white-space:normal">' + str(c) + '</td>' for c in row) + '</tr>'
            for row in rows
        ) + '</tbody></table></div>'

    def item_list(items):
        return '<details class="item-list"><summary>%d item IDs</summary><p>%s</p></details>' % (len(items), e(' '.join(items)))

    def cause(g):
        return '<a href="' + e(g['issue']) + '">' + e(g['cause']) + '</a>' if g['issue'] else e(g['cause'])

    def counts(pipe, source=None):
        out = [0] * len(OUTCOMES)
        for r in (source if source is not None else data['results']).get(pipe, {}).values():
            out[r[0]] += 1
        return out

    def grid(results):
        colors = ['pass', 'pass', 'fail', 'fail', 'hang', 'hang', 'skip', 'source']
        paths = {}
        for n in range(len(data['items'])):
            r = results.get(str(n))
            col = colors[r[0]] if r else 'none'
            paths.setdefault(col, []).append('M%d %dh1v1h-1z' % (n % BATCH, n // BATCH))
        cells = ''.join('<path fill="var(--%s)" d="%s"/>' % (col, ''.join(parts)) for col, parts in paths.items())
        return '<svg class="fallback-grid" role="img" aria-label="All tasks in ID order; outcome counts in the route comparison table" viewBox="0 0 %d %d">%s</svg>' % (
            BATCH, max(1, (len(data['items']) + BATCH - 1) // BATCH), cells)

    def trend_chart(rel):
        """Failure rate by release as an inline SVG: by today's expectations, and as recorded."""
        if len(rel) < 2:
            return ''
        W, H, left, right, top, bottom = 720, 250, 44, 16, 30, 34
        rates = [(100 * r['failed'] / r['run'] if r['run'] else 0,
                  100 * r['recorded_failed'] / r['recorded_run'] if r['recorded_run'] else 0) for r in rel]
        peak = max(max(pair) for pair in rates)
        step = 1 if peak <= 5 else 2 if peak <= 10 else 5 if peak <= 25 else 10
        ymax = step * (int(peak // step) + 1)
        x = lambda i: left + (W - left - right) * (i + 0.5) / len(rel)
        y = lambda v: top + (H - top - bottom) * (1 - v / ymax)
        out = ['<svg class="trend-chart" viewBox="0 0 %d %d" role="img" aria-label="Failure rate by release; the table below holds the same numbers">' % (W, H)]
        for k in range(int(ymax // step) + 1):
            v = k * step
            out.append('<line x1="%d" x2="%d" y1="%.1f" y2="%.1f" stroke="var(--line)" stroke-width="1"/>' % (left, W - right, y(v), y(v)))
            out.append('<text x="%d" y="%.1f" text-anchor="end" dominant-baseline="middle">%d%%</text>' % (left - 6, y(v), v))
        for i, r in enumerate(rel):
            out.append('<text x="%.1f" y="%d" text-anchor="middle">%s</text>' % (x(i), H - bottom + 16, e(short_release(r['release']))))
        # the recorded rate first, so today's line is drawn over it
        for which, stroke, dash, name in ((1, 'var(--mut)', ' stroke-dasharray="5 4"', 'As recorded at the time'),
                                          (0, 'var(--fail)', '', "By today's expectations")):
            pts = ' '.join('%.1f,%.1f' % (x(i), y(rates[i][which])) for i in range(len(rel)))
            out.append('<polyline fill="none" stroke="%s" stroke-width="2"%s points="%s"/>' % (stroke, dash, pts))
            for i, r in enumerate(rel):
                out.append('<circle cx="%.1f" cy="%.1f" r="%s" fill="%s" stroke="var(--card)" stroke-width="2"><title>%s</title></circle>' % (
                    x(i), y(rates[i][which]), 5 if which == 0 else 4, stroke,
                    e('%s, %s: %.2f%% failed' % (r['release'], name.lower(), rates[i][which]))))
        for i in range(len(rel)):
            out.append('<text class="trend-value" x="%.1f" y="%.1f" text-anchor="middle">%.1f%%</text>' % (
                x(i), y(rates[i][0]) + (18 if rates[i][0] < rates[i][1] else -10), rates[i][0]))
        out.append('</svg>')
        legend = ('<p class="legend trend-legend"><span><i class="sw" style="background:var(--fail)"></i>By today\'s expectations</span>'
                  '<span><i class="sw dashed"></i>As recorded at the time</span></p>')
        return legend + '<div class="card scroll">' + ''.join(out) + '</div>'

    def short_release(label):
        return re.sub(r'-nightly\.(\d{4})(\d{2})(\d{2})$', r' nightly \2-\3', label)

    def trend_section(tr):
        rel = tr['releases']
        if not rel:
            return '<p class="mut">No release has a full run yet.</p>'
        share = lambda a, b: ('%.2f%%' % (100 * a / b)) if b else '–'
        num = lambda n: format(n, ',')
        rows = []
        for r in rel:
            c = r['counts']
            rows.append((e(short_release(r['release'])), num(r['run']), num(r['failed']),
                         '<b>' + share(r['failed'], r['run']) + '</b>',
                         share(c['wrong-refusal'], r['run']), share(c['hang'], r['run']),
                         share(c['wrong-result'] + c['crash'], r['run']),
                         share(r['recorded_failed'], r['recorded_run']),
                         '–' if r['fixed'] is None else num(r['fixed']),
                         '–' if r['broke'] is None else num(r['broke'])))
        last = rel[-1]
        lead = 'On %s, %s of %s items run failed (%s).' % (
            e(short_release(last['release'])), num(last['failed']), num(last['run']), share(last['failed'], last['run']))
        if len(rel) > 1:
            prev = rel[-2]
            lead += ' On %s it was %s. Since then %s failing items pass and %s passing items fail.' % (
                e(short_release(prev['release'])), share(prev['failed'], prev['run']), num(last['fixed']), num(last['broke']))
        note = ('<p class="mut">Every release is judged by the expectations the corpus has now, so a correction '
                'to the corpus does not show as a change in SolidCraft; "as recorded" is the rate from the outcomes '
                'written down when the release was run. Skipped items are left out. A hang is an item with no result in the time limit.')
        if tr['partial']:
            note += ' Not shown, because only some items were run on them: ' + ', '.join(
                '%s (%s items)' % (e(short_release(p['release'])), num(p['items'])) for p in tr['partial']) + '.'
        note += '</p>' + DOWNLOADS
        return '<p>' + lead + '</p>' + trend_chart(rel) + table_full(
            ['Release', 'Items run', 'Failed', 'Failure rate', 'Wrong refusals', 'Hangs', 'Wrong results and crashes',
             'Failure rate as recorded', 'Newly passing', 'Newly failing'], rows) + note

    def times_section(tr):
        rel = [r for r in tr['releases'] if r['times']]
        if not rel:
            return ('<p class="mut">No run so far recorded how long each item took. <code>scripts.py --check</code> '
                    'now writes it on every line (<code>seconds</code>), so the next full run will show here.</p>')
        sec = lambda v: ('%.2f s' % v) if v < 10 else ('%.1f s' % v) if v < 100 else ('%.0f s' % v)
        rows = []
        for r in rel:
            t = r['times']
            rows.append((e(short_release(r['release'])), format(t['timed'], ','), '<b>' + sec(t['median']) + '</b>',
                         sec(t['p90']), sec(t['p99']), sec(t['slowest']), format(t['over10'], ','),
                         format(t['hangs'], ','), '%.1f h' % (t['total'] / 3600) if t['total'] >= 360 else '%.0f s' % t['total'],
                         e(', '.join(str(j) for j in t['jobs'])) or '–'))
        missing = [short_release(r['release']) for r in tr['releases'] if not r['times']]
        note = ('<p class="mut">Seconds on the wall clock for one item\'s whole script, as the checker measured it. '
                'A hang ran to the time limit and is counted, not timed. Times compare between runs made on the same '
                'computer with the same number of items at a time.')
        if missing:
            note += ' Not recorded for ' + e(', '.join(missing)) + '.'
        return table_full(['Release', 'Items timed', 'Median', '90th percentile', '99th percentile', 'Slowest',
                           'Over 10 s', 'Hangs', 'Total', 'At a time'], rows) + note + '</p>' + DOWNLOADS.replace(
                               'class="mut downloads"', 'class="mut"')

    def solidworks_sections(cmp):
        """The comparison tab: outcomes side by side, failure rate along each axis, and run times."""
        if not cmp:
            return {'solidworks-summary': '<p class="mut">No SolidWorks results to compare with yet.</p>',
                    'solidworks-axes': '', 'solidworks-times': ''}
        num = lambda n: format(n, ',')
        share = lambda a, b: ('%.2f%%' % (100 * a / b)) if b else '–'
        sec = lambda v: '–' if v is None else ('%.2f s' % v) if v < 10 else ('%.1f s' % v) if v < 100 else ('%.0f s' % v)
        sw, sc = e(cmp['solidworks']), 'SolidCraft ' + e(short_release(cmp['solidcraft']))
        n, ag = cmp['items'], cmp['agree']
        cw, cc = cmp['counts']['solidworks'], cmp['counts']['solidcraft']
        fw, fc = sum(cw[o] for o in FAILURES), sum(cc[o] for o in FAILURES)
        out = {}
        rows = [(name, num(cw[o]), num(cc[o])) for o, name in (
            ('correct', 'Correct'), ('correct-refusal', 'Correct refusal'), ('wrong-refusal', 'Wrong refusal'),
            ('wrong-result', 'Wrong result'), ('hang', 'Hang'), ('crash', 'Crash'))]
        rows.append(('<b>Failed</b>', '<b>%s (%s)</b>' % (num(fw), share(fw, n)), '<b>%s (%s)</b>' % (num(fc), share(fc, n))))
        lists = [('%s fails and %s passes' % ('SolidWorks', sc), ag['solidworks_fails']),
                 ('%s fails and SolidWorks passes' % sc, ag['solidcraft_fails']), ('Both fail', ag['both_fail'])]
        out['solidworks-summary'] = (
            '<p>On the %s items both ran, %s failed %s (%s) and %s failed %s (%s).</p>' % (
                num(n), sw, num(fw), share(fw, n), sc, num(fc), share(fc, n))
            + table_full(['Outcome', sw, sc], rows)
            + '<h3>Item by item</h3>' + table_full(['', sc + ' passes', sc + ' fails'], [
                ('<b>SolidWorks passes</b>', num(ag['both_pass']), num(len(ag['solidcraft_fails']))),
                ('<b>SolidWorks fails</b>', num(len(ag['solidworks_fails'])), num(len(ag['both_fail'])))])
            + ''.join('<details class="item-list"><summary>%s: %s item%s</summary><p>%s</p></details>' % (
                label, num(len(ids)), '' if len(ids) == 1 else 's', e(' '.join(ids))) for label, ids in lists if ids)
            + '<p class="mut">Both programs are judged by the expectations the corpus has now. Items one of them did '
              'not run are left out: %s that SolidWorks did not run%s. SolidWorks was run once; the SolidCraft column '
              'is SolidCraft\'s newest full run, so it moves on with each release.</p>' % (
                  num(cmp['left_out']['solidworks']), ', and %s more that SolidCraft did not' % num(
                      cmp['left_out']['solidcraft']) if cmp['left_out']['solidcraft'] else '')
            + '<p class="mut">Item by item as a table: <a href="solidworks.csv">solidworks.csv</a> (each item\'s '
              'outcome, time and error in both programs, and its axes).</p>')
        diff = lambda a, b, t: ('%+.1f' % (100.0 * (a - b) / t)).replace('-', '−').replace('+0.0', '0.0').replace('−0.0', '0.0')
        axes = ''
        for axis in AXES:
            rows = sorted(cmp['axes'][axis], key=lambda r: (-max(r[2], r[3]) / r[1], r[0]))
            axes += '<h3>' + e(axis.capitalize()) + '</h3>' + table_full(
                [axis.capitalize(), 'Items', 'SolidWorks failed', 'SolidWorks rate', 'SolidCraft failed', 'SolidCraft rate',
                 'Difference (points)'],
                [(e(v), num(t), num(a), share(a, t), num(b), share(b, t), diff(a, b, t)) for v, t, a, b in rows])
        out['solidworks-axes'] = ('<p class="mut">The failure rate on the items both ran, one axis at a time, highest '
                                  'first. A negative difference means SolidWorks fails less often.</p>' + axes)
        t = cmp['times']
        rows = []
        for label, tt in (('SolidWorks, the steps', t['solidworks_steps']), ('SolidWorks, whole item', t['solidworks']),
                          (sc, t['solidcraft'])):
            if tt:
                rows.append((label, num(tt['timed']), '<b>' + sec(tt['median']) + '</b>', sec(tt['p90']), sec(tt['p99']),
                             sec(tt['slowest']), num(tt['over10']), num(tt['hangs']),
                             '%.1f h' % (tt['total'] / 3600) if tt['total'] >= 360 else '%.0f s' % tt['total'],
                             e(', '.join(str(j) for j in tt['jobs'])) or '–'))
        ratio = lambda a, b: '–' if not a or not b else ('%.0f×' % (a / b)) if a / b >= 10 else ('%.1f×' % (a / b))
        out['solidworks-times'] = (
            table_full(['Program', 'Items timed', 'Median', '90th percentile', '99th percentile', 'Slowest', 'Over 10 s',
                        'Hangs', 'Total', 'At a time'], rows)
            + '<h3>Median time by operation</h3>' + table_full(
                ['Operation', 'Items', 'SolidWorks, the steps', sc, 'SolidWorks ÷ SolidCraft'],
                [(e(op), num(k), sec(a), sec(b), ratio(a, b)) for op, k, a, b in cmp['op_times']])
            + '<p class="mut">Seconds on the wall clock, on the items both ran. "The steps" is the item\'s script alone; '
              '"whole item" adds what the SolidWorks runner does around it: measuring the result, clearing the part for '
              'the next item, and a new part every 100 items. SolidCraft\'s time is the checker\'s wall clock for the '
              'item\'s whole script. The two were run by different harnesses, with different numbers of items at a '
              'time, so take the comparison as a rough guide.'
            + ('' if t['solidcraft'] else ' SolidCraft\'s run recorded no times.') + '</p>')
        return out

    c = counts('solidcraft')
    fixed = data['progress'].get('solidcraft', {}).get('fixed', 0)
    stats = [('Items', len(data['items']), 'In the corpus'), ('Correct', c[0] + c[1], 'Including correct refusals'),
             ('Wrong', c[2] + c[3], 'wrong results + wrong refusals'), ('Hangs', c[4], 'Time limit exceeded'),
             ('Issues filed', len(data['issues']['issues']), 'Across the corpus'), ('Fixed', fixed, 'Failed before stress test; now passing')]
    content = {'stats': ''.join('<div class="stat"><b>' + format(n, ',') + '</b><span>' + label + '</span><small>' + note + '</small></div>' for label, n, note in stats)}
    content['regressions'] = ''
    content['trend'] = trend_section(data['trend'])
    content['times'] = times_section(data['trend'])
    content.update(solidworks_sections(data.get('solidworks')))
    fallback = {key: '' for key in ('the-grid', 'where-the-fails-are',
                                  'current-failures-by-cause', 'one-axis-at-a-time', 'fixed-since',
                                  'before-stress-test-vs-now', 'issues-from-the-corpus')}
    fallback['progress-banner'] = ''
    if not data['compare']:
        fallback['before-stress-test-vs-now'] = '<p>No before-stress-test results to compare with.</p>'
    routes = [('solidcraft', 'SolidCraft')]
    for pipe, label in routes:
        if pipe not in data['results']:
            continue
        heading = '<h3>' + label + '</h3>'
        results = data['results'][pipe]
        rate = lambda a, b: ('%.1f%%' % (100 * a / b)) if b else '-'
        fallback['the-grid'] += heading + '<p>Each row is one batch of 100. Red is a bug found; grey is not tried yet. Green: pass; yellow: hang or crash.</p>' + grid(results)
        groups = [g for g in data['causes'] if g['pipeline'] == pipe]
        fallback['current-failures-by-cause'] += heading + table(['Cause', 'Failed items', 'Items'], [
            (cause(g), len(g['items']), item_list(g['items'])) for g in groups])
        groups = [g for g in data['fixed']['groups'] if g['pipeline'] == pipe]
        checked = data['fixed']['per_pipeline'].get(pipe, 0)
        fallback['fixed-since'] += heading + '<p>%d of %d re-checked items that failed before now pass.</p>' % (sum(len(g['items']) for g in groups), checked) + table(
            ['Cause', 'Before', 'Now', 'Fixed', 'Items'], [(cause(g), e(g['from']), e(g['to']), len(g['items']), item_list(g['items'])) for g in groups])
        tallies = {a: [[0, 0] for _ in data['values'][a]] for a in AXES}
        heat = {}
        for n, r in results.items():
            if r[0] in (6, 7):
                continue
            item = data['items'][int(n)]
            fail = int(r[0] in (2, 3, 4, 5))
            for i, axis in enumerate(AXES):
                t = tallies[axis][item[i + 1]]
                t[0] += 1
                t[1] += fail
            t = heat.setdefault((item[1], item[3]), [0, 0])
            t[0] += 1
            t[1] += fail
        fallback['where-the-fails-are'] += heading + table(['Operation'] + data['values']['topology'], [
            [e(op)] + ['%d/%d' % (heat[(i, j)][1], heat[(i, j)][0]) if (i, j) in heat else '–'
                       for j in range(len(data['values']['topology']))] for i, op in enumerate(data['values']['operation'])])
        fallback['one-axis-at-a-time'] += heading + table(['Axis', 'Value', 'Fail rate', 'Done'], [
            (axis, e(value), rate(tallies[axis][i][1], tallies[axis][i][0]), tallies[axis][i][0])
            for axis in ['surface', 'gap', 'placement', 'scale', 'order'] for i, value in enumerate(data['values'][axis])])
        comp = data['compare']
        if comp and pipe in comp['then']:
            then = comp['then'][pipe]
            builds = comp['builds'].get(pipe, {})
            st = data['progress'][pipe]
            fixed = st['fixed']
            fallback['before-stress-test-vs-now'] += heading + '<p>%d items re-run. %d failing items now pass. %d passing items now fail.</p>' % (st['rerun'], fixed, st['reg'])
            fallback['before-stress-test-vs-now'] += '<h4>' + e(comp['label']) + '</h4>' + grid(then) + '<h4>Now</h4>' + grid(results)
            fallback['before-stress-test-vs-now'] += table(['Cause', 'Failing then', 'Now passing', 'Fixed by build'], [
                (cause(g), g['then'], g['now'], e(', '.join(g['builds']))) for g in comp['causes'] if g['pipeline'] == pipe])
    fallback['issues-from-the-corpus'] = '<p>Issues and linked fix pull requests. Checked ' + e(data['issues']['updated']) + '.</p>' + table(
        ['Issue', 'Title', 'Items', 'Fix pull requests', 'State'], [
            ('<a href="' + e(i['url']) + '">' + e(i['repo']) + ' #' + str(i['number']) + '</a>', e(i['title']), len(i['items']),
             ', '.join('<a href="' + e(pr['url']) + '">#' + str(pr['number']) + '</a> ' + e(pr['state']) for pr in i['prs']) or 'none', e(i['state']))
            for i in sorted(data['issues']['issues'], key=lambda i: (-len(i['items']), i['number']))])
    content.update({key: '<noscript>' + value + '</noscript>' for key, value in fallback.items()})
    return content


def main():
    data = build()
    out = os.path.join(ROOT, "site")
    os.makedirs(out, exist_ok=True)
    blob = json.dumps(data, ensure_ascii=False, separators=(",", ":"))
    with open(os.path.join(out, "data.json"), "w", encoding="utf-8") as f:
        f.write(blob)
    safe = blob.replace("</", "<\\/").replace("\u2028", "\\u2028").replace("\u2029", "\\u2029")
    page = PAGE.replace("/*DATA*/null", safe).replace("@@UPDATED@@", data["updated"]).replace("@@REPO@@", REPO)
    content = static_content(data)
    page = page.replace("@@STATS@@", content.pop("stats")).replace("@@REGRESSIONS@@", content.pop("regressions"))
    page = page.replace("@@TREND@@", content.pop("trend")).replace("@@TIMES@@", content.pop("times"))
    page = re.sub(r"@@SOLIDWORKS:([\w-]+)@@", lambda m: content.pop("solidworks-" + m[1], ""), page)
    page = re.sub(r"@@FALLBACK:([\w-]+)@@", lambda m: content.get(m[1], ""), page)
    with open(os.path.join(out, "index.html"), "w", encoding="utf-8") as f:
        f.write(page)
    items = read_items()
    lines = solidcraft_lines({it["id"] for it in items})
    tables = csv_tables(items, lines) + (solidworks_table(items, lines),)
    for name, table in zip(("releases.csv", "results-by-release.csv", "solidworks.csv"), tables):
        with open(os.path.join(out, name), "w", encoding="utf-8", newline="") as f:
            csv.writer(f, lineterminator="\n").writerows(table)
    done = sum(1 for p in data["results"].values() for v in p.values() if v[0] not in (6, 7))
    print(f"wrote site/index.html ({len(page)} bytes), {done} results with an outcome")
    return 0


PAGE = r"""<!doctype html>
<html lang="en">
<head>
<noscript><style>#cmp,#sankey,#swipe,#gridwrap,#detail,#pipes,#tip,.card:has(>table:empty),.card:has(>#sankey),.card:has(>#gridwrap){display:none}</style></noscript>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Stress corpus results</title>
<meta name="description" content="Pass and fail results for the 10,000 modelling tasks in the stress corpus.">
<style>
:root{--bg:#fafafa;--fg:#1d1f23;--mut:#5d6470;--card:#fff;--line:#d9dce1;--pass:#2e9e5b;--fail:#d6453d;--hang:#e5a50a;--none:#c9cdd3;--source:#9474b5;--skip:#8a919c}
@media (prefers-color-scheme:dark){:root:not([data-theme=light]){--bg:#14161a;--fg:#e6e8ec;--mut:#9aa2ae;--card:#1c1f25;--line:#363b45;--pass:#3cb878;--fail:#ef5f56;--hang:#f0b429;--none:#3a3f49;--source:#b293d2;--skip:#7d8591}}
:root[data-theme=dark]{--bg:#14161a;--fg:#e6e8ec;--mut:#9aa2ae;--card:#1c1f25;--line:#363b45;--pass:#3cb878;--fail:#ef5f56;--hang:#f0b429;--none:#3a3f49;--source:#b293d2;--skip:#7d8591}
*{box-sizing:border-box}
body{margin:0;background:var(--bg);color:var(--fg);font:16px/1.5 system-ui,-apple-system,Segoe UI,Roboto,sans-serif}
main{max-width:980px;margin:0 auto;padding:16px}
h1{font-size:1.6rem;margin:.4em 0 .2em}h2{font-size:1.2rem;margin:1.6em 0 .4em}
p{margin:.4em 0}.mut{color:var(--mut)}a{color:inherit}
.card{background:var(--card);border:1px solid var(--line);border-radius:8px;padding:12px}
.bar{display:flex;flex-wrap:wrap;gap:8px 16px;align-items:center;margin:8px 0}
.seg{display:inline-flex;border:1px solid var(--line);border-radius:6px;overflow:hidden}
.seg button{background:var(--card);color:var(--fg);border:0;padding:6px 12px;font:inherit;cursor:pointer}
.seg button[aria-pressed=true]{background:var(--fg);color:var(--bg)}
.legend span{display:inline-flex;align-items:center;gap:6px;margin-right:12px;font-size:.9rem;white-space:nowrap}
.sw{width:12px;height:12px;border-radius:2px;display:inline-block}
.sw.skip{border:2px solid var(--skip);background:transparent}
.tot{display:grid;grid-template-columns:repeat(auto-fit,minmax(140px,1fr));gap:8px}
.tot div{border:1px solid var(--line);border-radius:6px;padding:8px;background:var(--card)}
.tot b{display:block;font-size:1.4rem}
#gridwrap{position:relative;width:100%}
canvas{display:block;width:100%;touch-action:manipulation}
#tip{position:fixed;z-index:5;pointer-events:none;max-width:320px;background:var(--fg);color:var(--bg);padding:8px 10px;border-radius:6px;font-size:.85rem;display:none}
#detail{min-height:4.5em;margin-top:8px;font-size:.92rem}
.scroll{overflow-x:auto}
#sankey .sl{font-size:12px;fill:var(--fg);paint-order:stroke;stroke:var(--card);stroke-width:3px}
#sankey .sn{fill:var(--mut);font-weight:600}
#sankey .sh{font-size:11px;fill:var(--mut);text-transform:uppercase;letter-spacing:.04em}
#sankey .sd{font-size:12px;fill:var(--mut)}
table{border-collapse:collapse;font-size:.8rem}
th,td{border:1px solid var(--line);padding:3px 5px;text-align:center;white-space:nowrap}
th{font-weight:600;background:var(--card)}th.l{text-align:left}
td.e{color:var(--mut)}
.hb{display:grid;grid-template-columns:minmax(110px,170px) 1fr auto;gap:4px 8px;align-items:center;font-size:.85rem}
.hb .t{background:var(--none);height:14px;border-radius:3px;overflow:hidden}.hb .t i{display:block;height:100%;background:var(--fail)}
.cols{display:grid;grid-template-columns:repeat(auto-fit,minmax(300px,1fr));gap:12px}
.cmpcols{display:grid;grid-template-columns:1fr 1fr;gap:12px}
@media (max-width:700px){.cmpcols{grid-template-columns:1fr}}
.cmpcols h3{font-size:1rem;margin:0 0 6px}
.cmpcols canvas{cursor:default}
.regression-banner,#regban{border-radius:8px;padding:12px 14px;font-weight:600;font-size:1.05rem;margin:8px 0;border:2px solid var(--pass);background:var(--card)}
.regression-banner.bad,#regban.bad{border-color:var(--fail);background:var(--fail);color:#fff}
#regban small{display:block;font-weight:400;font-size:.9rem}
.ol{display:inline-block;width:12px;height:12px;border:2px solid var(--fg);vertical-align:-2px;margin-right:4px}
.ol.r{border-color:var(--fail)}

.route-table{width:100%;table-layout:fixed;font-size:.95rem}
.route-table th,.route-table td{white-space:normal;padding:10px 12px;vertical-align:middle}
.route-table th:first-child{width:48%;text-align:left}
.route-table thead th{font-size:1.05rem}
.route-table tbody td{font-weight:650;font-variant-numeric:tabular-nums}
.route-table small{display:block;color:var(--mut);font-size:.8rem;font-weight:400;margin-top:2px}
.route-table .built td{font-size:1.25rem}
.route-table caption{text-align:left;color:var(--mut);caption-side:bottom;padding-top:10px;font-size:.85rem}
@media(max-width:480px){.route-table th,.route-table td{padding:8px 5px}.route-table thead th{font-size:.9rem}.route-table{font-size:.85rem}.route-table .built td{font-size:1.1rem}}

.take ol,.take ul{margin:.4em 0 .8em 1.2em;padding:0}
#solidworks h3{font-size:1rem;margin:1.4em 0 .4em}#solidworks .card{margin:8px 0}#solidworks td{font-variant-numeric:tabular-nums;overflow-wrap:normal}#solidworks .item-list summary{white-space:normal;margin:6px 0}
.take li{margin:.25em 0}
footer{margin:2em 0 1em;color:var(--mut);font-size:.9rem}
svg text{fill:var(--mut);font-size:10px}

/* Navigation is an ordinary set of anchors until enhanced by JavaScript. */
:root{--accent:#176b57;--tint:#eaf3ef}
@media(prefers-color-scheme:dark){:root:not([data-theme=light]){--accent:#7bd6b5;--tint:#20382f}}
:root[data-theme=dark]{--accent:#7bd6b5;--tint:#20382f}
main{max-width:1320px;padding:0 40px;margin:auto}
.masthead{display:flex;justify-content:space-between;align-items:center;gap:24px;padding:36px 0 26px}
.eyebrow{font-size:.7rem;font-weight:750;letter-spacing:.14em;color:var(--accent);margin:0 0 10px}
h1{font-size:clamp(1.8rem,4vw,2.7rem);line-height:1.15;letter-spacing:-.04em;margin:0 0 10px}
.updated{font-size:.75rem;color:var(--mut);margin-top:10px;font-variant-numeric:tabular-nums}
.button,.table-toggle{display:inline-block;border:1px solid var(--line);border-radius:7px;padding:9px 14px;background:var(--card);color:var(--fg);font:inherit;cursor:pointer;text-decoration:none}
.primary{background:var(--accent);color:var(--card);border-color:var(--accent);font-weight:650;white-space:nowrap}
.tabbar{position:sticky;top:0;z-index:4;display:flex;gap:5px;overflow-x:auto;background:var(--bg);border-bottom:1px solid var(--line);padding:10px 0;scrollbar-width:thin}
.tabbar a{flex:none;padding:9px 18px;border-radius:6px;text-decoration:none;color:var(--mut);font-size:.9rem;font-weight:650}
.regression-badge{display:inline-flex;align-items:center;justify-content:center;min-width:1.25em;padding:0 5px;margin-left:4px;border-radius:99px;background:var(--fail);color:#fff;font-size:.7rem;line-height:1.6}.regression-badge[hidden]{display:none}
.tabbar a:hover{background:var(--tint);color:var(--accent)}
.tabbar [aria-selected=true]{background:var(--fg);color:var(--bg)}
:focus-visible{outline:3px solid var(--accent);outline-offset:4px}
.route-context{font-size:.8rem;margin:14px 0 0}.workspace{display:grid;grid-template-columns:minmax(0,1fr);gap:40px;align-items:start}
.panels,.panel,.card,.cols>*{min-width:0}
.panel{padding:8px 0 32px;scroll-margin-top:82px}
.panel[hidden]{display:none}
.subsection{scroll-margin-top:90px;margin:24px 0 36px}
h2{font-size:1.25rem;letter-spacing:-.02em;margin:0 0 12px}
h2 a{text-decoration:none}h2 a:hover{text-decoration:underline}
.card{border-radius:10px;padding:16px}
.stats{display:grid;grid-template-columns:repeat(3,minmax(0,1fr));gap:12px;margin-top:18px}
.stat{padding:18px;border:1px solid var(--line);border-radius:10px;background:var(--card)}
.stat b{display:block;font-size:2.2rem;line-height:1.25;letter-spacing:-.04em;font-variant-numeric:tabular-nums}
.stat span{display:block;font-size:.8rem;color:var(--mut);margin-top:6px}
.stat small{display:block;font-size:.7rem;color:var(--mut)}
.stat:first-child{background:var(--tint);border-color:var(--accent)}
.tot{grid-template-columns:repeat(auto-fit,minmax(135px,1fr))}
.tot b{font-size:1.15rem}.tot span{font-size:.8rem}
#outline{display:none}
@media(min-width:1100px){.enhanced .workspace{grid-template-columns:minmax(0,1fr) 180px}.enhanced #outline{display:block;position:sticky;top:96px;padding-left:18px;border-left:1px solid var(--line);margin-top:32px;font-size:.8rem}#outline p{font-size:.65rem;letter-spacing:.12em;font-weight:750;color:var(--mut);text-transform:uppercase;margin:0 0 12px}#outline a{display:block;text-decoration:none;color:var(--mut);padding:7px 0}#outline a:hover,#outline a[aria-current]{color:var(--accent)}}
.item-list summary{cursor:pointer;color:var(--accent);white-space:nowrap}.item-list p{max-width:28em;font-size:.75rem;line-height:1.7}
.table-toggle{font-size:.8rem;margin-top:12px}
tr[hidden]{display:none}
.scroll{max-width:100%;overscroll-behavior-x:contain}
table{width:100%}
p,li,td{overflow-wrap:anywhere}
#tip{max-width:min(320px,calc(100vw - 16px))}
.fallback-grid{width:100%;height:auto;display:block}
.trend-chart{display:block;width:100%;min-width:520px;height:auto}
.trend-chart text{font-size:11px}.trend-chart .trend-value{fill:var(--fg);font-size:12px;font-weight:650}
.trend-legend{margin:10px 0 6px}.sw.dashed{width:18px;height:0;border-top:2px dashed var(--mut);border-radius:0;background:none}
#failure-rate-by-release .card,#run-time-by-release .card{margin:8px 0}
#failure-rate-by-release td,#run-time-by-release td{font-variant-numeric:tabular-nums}
@media(max-width:600px){main{padding:0 16px}.masthead{align-items:flex-start;gap:12px;padding:24px 0 20px}.masthead .primary{padding:7px 10px;font-size:.8rem}.masthead .mut{font-size:.85rem}.eyebrow{font-size:.6rem}.tabbar{margin:0 -16px;padding:8px 16px;gap:2px}.tabbar a{padding:9px 13px}.workspace{gap:0}.stats{grid-template-columns:repeat(2,minmax(0,1fr));gap:8px}.stat{padding:14px}.stat b{font-size:1.8rem}.card{padding:12px}.cols{grid-template-columns:minmax(0,1fr)}.hb{grid-template-columns:minmax(85px,110px) minmax(20px,1fr) auto;font-size:.75rem;gap:4px}.subsection{margin-top:20px}}
</style>
</head>
<body>
<main>
<header class="masthead">
<div><p class="eyebrow">STRESS CORPUS</p>
<h1>Stress corpus results</h1>
<p class="mut">10,000 modelling tasks testing SolidCraft, one result at a time.</p>
<p class="updated">Last updated <time>@@UPDATED@@</time></p></div>
<a class="button primary" href="#take-part">Take part <span aria-hidden="true">↗</span></a>
</header>
<nav class="tabbar" aria-label="Results sections">
<a id="tab-overview" href="#overview">Overview</a>
<a id="tab-grid" href="#grid">Grid</a>
<a id="tab-progress" href="#progress">Progress @@REGRESSIONS@@</a>
<a id="tab-failures" href="#failures">Failures</a>
<a id="tab-issues" href="#issues">Issues</a>
<a id="tab-solidworks" href="#solidworks">vs SolidWorks</a>
<a id="tab-take-part" href="#take-part">Take part</a>
</nav>
<p class="mut route-context" id="route-context"></p>
<div class="workspace"><div class="panels">
<article id="overview" class="panel" aria-labelledby="tab-overview" data-label="Overview">
<section id="headline-totals" class="subsection">
<span id="outcome-totals"></span><span id="totals"></span>
<h2>At a glance</h2><p class="mut" id="headline-route">SolidCraft · latest committed results</p><div class="stats" id="headline-stats">@@STATS@@</div>
<p class="mut" id="totnote">Skipped tasks are left out of every failure rate.</p>
</section>
<section id="failure-rate-by-release" class="subsection">
<h2>Failure rate by release</h2>
@@TREND@@
</section>
<section id="run-time-by-release" class="subsection">
<h2>Run time by release</h2>
@@TIMES@@
</section>
</article>
<article id="grid" class="panel" aria-labelledby="tab-grid" data-label="Grid">
<section id="the-grid" class="subsection">
<h2>The grid</h2>
<p class="mut">One cell per task, in ID order. Each row is one batch of 100. Red is a bug found; grey is not tried yet.</p>
<div class="bar"><span class="seg" id="pipes" role="group" aria-label="Grid route"></span></div>
<p class="mut" id="gridroute" aria-live="polite"></p>
<div class="bar"><span class="legend" id="legend"></span></div>
<div class="card"><div id="gridwrap"><canvas id="result-grid" aria-label="Grid of all 10,000 tasks"></canvas></div>
<div id="detail" class="mut">Hover or tap a cell for details.</div></div>
<div id="tip"></div>

@@FALLBACK:the-grid@@
</section>
<section id="where-the-fails-are" class="subsection">
<h2>Where the fails are</h2>
<p class="mut">Fail rate by operation and topology: fails out of done. A dash means nothing has been run there yet. Only tasks with a result count.</p>
<div class="card scroll"><table id="heat"></table></div>

@@FALLBACK:where-the-fails-are@@
</section>
</article>
<article id="progress" class="panel" aria-labelledby="tab-progress" data-label="Progress">
<section id="before-stress-test-vs-now" class="subsection">
<div id="progress-banner">@@FALLBACK:progress-banner@@</div>
<h2>Before stress test vs now</h2>
<div id="cmp"><p class="mut">No before-stress-test results to compare with.</p></div>

@@FALLBACK:before-stress-test-vs-now@@
</section>
</article>
<article id="failures" class="panel" aria-labelledby="tab-failures" data-label="Failures">
<section id="current-failures-by-cause" class="subsection">
<h2>Current failures by cause</h2>
<div class="card scroll"><table id="causes"></table></div>

@@FALLBACK:current-failures-by-cause@@
</section>
<section id="one-axis-at-a-time" class="subsection">
<h2>One axis at a time</h2>
<div class="cols" id="axes"></div>

@@FALLBACK:one-axis-at-a-time@@
</section>
<section id="fixed-since" class="subsection">
<h2>Fixed since</h2>
<p class="mut" id="fxnote"></p>
<div class="card scroll"><table id="fixed"></table></div>

@@FALLBACK:fixed-since@@
</section>
</article>
<article id="issues" class="panel" aria-labelledby="tab-issues" data-label="Issues">
<section id="issues-from-the-corpus" class="subsection">
<h2>Issues from the corpus</h2>
<p class="mut" id="isnote"></p>
<div class="card scroll"><svg id="sankey" viewBox="0 0 760 330" style="min-width:680px;width:100%;display:block" role="img" aria-label="Items run, their outcomes, failed items covered by issues, issues with a fix pull request, and the state of those pull requests"></svg></div>
<p class="mut" id="swipe" style="font-size:13px;margin:4px 0 0">Swipe sideways on a narrow screen.</p>
<div class="card scroll" style="margin-top:8px"><table id="istable"></table></div>

@@FALLBACK:issues-from-the-corpus@@
</section>
</article>
<article id="solidworks" class="panel" aria-labelledby="tab-solidworks" data-label="vs SolidWorks">
<section id="solidworks-vs-solidcraft" class="subsection">
<h2>SolidWorks vs SolidCraft</h2>
@@SOLIDWORKS:summary@@
</section>
<section id="solidworks-by-axis" class="subsection">
<h2>Failure rate along each axis</h2>
@@SOLIDWORKS:axes@@
</section>
<section id="solidworks-run-time" class="subsection">
<h2>Run time</h2>
@@SOLIDWORKS:times@@
</section>
<section id="how-solidworks-was-run" class="subsection">
<h2>How SolidWorks was run</h2>
<div class="card take"><ul>
<li>SOLIDWORKS 2027 (35.0.0) on a Windows workstation, driven through its COM API from Python: a hidden window, one item at a time. It was run once, on 4 and 5 December 2026.</li>
<li>Each item is built from the same script <code>scripts.py</code> writes for SolidCraft (the same steps and the same numbers), each step as the SolidWorks feature that does it: extrude, revolve, sweep, loft, fillet, chamfer, shell, draft, Move Face for an offset face, split, mirror, and linear and circular patterns; Combine for join, cut and intersect; the Thread feature with its Metric Die profile for a modelled thread; Base Flange, Edge Flange and Sketched Bend for sheet metal. An edge or face pick is the one nearest the script's point.</li>
<li>Where SolidWorks has no feature for a step as it stands: a pattern along a path is a circular pattern about the path arc's centre (the same holes in the same places; the curve-driven pattern returned no feature through the API), and a variable fillet's radii go on vertices that split lines put at the script's start point and halfway round the loop.</li>
<li>The result is judged as SolidCraft's is, by the expectations the corpus has now: the body count and volume where the item gives them, and whether a refusal is acceptable. A refusal is a feature call that returns no feature; SolidWorks gives no message through the API, so the error names the feature.</li>
<li>Directions SolidWorks picks for itself (chamfer distances, pattern direction, the side a flange, bend or thread goes) are checked against the geometry afterwards and redone the other way if wrong.</li>
<li>Five items made SolidWorks throw an exception (a shell after a modelled thread). Each counts as a refusal, and SolidWorks was restarted before the next item.</li>
<li>One difference is by design: SolidWorks refuses a cut that removes nothing (holes patterned into the cavity of an open shell), where SolidCraft leaves the body as it is.</li>
<li>Every item's result, with each step's time, is in <a href="@@REPO@@/blob/main/comparisons/solidworks.jsonl">comparisons/solidworks.jsonl</a>.</li>
</ul></div>
</section>
</article>
<article id="take-part" class="panel" aria-labelledby="tab-take-part" data-label="Take part">
<section id="how-to-take-part" class="subsection">
<h2>Take part</h2>
<div class="card take">
<p>Anyone can help, with or without an AI assistant, and no repo access is needed. Each batch is 100 small modelling tasks; build them, record what happened, and every failure becomes a bug report with the exact recipe attached.</p>
<ol>
<li><a href="@@REPO@@/issues?q=is%3Aissue+is%3Aopen+label%3Abatch+no%3Aassignee">Pick an open batch</a> and comment <code>/claim</code> on it. A bot assigns you at once.</li>
<li>Build the items in SolidCraft, by hand or with the generated scripts (<a href="@@REPO@@#two-ways-to-build-an-item">two ways to build an item</a>).</li>
<li>Open a results PR. When its checks pass it merges by itself, and this page updates within the hour.</li>
</ol>
<p><a href="@@REPO@@">Repository</a> &middot; <a href="@@REPO@@#take-part">How to take part</a> &middot; <a href="@@REPO@@#record-results">Recording results</a></p>
<p class="mut">Questions? <a href="@@REPO@@/issues/new">Open an issue</a>, or talk to the people working on it: <a href="https://discord.gg/yTcseBEdeu">join the Discord</a> and type <code>/stress-test</code>, which lets you into the #stress-corpus channel.</p>
</div>

@@FALLBACK:how-to-take-part@@
</section>
</article>
</div><aside id="outline" aria-label="On this tab"></aside></div>
<footer><p><a href="@@REPO@@">Repository</a> &middot; <a href="@@REPO@@#readme">README</a> &middot; Last updated @@UPDATED@@</p></footer>
</main>
<script>
"use strict";
var D=/*DATA*/null;
var OUT=D.outcomes, B=D.batch, N=D.items.length, AX=D.axes;
var FAILS={2:1,3:1,4:1,5:1}; // wrong-result, wrong-refusal, hang, crash
var PASS={0:1,1:1};
var HANG={4:1,5:1};
var NAMES=["Correct","Correct refusal","Wrong result","Wrong refusal","Hang","Crash","Skipped","Source failed"];
var pipes=Object.keys(D.results); if(!pipes.length)pipes=["solidcraft"];
pipes.sort(function(a,b){return a==="solidcraft"?-1:b==="solidcraft"?1:a<b?-1:1});
var cur=pipes.indexOf("solidcraft")>=0?"solidcraft":pipes[0];
var $=function(id){return document.getElementById(id)};
function css(n){return getComputedStyle(document.documentElement).getPropertyValue(n).trim()}
function pct(a,b){return b?(100*a/b).toFixed(1)+"%":"-"}
function esc(s){return String(s).replace(/[&<>"]/g,function(c){return{"&":"&amp;","<":"&lt;",">":"&gt;",'"':"&quot;"}[c]})}
function res(n){return (D.results[cur]||{})[n]}
function isDone(r){return r&&r[0]!==6&&r[0]!==7}

function label(p){return p==="solidcraft"?"SolidCraft":p}
function buildPipes(){
  var el=$("pipes"); el.innerHTML="";
  if(pipes.length<2){el.style.display="none";return}
  pipes.forEach(function(p){var b=document.createElement("button");b.textContent=label(p);
    b.setAttribute("aria-pressed",p===cur);b.onclick=function(){cur=p;$("detail").textContent="Hover or tap a cell for details.";$("tip").style.display="none";buildPipes();all()};el.appendChild(b)});
}
function legend(){
  $("legend").innerHTML=[["pass","Pass"],["fail","Fail"],["hang","Hang or crash"],["skip","Skipped"],["none","Not started"]].map(function(x){
    return '<span><i class="sw '+x[0]+'" style="'+(x[0]==="skip"?"":"background:var(--"+x[0]+")")+'"></i>'+x[1]+"</span>"}).join("");
}
function colour(r){
  if(!r)return["fill","none"];
  var o=r[0]; if(o===6)return["skip","skip"]; if(o===7)return["fill","source"];
  if(PASS[o])return["fill","pass"]; if(HANG[o])return["fill","hang"]; return["fill","fail"];
}
var geo={};
function drawGrid(){
  var cv=$("result-grid");if(!cv.closest(".panel").hidden){drawVisibleGrid()}
}
function drawVisibleGrid(){
  var cv=$("result-grid"),W=$("gridwrap").clientWidth,lab=W<500?22:30,cw=(W-lab)/B,ch=Math.max(cw,3),H=Math.ceil(ch*B);
  var dpr=window.devicePixelRatio||1;
  cv.width=Math.round(W*dpr);cv.height=Math.round(H*dpr);cv.style.height=H+"px";
  var g=cv.getContext("2d");g.setTransform(dpr,0,0,dpr,0,0);g.clearRect(0,0,W,H);
  var col={pass:css("--pass"),fail:css("--fail"),hang:css("--hang"),none:css("--none"),skip:css("--skip"),source:css("--source"),mut:css("--mut")};
  geo={lab:lab,cw:cw,ch:ch};
  var gap=cw>=5?1:0;
  for(var n=0;n<N;n++){
    var x=lab+(n%B)*cw,y=Math.floor(n/B)*ch,c=colour(res(n));
    if(c[1]==="skip"){g.strokeStyle=col.skip;g.lineWidth=cw>=5?1:0.6;g.strokeRect(x+gap/2+.5,y+gap/2+.5,Math.max(cw-gap-1,1),Math.max(ch-gap-1,1))}
    else{g.fillStyle=col[c[1]];g.fillRect(x,y,cw-gap,ch-gap)}
  }
  g.fillStyle=col.mut;g.font="10px system-ui,sans-serif";g.textBaseline="middle";g.textAlign="right";
  var every=ch>=9?1:ch>=5?5:10, rows=Math.ceil(N/B);
  for(var r=0;r<rows;r+=every){var t=r+1;g.fillText(t<10?"0"+t:""+t,lab-4,r*ch+ch/2)}
}
function cellAt(ev){
  var cv=$("result-grid"),rc=cv.getBoundingClientRect(),x=ev.clientX-rc.left-geo.lab,y=ev.clientY-rc.top;
  if(x<0)return -1;
  var c=Math.floor(x/geo.cw),r=Math.floor(y/geo.ch);
  if(c<0||c>=B||r<0)return -1;var n=r*B+c;return n<N?n:-1;
}
function describe(n){
  var it=D.items[n],r=res(n),o=r?NAMES[r[0]]:"Not started";
  var s=it[0]+" \u00b7 batch "+(Math.floor(n/B)+1)+" \u00b7 "+o;
  var h='<b>'+esc(s)+'</b><br>'+esc(it[8]);
  if(r&&r[1])h+='<br><span class="mut">Signature:</span> '+esc(r[1]);
  return{h:h,link:r&&r[2]};
}
function wire(){
  var cv=$("result-grid"),tip=$("tip");
  cv.addEventListener("mousemove",function(e){var n=cellAt(e);if(n<0){tip.style.display="none";return}
    tip.innerHTML=describe(n).h;tip.style.display="block";
    var x=e.clientX+14,y=e.clientY+14;if(x+330>innerWidth)x=Math.max(4,e.clientX-334);if(y+120>innerHeight)y=e.clientY-110;
    tip.style.left=x+"px";tip.style.top=y+"px"});
  cv.addEventListener("mouseleave",function(){tip.style.display="none"});
  cv.addEventListener("click",function(e){var n=cellAt(e);if(n<0)return;var d=describe(n);
    $("detail").innerHTML=d.h+(d.link?'<br><a href="'+esc(d.link)+'">Issue</a>':"")});
}
function counts(pipe){
  var c=OUT.map(function(){return 0}),R=D.results[pipe||cur]||{};
  for(var k in R)c[R[k][0]]++;
  return c;
}
function headline(){
  var c=counts(),st=D.progress[cur]||{fixed:0,reg:0};
  var values=[N,c[0]+c[1],c[2]+c[3],c[4],D.issues.issues.length,st.fixed];
  document.querySelectorAll('#headline-stats .stat b').forEach(function(el,i){el.textContent=values[i].toLocaleString()});
  $('headline-route').textContent=label(cur)+' · latest committed results';
}
function pipelineIssues(){
  var urls={};
  (D.causes||[]).forEach(function(g){if(g.pipeline===cur&&g.issue)urls[g.issue]=1});
  (D.fixed.groups||[]).forEach(function(g){if(g.pipeline===cur&&g.issue)urls[g.issue]=1});
  if(D.compare)(D.compare.causes||[]).forEach(function(g){if(g.pipeline===cur&&g.issue)urls[g.issue]=1});
  return ((D.issues&&D.issues.issues)||[]).filter(function(i){return urls[i.url]});
}
function flows(){
  var L=pipelineIssues(),R=D.results[cur]||{},f={run:0,pass:0,fail:0,skip:0,cov:0,unf:0,ni:0,pr:0,nopr:0,merged:0,open:0,closed:0};
  var by={},hit={};
  L.forEach(function(i){
    var st="";
    if(i.prs.length){var m=i.prs.some(function(p){return p.state==="merged"}),o=i.prs.some(function(p){return p.state==="open"});st=m?"merged":o?"open":"closed"}
    i.prstate=st;
    (i.items||[]).forEach(function(id){(by[id]=by[id]||[]).push(i)});
  });
  for(var k in R){var r=R[k][0],id=D.items[+k][0];f.run++;
    if(r===6||r===7)f.skip++;else if(PASS[r])f.pass++;
    else{f.fail++;if(by[id]){f.cov++;by[id].forEach(function(i){hit[i.url]=i})}else f.unf++}}
  Object.keys(hit).forEach(function(u){var i=hit[u];f.ni++;if(i.prstate){f.pr++;f[i.prstate]++}else f.nopr++});
  return f;
}
function sankey(){
  var f=flows(),svg=$("sankey");
  if(!f.run){svg.innerHTML="";return}
  var W=760,H=330,nw=14,top=26,bot=8,lab=150,pad=10;
  var cx=[0,0,0,0,0,0].map(function(_,i){return i*((W-nw-lab)/5)});
  var avail=H-top-bot, ink=css("--fg"), out=[], pos={};
  // items scale: tallest item column is stage 1 (everything); leave room for gaps and thin bands
  var s1=(avail-pad*2-6)/f.run;
  function band(k,x,y,v,s,name,col,txt){var h=Math.max(v*s,v?3:0);pos[k]={x:x,y:y,h:h,out:0,inn:0};
    out.push('<rect x="'+x+'" y="'+y+'" width="'+nw+'" height="'+h+'" fill="'+col+'"><title>'+esc(name+": "+txt)+"</title></rect>");
    out.push('<text x="'+(x+nw+6)+'" y="'+(y+Math.min(h,30)/2+4)+'" class="sl">'+esc(name)+' <tspan class="sn">'+esc(txt)+"</tspan></text>");return h}
  function link(a,b,v,col,s,name){if(!v)return;var A=pos[a],B=pos[b],h=Math.max(v*s,1);
    var y0=A.y+A.out,y1=B.y+B.inn;A.out+=h;B.inn+=h;var x0=A.x+nw,x1=B.x,mx=(x0+x1)/2;
    out.push('<path d="M'+x0+" "+y0+"C"+mx+" "+y0+" "+mx+" "+y1+" "+x1+" "+y1+"L"+x1+" "+(y1+h)+"C"+mx+" "+(y1+h)+" "+mx+" "+(y0+h)+" "+x0+" "+(y0+h)+'Z" fill="'+col+'" fill-opacity=".3"><title>'+esc(name+": "+v)+"</title></path>")}
  var n=function(v){return v.toLocaleString()};
  var heads=["Items run","Outcome","Failed items","Issues","Fix PR?","PR state"];
  heads.forEach(function(t,i){out.push('<text x="'+cx[i]+'" y="12" class="sh">'+t+"</text>")});
  // stage 1
  band("run",cx[0],top,f.run,s1,"Items run",ink,n(f.run));
  // stage 2: pass, fail, skip (in this order, top to bottom)
  var y=top;
  y+=band("pass",cx[1],y,f.pass,s1,"Passed",css("--pass"),n(f.pass))+pad;
  var yf=y;y+=band("fail",cx[1],y,f.fail,s1,"Failed",css("--fail"),n(f.fail))+pad;
  band("skip",cx[1],y,f.skip,s1,"Skipped",css("--skip"),n(f.skip));
  link("run","pass",f.pass,css("--pass"),s1,"Run to passed");link("run","fail",f.fail,css("--fail"),s1,"Run to failed");link("run","skip",f.skip,css("--skip"),s1,"Run to skipped");
  // stage 3: covered / not yet filed, aligned with the failed band
  y=yf;
  y+=band("cov",cx[2],y,f.cov,s1,"Covered by an issue",css("--hang"),n(f.cov))+pad/2;
  band("unf",cx[2],y,f.unf,s1,"Not yet filed",css("--none"),n(f.unf));
  link("fail","cov",f.cov,css("--hang"),s1,"Failed to covered");link("fail","unf",f.unf,css("--none"),s1,"Failed to not yet filed");
  // stage 4: the covered items land in issues; label is the issue count
  y=pos.cov.y;
  var h4=band("iss",cx[3],y,f.cov,s1,f.ni+(f.ni===1?" issue":" issues"),css("--hang"),n(f.cov)+" items");
  link("cov","iss",f.cov,css("--hang"),s1,"Covered items to issues");
  // unit change divider
  var dx=cx[3]+nw+ (cx[4]-cx[3]-nw)/2;
  out.push('<line x1="'+dx+'" x2="'+dx+'" y1="'+(top-4)+'" y2="'+H+'" stroke="'+css("--mut")+'" stroke-dasharray="4 4"/>');
  out.push('<text x="'+dx+'" y="'+(H-12)+'" text-anchor="middle" class="sd">items → issues</text>');
  // stages 5 and 6 count issues, own scale: the whole column is the issue count
  var s2=Math.max(0.1,(avail-pad*3-40)/Math.max(f.ni,1));
  var i0=top;
  i0+=band("pr",cx[4],i0,f.pr,s2,"Has a fix PR",css("--pass"),n(f.pr)+" issues")+pad;
  band("nopr",cx[4],i0,f.nopr,s2,"No PR yet",css("--none"),n(f.nopr)+" issues");
  y=top;
  y+=band("merged",cx[5],y,f.merged,s2,"Merged",css("--pass"),n(f.merged)+" issues")+pad;
  y+=band("open",cx[5],y,f.open,s2,"Open",css("--hang"),n(f.open)+" issues")+pad;
  band("closed",cx[5],y,f.closed,s2,"Closed unmerged",css("--fail"),n(f.closed)+" issues");
  link("pr","merged",f.merged,css("--pass"),s2,"To merged");link("pr","open",f.open,css("--hang"),s2,"To open");link("pr","closed",f.closed,css("--fail"),s2,"To closed unmerged");
  svg.setAttribute("viewBox","0 0 "+W+" "+H);
  svg.innerHTML=out.join("");
  $("isnote").textContent=n(f.run)+" items run: "+n(f.pass)+" passed, "+n(f.fail)+" failed, "+n(f.skip)+" skipped. "+n(f.cov)+" of the failed items are covered by "+f.ni+" issues and "+n(f.unf)+" are not yet filed. Left of the dashed line the bands count items; right of it they count issues. "+f.pr+" issues have a fix pull request: "+f.merged+" merged, "+f.open+" open, "+f.closed+" closed without merging. A fix pull request is one that says it fixes the issue or is cross-referenced from it. "+(D.issues.updated?"Checked "+D.issues.updated+".":"");
}
function issueTable(){
  // Biggest first: issues covering the most items at the top (contributor's ask, 2026-11-17).
  var L=pipelineIssues().slice().sort(function(a,b){return b.items.length-a.items.length||a.number-b.number});
  if(!L.length){$("istable").innerHTML="<tr><td>No issues yet.</td></tr>";return}
  var h='<tr><th class="l">Issue</th><th class="l">Title</th><th>Items</th><th class="l">PR</th><th>State</th></tr>';
  L.forEach(function(i){
    var prs=i.prs.length?i.prs.map(function(p){return'<a href="'+esc(p.url)+'">#'+p.number+"</a> "+p.state}).join(", "):"none";
    h+='<tr><td class="l" style="text-align:left"><a href="'+esc(i.url)+'">'+esc(i.repo.split("/")[1])+" #"+i.number+'</a></td><td style="text-align:left;white-space:normal;min-width:220px">'+esc(i.title)+"</td><td>"+i.items.length+'</td><td style="text-align:left">'+prs+"</td><td>"+esc(i.state)+"</td></tr>"});
  $("istable").innerHTML=h;
}
function fixedSince(){
  var base=D.fixed||{checked:0,groups:[]};
  var F={checked:(base.per_pipeline||{})[cur]||0,groups:base.groups.filter(function(g){return g.pipeline===cur})};
  if(!F.checked){$("fxnote").textContent="No re-runs yet. When a failed item is checked again on a newer build and passes, it shows up here, grouped by cause.";$("fixed").innerHTML="";return}
  var n=0;F.groups.forEach(function(g){n+=g.items.length});
  $("fxnote").textContent=n+" of "+F.checked+" re-checked items that failed before now pass.";
  var h='<tr><th class="l">Cause</th><th>Before</th><th>Now</th><th>Fixed</th><th class="l">Items</th></tr>';
  F.groups.forEach(function(g){
    var c=g.issue?'<a href="'+esc(g.issue)+'">'+esc(g.cause)+"</a>":esc(g.cause);
    h+='<tr><td style="text-align:left;white-space:normal;min-width:220px">'+c+"</td><td>"+esc(g.from)+"</td><td>"+esc(g.to)+"</td><td>"+g.items.length+'</td><td style="text-align:left;white-space:normal">'+itemList(g.items)+"</td></tr>"});
  $("fixed").innerHTML=h;
}
function shade(rate){var a=Math.min(1,.12+rate*.88);return"color-mix(in srgb, "+css("--fail")+" "+Math.round(a*100)+"%, transparent)"}
function tally(){
  var T={};AX.forEach(function(a,i){T[a]=D.values[a].map(function(){return[0,0]})});
  var heat={};
  for(var k in (D.results[cur]||{})){var r=D.results[cur][k];if(!isDone(r))continue;var it=D.items[+k];
    var f=FAILS[r[0]]?1:0;
    AX.forEach(function(a,i){var c=T[a][it[i+1]];c[0]++;c[1]+=f});
    var key=it[1]+"|"+it[3],h=heat[key]||(heat[key]=[0,0]);h[0]++;h[1]+=f}
  return{T:T,heat:heat};
}
function tables(){
  var y=tally(),ops=D.values.operation,tops=D.values.topology;
  var h='<tr><th class="l">operation</th>'+tops.map(function(t){return"<th>"+esc(t)+"</th>"}).join("")+"</tr>";
  ops.forEach(function(o,i){h+='<tr><th class="l">'+esc(o)+"</th>"+tops.map(function(t,j){
    var c=y.heat[i+"|"+j];if(!c)return'<td class="e">\u2013</td>';
    var rate=c[1]/c[0];return'<td style="background:'+shade(rate)+'" title="'+c[1]+' of '+c[0]+' failed ('+pct(c[1],c[0])+')">'+c[1]+"/"+c[0]+"</td>"}).join("")+"</tr>"});
  $("heat").innerHTML=h;
  var out="";
  ["surface","gap","placement","scale","order"].forEach(function(a){
    var ai=AX.indexOf(a);out+='<div class="card"><b>'+a+'</b><div class="hb">';
    D.values[a].forEach(function(v,i){var c=y.T[a][i];
      out+="<span>"+esc(v)+'</span><span class="t"><i style="width:'+(c[0]?100*c[1]/c[0]:0)+'%"></i></span><span>'+(c[0]?pct(c[1],c[0])+" (n="+c[0]+")":"n=0")+"</span>"});
    out+="</div></div>"});
  $("axes").innerHTML=out;
}
var CMP={};
function cmpDraw(cv,wrap,get,mark){
  var W=wrap.clientWidth,lab=W<300?18:24,cw=(W-lab)/B,ch=Math.max(cw,2),H=Math.ceil(ch*B),dpr=window.devicePixelRatio||1;
  cv.width=Math.round(W*dpr);cv.height=Math.round(H*dpr);cv.style.height=H+"px";
  var g=cv.getContext("2d");g.setTransform(dpr,0,0,dpr,0,0);g.clearRect(0,0,W,H);
  var col={pass:css("--pass"),fail:css("--fail"),hang:css("--hang"),none:css("--none"),skip:css("--skip"),source:css("--source"),mut:css("--mut"),fg:css("--fg"),card:css("--card")};
  var gap=cw>=5?1:0,g2={lab:lab,cw:cw,ch:ch};
  for(var n=0;n<N;n++){
    var x=lab+(n%B)*cw,y=Math.floor(n/B)*ch,c=colour(get(n));
    if(c[1]==="skip"){g.strokeStyle=col.skip;g.lineWidth=.6;g.strokeRect(x+.5,y+.5,Math.max(cw-gap-1,1),Math.max(ch-gap-1,1))}
    else{g.fillStyle=col[c[1]];g.fillRect(x,y,cw-gap,ch-gap)}
  }
  if(mark){for(var n=0;n<N;n++){var m=mark(n);if(!m)continue;
    var x=lab+(n%B)*cw,y=Math.floor(n/B)*ch,w=cw-gap,h=ch-gap;
    if(m==="reg"){g.fillStyle=col.card;g.fillRect(x-1,y-1,w+2,h+2);g.strokeStyle=col.fail;g.lineWidth=2;g.strokeRect(x-.5,y-.5,w+1,h+1);
      g.fillStyle=col.fail;g.fillRect(x+1.5,y+1.5,Math.max(w-3,1),Math.max(h-3,1))}
}}
  g.fillStyle=col.mut;g.font="9px system-ui,sans-serif";g.textBaseline="middle";g.textAlign="right";
  for(var r=0;r<B;r+=(ch>=9?1:ch>=5?5:10)){var t=r+1;g.fillText(t<10?"0"+t:""+t,lab-3,r*ch+ch/2)}
  return g2;
}
function cmpCell(cv,geo,ev){var rc=cv.getBoundingClientRect(),x=ev.clientX-rc.left-geo.lab,y=ev.clientY-rc.top;
  if(x<0)return -1;var c=Math.floor(x/geo.cw),r=Math.floor(y/geo.ch);if(c<0||c>=B||r<0)return -1;var n=r*B+c;return n<N?n:-1}
function compare(){
  if($("progress").hidden)return;
  var C=D.compare,box=$("cmp");
  $("progress-banner").innerHTML="";
  if(!C){box.innerHTML='<p class="mut">No before-stress-test results to compare with.</p>';return}
  if(!C.then||!C.then[cur]){box.innerHTML='<p class="mut">No before-stress-test results for this pipeline.</p>';return}
  var T=(C.then&&C.then[cur])||{},R=D.results[cur]||{},BL=(C.builds&&C.builds[cur])||{};
  var st=D.progress[cur],chg=st.changes;
  var newest=C.newest||"",any=st.rerun>0;
  var h="";
  h+=any?'<p class="mut">'+st.rerun+' items have been re-run on a newer build'+(newest?", the newest being "+esc(newest):"")+'. Items that were not re-run keep their before-stress-test result on the right.</p>'
    :'<p><b>Nothing has been re-run yet, so the two grids are identical.</b> When failed items are re-run on a newer build, the right grid updates.</p>';
  h+='<div class="cmpcols"><div class="card"><h3>'+esc(C.label)+'</h3><div id="cw1"><canvas id="c1" aria-label="Grid before the stress test"></canvas></div></div>'
    +'<div class="card"><h3>Now'+(newest?" ("+esc(newest)+")":"")+'</h3><div id="cw2"><canvas id="c2" aria-label="Grid now"></canvas></div></div></div>';
  h+='<div class="tot" style="margin-top:12px">'+[["Failing, now passing",st.fixed],["Passing, now failing",st.reg],["Still failing",st.still],["Failed items re-run",st.thenFail-st.notyet+" of "+st.thenFail],["Failed items not yet re-run",st.notyet]].map(function(x){return"<div><span class=mut>"+x[0]+"</span><b>"+x[1]+"</b></div>"}).join("")+"</div>";
  h+='<div id="reglist"></div>';
  var cs=(C.causes||[]).filter(function(c){return c.pipeline===cur});
  if(cs.length){h+='<h3 style="margin:1em 0 .3em;font-size:1rem">By cause</h3><div class="card scroll"><table><tr><th class="l">Issue or cause</th><th>Failing then</th><th>Now passing</th><th>Fixed by build</th></tr>';
    cs.forEach(function(c){var t=c.issue?'<a href="'+esc(c.issue)+'">'+esc(c.cause)+"</a>":esc(c.cause);
      h+='<tr><td style="text-align:left;white-space:normal;min-width:220px">'+t+"</td><td>"+c.then+"</td><td>"+c.now+"</td><td>"+(c.builds.length?esc(c.builds.join(", ")):"–")+"</td></tr>"});
    h+="</table></div>"}
  box.innerHTML=h;
  var rl="";
  $("reglist").innerHTML=rl;
  var c1=$("c1"),c2=$("c2"),tip=$("tip");
  var g1=cmpDraw(c1,$("cw1"),function(n){return T[n]},null);
  var g2=cmpDraw(c2,$("cw2"),function(n){return R[n]},null);
  [[c1,g1],[c2,g2]].forEach(function(p){
    p[0].addEventListener("mousemove",function(e){var n=cmpCell(p[0],p[1],e);if(n<0){tip.style.display="none";return}
      var a=T[n],b=R[n];tip.innerHTML="<b>"+esc(D.items[n][0])+"</b><br>Then: "+esc(a?NAMES[a[0]]:"Not started")+"<br>Now: "+esc(b?NAMES[b[0]]:"Not started")+(BL[n]?" ("+esc(BL[n])+")":"");
      tip.style.display="block";var x=e.clientX+14,y=e.clientY+14;if(x+330>innerWidth)x=Math.max(4,e.clientX-334);if(y+100>innerHeight)y=e.clientY-90;tip.style.left=x+"px";tip.style.top=y+"px"});
    p[0].addEventListener("mouseleave",function(){tip.style.display="none"})});
}
function itemList(items){
  return '<details class="item-list"><summary>'+items.length+' item IDs</summary><p>'+esc(items.join(' '))+'</p></details>';
}
function causeTable(){
  var groups=(D.causes||[]).filter(function(g){return g.pipeline===cur});
  var h='<tr><th class="l">Cause</th><th>Failed items</th><th class="l">Items</th></tr>';
  groups.forEach(function(g){var c=g.issue?'<a href="'+esc(g.issue)+'">'+esc(g.cause)+'</a>':esc(g.cause);
    h+='<tr><td style="text-align:left;white-space:normal;min-width:220px">'+c+'</td><td>'+g.items.length+'</td><td style="text-align:left;white-space:normal">'+itemList(g.items)+'</td></tr>'});
  $("causes").innerHTML=groups.length?h:'<tr><td>No current failures for this pipeline.</td></tr>';
}

function collapseTables(){
  document.querySelectorAll('.panel table').forEach(function(table){
    var rows=Array.from(table.rows).filter(function(row){return row.querySelector('td')});
    var host=table.closest('.scroll')||table.parentElement;
    var button=host.nextElementSibling;
    if(button&&button.classList.contains('table-toggle'))button.remove();
    if(rows.length<=10)return;
    var expanded=table.dataset.expanded==='true';
    rows.forEach(function(row,i){row.hidden=i>=10&&!expanded});
    button=document.createElement('button');button.className='table-toggle';
    if(!table.id)table.id='table-'+Array.from(document.querySelectorAll('table')).indexOf(table);
    button.setAttribute('aria-controls',table.id);
    function update(){button.setAttribute('aria-expanded',String(expanded));button.textContent=expanded?'Show top 10':'Show all '+rows.length+' rows'}
    update();button.onclick=function(){expanded=!expanded;table.dataset.expanded=String(expanded);rows.forEach(function(row,i){row.hidden=i>=10&&!expanded});update()};
    host.after(button);
  });
}
function setupTabs(){
  var tabs=Array.from(document.querySelectorAll('.tabbar a'));
  var panels=Array.from(document.querySelectorAll('.panel'));
  document.documentElement.classList.add('enhanced');
  document.querySelector('.tabbar').setAttribute('role','tablist');
  document.querySelector('.tabbar').setAttribute('aria-label','Results sections');
  tabs.forEach(function(tab,i){
    tab.setAttribute('role','tab');tab.setAttribute('aria-controls',panels[i].id);
    panels[i].setAttribute('role','tabpanel');
    tab.addEventListener('keydown',function(e){
      var next=e.key==='ArrowRight'?(i+1)%tabs.length:e.key==='ArrowLeft'?(i+tabs.length-1)%tabs.length:e.key==='Home'?0:e.key==='End'?tabs.length-1:-1;
      if(next<0)return;e.preventDefault();tabs[next].focus();
      if(location.hash===tabs[next].hash)activate(true);else location.hash=tabs[next].hash;
    });
    tab.addEventListener('click',function(){if(location.hash===tab.hash)activate(true)});
  });
  function activate(scroll){
    var id;try{id=decodeURIComponent(location.hash.slice(1))}catch(e){id='overview'}
    var target=$(id||'overview'),panel=target&&(target.classList.contains('panel')?target:target.closest('.panel'));
    if(!panel)panel=$('overview');
    panels.forEach(function(p,i){var active=p===panel;p.hidden=!active;tabs[i].setAttribute('aria-selected',String(active));tabs[i].tabIndex=active?0:-1});
    var selected=tabs[panels.indexOf(panel)];
    // Keep the selected tab visible without moving the page vertically.
    var bar=selected.parentElement;bar.scrollLeft=Math.max(0,selected.offsetLeft-bar.offsetLeft-(bar.clientWidth-selected.offsetWidth)/2);
    var links=Array.from(panel.querySelectorAll('.subsection'));
    $('outline').innerHTML='<p>On this tab</p>'+links.map(function(s){return '<a href="#'+s.id+'"'+(target===s?' aria-current="location"':'')+'>'+esc(s.querySelector('h2').textContent)+'</a>'}).join('');
    drawGrid();compare();collapseTables();
    target=$(id||panel.id);
    if(scroll&&target)target.scrollIntoView({block:'start'});
  }
  addEventListener('hashchange',function(){activate(true)});
  activate(!!location.hash);
}

function all(){$("route-context").hidden=pipes.length<2;$("route-context").innerHTML='Viewing '+esc(label(cur))+' results · <a href="#grid">Change route</a>';$("gridroute").textContent=pipes.length<2?"":label(cur)+" · the grid and breakdowns show this route.";$("result-grid").setAttribute("aria-label",label(cur)+": grid of all "+N.toLocaleString()+" tasks");causeTable();drawGrid();headline();tables();sankey();issueTable();compare();fixedSince();collapseTables()}
legend();buildPipes();wire();all();setupTabs();
var rt;addEventListener("resize",function(){clearTimeout(rt);rt=setTimeout(function(){drawGrid();compare();collapseTables()},100)});
if(matchMedia)matchMedia("(prefers-color-scheme:dark)").addEventListener("change",all);
</script>
</body>
</html>
"""

if __name__ == "__main__":
    sys.exit(main())
