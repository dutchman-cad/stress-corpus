#!/usr/bin/env python3
"""Run only the FreeCAD stage of the FreeCAD column and classify each item.

Outcomes: skipped (generator has no mapping), source-failed (macro error, invalid shape, or the
measured volume/body count differs from `expected`), built (matches `expected`).

  python3 tools/fc_stage.py --freecad CMD [--ids S0002,S0003 | --all] [--jobs 8] [--out FILE] [--timeout 300]
"""
import argparse
import json
import os
import sys
import tempfile
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import freecad  # noqa: E402
import scripts  # noqa: E402


def stage(item, cmd, timeout, root):
    rec = freecad.record(item)
    out = dict(id=item["id"])
    if not rec["macro"]:
        return dict(out, outcome="skipped", signature=rec["unsupported"])
    out["history"] = rec.get("history", "full")
    with tempfile.TemporaryDirectory(prefix=item["id"] + "-", dir=root) as d:
        m = Path(d) / (item["id"] + ".py")
        m.write_text(rec["macro"], encoding="utf-8")
        try:
            code, so, se = freecad.process(cmd.split() + [str(m)], d, timeout)
        except Exception as e:  # timeout
            return dict(out, outcome="source-failed", signature="timeout %s" % e)
        built, err = Path(d) / (item["id"] + ".built.json"), Path(d) / (item["id"] + ".error.txt")
        if err.exists():
            return dict(out, outcome="source-failed", signature=err.read_text())
        if code or not built.exists():
            return dict(out, outcome="source-failed", signature=scripts.first_error(se + so) or "exit %s" % code)
        src = json.loads(built.read_text())
        if not freecad.compare(rec["expected"], src):
            return dict(out, outcome="source-failed", measured=src, expected=rec["expected"],
                        signature="source measured %s; expected %s" % (src, rec["expected"]))
        return dict(out, outcome="built", measured=src)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--freecad", required=True)
    ap.add_argument("--ids")
    ap.add_argument("--all", action="store_true")
    ap.add_argument("--jobs", type=int, default=8)
    ap.add_argument("--timeout", type=float, default=300)
    ap.add_argument("--out", default="fc-stage.jsonl")
    ap.add_argument("--work", default=os.path.expanduser("~/xpswork/fc-gen-work"))
    a = ap.parse_args()
    ids = set(a.ids.split(",")) if a.ids else None
    chosen = [it for it in scripts.items() if a.all or (ids and it["id"] in ids)]
    Path(a.work).mkdir(parents=True, exist_ok=True)
    with ThreadPoolExecutor(a.jobs) as pool, open(a.out, "w") as f:
        for r in pool.map(lambda it: stage(it, a.freecad, a.timeout, a.work), chosen):
            f.write(json.dumps(r) + "\n"); f.flush()
    counts = {}
    for l in open(a.out):
        o = json.loads(l)["outcome"]; counts[o] = counts.get(o, 0) + 1
    print(counts)


if __name__ == "__main__":
    main()
