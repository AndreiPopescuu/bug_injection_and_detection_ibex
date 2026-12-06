"""Sanity checks for the cascade-oracle results (ISA_MODE harness).

1. trivial programs (empty, all-NOP): a bug "detected" here is detected by the
   harness itself (prologue/trap handler/epilogue CSR reads), not by the generator.
2. HANG nature: re-run random stimulus #1 with a 10x larger cycle cap; a bug that
   still does not finish (and makes no progress) is a real hang, one that finishes
   late is only slow.

  python3 sanity_trivial.py [--bugs 39,293] [--jobs 8] [--steps 4096]
"""
from __future__ import annotations

import argparse
import concurrent.futures as cf
import time
from pathlib import Path

import codec_enc2 as C
from budget_campaign import RandomGen, classify_cascade, variants, vtop_of
from env_enc2 import Runner

HERE = Path(__file__).resolve().parent


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--bugs", default="")
    ap.add_argument("--jobs", type=int, default=8)
    ap.add_argument("--steps", type=int, default=4096)
    ap.add_argument("--out", type=Path, default=HERE / "results_budget" / "_sanity")
    a = ap.parse_args()
    bugs = [v[0] for v in variants() if v[0] != "golden" and vtop_of(v[0]).exists()]
    if a.bugs:
        keep = {f"driver_{x.strip()}" for x in a.bugs.split(",")}
        bugs = [b for b in bugs if b in keep]
    progs = {
        "empty": [],
        "nops": [(int(C.Op.ADDI), 0, 0, 0, 0)] * 1024,
        "random1": RandomGen(a.steps)(0),
    }
    env = {"ISA_MODE": "1"}
    for name, acts in progs.items():
        wd = a.out / name
        g = Runner(vtop_of("golden"), wd / "golden")
        t0 = time.time()
        st, gt, _ = g.run_trace(acts, 900, env)
        g_time = time.time() - t0
        if st != "ok":
            print(f"[{name}] golden failed: {st}")
            continue
        gs = {k: gt.get(k) for k in ("cycles", "end_reached", "progress_pct")}
        print(f"\n=== program '{name}' ({len(acts)} actions)  golden: {gs}")
        big = dict(env)
        if name == "random1":   # 10x the default cycle cap: separates 'slow' from 'stuck'
            # default cap is 60 * image_words + 3000; an action is at most 3 words
            big["MAX_CYCLES"] = str(10 * (60 * 3 * len(acts) + 3000))
        tmo = max(300.0, 60 * g_time)

        def run(b):
            r = Runner(vtop_of(b), wd / b)
            t = time.time()
            return b, r.run_trace(acts, tmo, big), time.time() - t

        with cf.ThreadPoolExecutor(a.jobs) as ex:
            for b, (bst, bt, _), dt in sorted(ex.map(run, bugs), key=lambda x: int(x[0].split("_")[1])):
                v = classify_cascade(gt, bst, bt)
                info = (f"status={bst}" if bst != "ok" else
                        f"end={bt.get('end_reached')} cycles={bt.get('cycles')} prog={bt.get('progress_pct')}%")
                print(f"  {b:<12} {v:<8} {info}  ({dt:.0f}s)", flush=True)


if __name__ == "__main__":
    main()
