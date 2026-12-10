"""Hang vs slow: rerun HANG-verdict bugs with a cycle cap (20x golden) instead of a wall-clock
timeout; report cycles, termination, signature vs Spike and where the PC is stuck.
run from cpu/encarsia:  python3 hang_check.py --bugs 39,293 --k 0 [--source policy --policy x.zip]"""
import argparse, collections, concurrent.futures as cf, sys
from pathlib import Path
sys.path.insert(0, str(Path.cwd()))
import spike_check as S
from budget_campaign import vtop_of
from env_enc2 import Runner

ap = argparse.ArgumentParser()
ap.add_argument("--bugs", required=True); ap.add_argument("--k", default="0")
ap.add_argument("--source", default="random"); ap.add_argument("--policy", type=Path)
ap.add_argument("--steps", type=int, default=4096); ap.add_argument("--jobs", type=int, default=5)
ap.add_argument("--mult", type=int, default=20)
ap.add_argument("--out", type=Path, default=Path("results_budget/_hangcheck"))
a = ap.parse_args(); a.out = a.out.resolve()
gen = S.gen_from(a)
for k in [int(x) for x in a.k.split(",")]:
    acts = gen(k)
    sst, ssig = S.run_spike(acts, a.out / f"k{k}" / "spike")
    st, gt, _ = Runner(vtop_of("golden"), a.out / f"k{k}" / "golden").run_trace(acts, 1800, S.SPIKE_ENV)
    gsig = S.rtl_sig(gt) if st == "ok" else None
    print(f"\n=== k={k} spike={sst} golden: cycles={gt['cycles']} end={gt['end_reached']} golden==spike={gsig == ssig}", flush=True)
    cap = a.mult * gt["cycles"] + 2000

    def run(b):
        return b, Runner(vtop_of(b), a.out / f"k{k}" / b).run_trace(acts, 7200, dict(S.SPIKE_ENV, MAX_CYCLES=str(cap)))

    with cf.ThreadPoolExecutor(a.jobs) as ex:
        for b, (bst, bt, _) in ex.map(run, [f"driver_{x.strip()}" for x in a.bugs.split(",")]):
            if bst != "ok" or bt is None:
                print(f"  {b:<12} sim status={bst}", flush=True); continue
            end = bt["end_reached"]; cyc = bt["cycles"]
            pcs = [e[1] for e in bt.get("instr_trace", [])[-400:]]
            top = collections.Counter(pcs).most_common(3)
            loop = ", ".join(f"{p:#x}x{n}" for p, n in top)
            if end:
                same = S.rtl_sig(bt) == ssig
                v = "SLOW but same result as Spike -> NOT a detection" if same else "terminates, registers differ -> KILLED"
            else:
                v = f"no end within {a.mult}x golden cycles -> real HANG"
            print(f"  {b:<12} cycles={cyc:>7} ({cyc / gt['cycles']:.1f}x) end={end} progress={bt.get('progress_pct')}%  {v}  | last PCs: {loop}", flush=True)
