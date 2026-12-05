"""Line / toggle / branch coverage from a Verilator coverage.dat.

Independent of the `verilator_coverage` version (5.028 only prints a total,
5.05x prints per-type). Each `C '<meta>' <count>` record is one point.

Usage: python3 cov_summary.py coverage.dat [more.dat ...]   (merged = union)
"""
from __future__ import annotations

import re
import sys
from collections import defaultdict

_PAGE = re.compile(r"\x01page\x02v_([a-z]+)")


def points(path):
    out = {}
    with open(path, errors="replace") as f:
        for ln in f:
            if not ln.startswith("C '"):
                continue
            q = ln.rindex("'")
            meta, cnt = ln[3:q], int(ln[q + 1:])
            m = _PAGE.search(meta)
            if not m:
                continue
            out[meta] = max(out.get(meta, 0), cnt)
    return out


def summarize(pts):
    hit, tot = defaultdict(int), defaultdict(int)
    for meta, c in pts.items():
        k = _PAGE.search(meta).group(1)
        tot[k] += 1
        hit[k] += c > 0
    return {k: {"pct": round(100.0 * hit[k] / tot[k], 2), "hit": hit[k], "total": tot[k]} for k in tot}


def summary_of(*paths):
    merged = {}
    for p in paths:
        for k, v in points(p).items():
            merged[k] = max(merged.get(k, 0), v)
    return summarize(merged)


if __name__ == "__main__":
    s = summary_of(*sys.argv[1:])
    for k in sorted(s):
        print(f"{k:<7} {s[k]['pct']:6.2f}%  ({s[k]['hit']}/{s[k]['total']})")
