"""Test-budget campaign: N stimuli from one generator (random or a PPO policy),
each run on golden + every still-alive bug variant, differential bus-trace oracle.

Gives the "bugs detected vs. #tests" curve (comparable to fuzzers, which are
judged on a test budget, not on a single program). Encarsia bugs are only the
evaluation set here: nothing is tuned on them.

A bug is retired at its first kill (the union curve is unchanged by this, and
later stimuli run faster). Resumable: re-running with the same --out continues.

  python3 budget_campaign.py --source random --n 200 --out results_budget/random
  python3 budget_campaign.py --source policy --policy ppo_enc2.zip --n 200 --out results_budget/ppo
  options: --steps 1024 (actions/program)  --jobs 4  --no-jitter  --build-jobs 2

Verdicts per (stimulus, bug): KILLED (address/data/order of bus traffic differs),
HANG (golden finished, bug timed out or produced no trace), TIMING (only cycle
stamps differ: reported, NOT counted as detection, to stay comparable with
ISA-level fuzzer oracles), SURVIVE.
"""
from __future__ import annotations

import argparse
import collections
import concurrent.futures as cf
import json
import random
import shutil
import subprocess
import time
from pathlib import Path

import codec_enc2 as C
import cov_summary
from env_enc2 import Runner

HERE = Path(__file__).resolve().parent
WORK = HERE / "work_v2"
HARNESS_FILES = ("Makefile", "encarsia_tb.sv", "harness_v2.py", "codec_enc2.py",
                 "test_encarsia_v2.py", "test_encarsia.py")
TR = ("instr_trace", "data_trace")


# ---------------------------------------------------------------- variants / builds
def variants():
    out = [("golden", HERE / "converted/reference_driver.v", "ibex_golden_driver")]
    for f in sorted((HERE / "converted").glob("driver_*.v"), key=lambda p: int(p.stem.split("_")[1])):
        out.append((f.stem, f, f"ibex_bug_{f.stem}"))
    return out


def vtop_of(vid):
    return WORK / vid / f"sim_build_{vid}" / "Vtop"


def build(v):
    vid, verilog, module = v
    wd = WORK / vid
    wd.mkdir(parents=True, exist_ok=True)
    for f in HARNESS_FILES:
        src, dst = HERE / f, wd / f
        if not dst.exists() or src.read_bytes() != dst.read_bytes():
            shutil.copy(src, dst)
    if vtop_of(vid).exists():
        return vid, True, 0.0
    t = time.time()
    print(f"  [{vid}] building (~10-20 min)...", flush=True)
    r = subprocess.run(["make", "MODULE=test_encarsia_v2", f"DUT_MODULE={module}", f"DUT_VERILOG={verilog}",
                        f"BUILD={vid}", f"sim_build_{vid}/Vtop"], cwd=wd,
                       stdout=open(wd / "build.log", "w"), stderr=subprocess.STDOUT)
    ok = r.returncode == 0 and vtop_of(vid).exists()
    print(f"  [{vid}] {'built' if ok else 'BUILD FAIL (see build.log)'} in {time.time() - t:.0f}s", flush=True)
    return vid, ok, time.time() - t


# ---------------------------------------------------------------- generators
class RandomGen:
    def __init__(self, steps):
        self.steps = steps

    def __call__(self, k):
        rng = random.Random(1_000_003 * k + 17)
        return [[rng.randrange(C.N_OPS), rng.randrange(32), rng.randrange(32), rng.randrange(32),
                 rng.randrange(C.IMM_BUCKETS)] for _ in range(self.steps)]


class PolicyGen:
    """Stochastic rollouts of a trained enc2 PPO policy (same obs as rollout_enc2.py)."""

    def __init__(self, policy, steps):
        import numpy as np
        from stable_baselines3 import PPO
        import env_enc2
        self.np, self.E, self.steps = np, env_enc2, steps
        self.model = PPO.load(str(policy), device="cpu")
        ctx = Path(str(policy) + ".obsctx.json")
        self.ctx = np.array(json.loads(ctx.read_text()), dtype=np.float32) if ctx.exists() \
            else np.zeros(env_enc2.N_OBS, dtype=np.float32)

    def __call__(self, k):
        E, np = self.E, self.np
        self.model.set_random_seed(k)
        hist = collections.deque([0] * E.HIST, maxlen=E.HIST)
        acts = []
        for i in range(self.steps):
            obs = self.ctx.copy()
            obs[0] = i / self.steps
            obs[3 + E.N_MOD:3 + E.N_MOD + E.HIST] = [h / C.N_OPS for h in hist]
            a, _ = self.model.predict(obs, deterministic=False)
            a = [int(x) for x in a]
            acts.append(a)
            hist.append(a[0])
        return acts


# ---------------------------------------------------------------- main loop
def tail(path, n=40):
    try:
        lines = Path(path).read_text(errors="replace").splitlines()
    except OSError:
        return "(no sim.log)"
    i = next((j for j, ln in enumerate(lines) if "Traceback" in ln), max(0, len(lines) - n))
    return "\n".join(lines[i:i + n])


def same(a, b):
    return all(a[k] == b[k] for k in TR)


def same_arch(a, b):
    """Ignore cycle stamps (entry[0]): only the address/data/order of bus traffic."""
    return all([e[1:] for e in a[k]] == [e[1:] for e in b[k]] for k in TR)


def classify(gt, bst, bt):
    if bst != "ok":
        return "HANG"
    if same(gt, bt):
        return "SURVIVE"
    return "TIMING" if same_arch(gt, bt) else "KILLED"


def classify_isa(gt, bst, bt):
    """ISA-level oracle: only the architectural data stream (address/we/be/wdata of
    every load/store, incl. the final register+CSR dump) is compared, no cycles, no
    instruction fetches. If golden did not finish, only the common prefix counts."""
    g_end = bool(gt.get("end_reached"))
    if bst != "ok":
        return "HANG" if g_end else "SURVIVE"
    gd = [e[1:] for e in gt["data_trace"]]
    bd = [e[1:] for e in bt["data_trace"]]
    n = min(len(gd), len(bd))
    if gd[:n] != bd[:n]:
        return "KILLED"
    if not g_end:
        return "SURVIVE"                 # inconclusive past the common prefix
    if not bt.get("end_reached"):
        return "HANG"
    return "SURVIVE" if len(gd) == len(bd) else "KILLED"


def cascade_sig_len():
    """#stores in the ISA-mode epilogue: x1..x31 + the non-timing CSRs."""
    import harness_v2 as H
    return 31 + sum(1 for c in H.EPILOGUE_CSRS if c not in C.TIMING_CSRS)


def classify_cascade(gt, bst, bt, m=None):
    """Encarsia/Cascade oracle (USENIX Sec'25, Sec. 7.2): a bug is detected iff the
    program does not terminate, or its final architectural register signature differs
    from the reference. Inputs on which the reference itself does not terminate are
    discarded (their false-positive filter) -> verdict SKIP. Golden RTL stands in for
    Spike: after that filter both give the same reference on every kept input
    (checked directly with spike_check.py). With FLAT_MEM the signature is x1..x31 (m=31)."""
    if not gt.get("end_reached"):
        return "SKIP"
    if bst != "ok" or not bt.get("end_reached"):
        return "HANG"
    m = m or cascade_sig_len()
    gd = [e[1:] for e in gt["data_trace"][-m:]]
    bd = [e[1:] for e in bt["data_trace"][-m:]]
    return "SURVIVE" if gd == bd else "KILLED"


def classify_flat(gt, bst, bt):
    """Cascade oracle on the FLAT_MEM (Spike-reproducible) harness: termination +
    x1..x31 signature, extracted by address (harness_v2.flat_signature)."""
    import harness_v2 as H
    if not gt.get("end_reached"):
        return "SKIP"
    if bst != "ok" or not bt.get("end_reached"):
        return "HANG"
    return "SURVIVE" if H.flat_signature(gt) == H.flat_signature(bt) else "KILLED"


DETECT = ("KILLED", "HANG")


def timed(runner, *args):
    t0 = time.time()
    r = runner.run_trace(*args)
    return r, time.time() - t0


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--source", choices=["random", "policy"], required=True)
    ap.add_argument("--policy", type=Path)
    ap.add_argument("--n", type=int, default=200, help="number of stimuli (test budget)")
    ap.add_argument("--steps", type=int, default=1024, help="actions per program")
    ap.add_argument("--out", type=Path, required=True)
    ap.add_argument("--jobs", type=int, default=4, help="parallel bug simulations")
    ap.add_argument("--build-jobs", type=int, default=2)
    ap.add_argument("--no-jitter", action="store_true", help="disable per-stimulus bus timing jitter")
    ap.add_argument("--isa", action="store_true",
                    help="ISA-level oracle (ISS-comparable): ISA_MODE=1 harness, data stream only")
    ap.add_argument("--oracle", choices=["full", "isa", "cascade"], default=None,
                    help="full: golden-RTL bus traces; isa: data stream; cascade: Encarsia paper "
                         "(termination + final register signature, ISA_MODE harness). --isa == --oracle isa")
    ap.add_argument("--core-h-per-bug", type=float, default=24.0,
                    help="per-bug budget in core-hours (paper: 24 h on 1 core); bug retired as survivor beyond it")
    ap.add_argument("--spike", action="store_true",
                    help="with --oracle cascade: run every input on Spike too and discard those where "
                         "golden != Spike (paper's reference + false-positive filter); needs spike_check.py setup")
    ap.add_argument("--control", action="store_true", help="also run a golden copy as a pseudo-bug (must SURVIVE)")
    ap.add_argument("--bugs", default="", help="comma list of bug ids to restrict to (e.g. 254,293)")
    a = ap.parse_args()
    if a.source == "policy" and not a.policy:
        ap.error("--policy required with --source policy")
    if a.spike and a.oracle != "cascade":
        ap.error("--spike requires --oracle cascade")

    vs = variants()
    if a.bugs:
        keep = {f"driver_{x.strip()}" for x in a.bugs.split(",")}
        vs = [v for v in vs if v[0] == "golden" or v[0] in keep]
    missing = [v for v in vs if not vtop_of(v[0]).exists()]
    if missing:
        print(f"building {len(missing)} missing variants with {a.build_jobs} jobs: {[v[0] for v in missing]}")
    with cf.ThreadPoolExecutor(a.build_jobs) as ex:
        built = {vid: ok for vid, ok, _ in ex.map(build, vs)}
    if not built.get("golden"):
        raise SystemExit("golden build failed")
    bugs = [v[0] for v in vs if v[0] != "golden" and built.get(v[0])]
    a.oracle = a.oracle or ("isa" if a.isa else "full")
    a.isa = a.oracle in ("isa", "cascade")
    if a.isa:
        a.no_jitter = True
    base_env = {"ISA_MODE": "1"} if a.isa else {}
    if a.oracle == "cascade":
        # Spike-reproducible memory map; signature = x1..x31 (Cascade's register dump)
        base_env["FLAT_MEM"] = "1"
    judge = {"full": classify, "isa": classify_isa,
             "cascade": classify_flat}[a.oracle]
    core_s = collections.Counter()          # per-bug cost: reference run + bug run (core-seconds)

    a.out.mkdir(parents=True, exist_ok=True)
    log_path, sum_path = a.out / "log.jsonl", a.out / "summary.json"
    first_kill, timing_only, done, cum_pts, curve = {}, {}, set(), {}, []
    if log_path.exists():                                   # resume
        for ln in log_path.read_text().splitlines():
            r = json.loads(ln)
            done.add(r["k"])
            for b, s in r.get("core_s", {}).items():
                core_s[b] += s
            for b, verdict in r["verdicts"].items():
                if verdict in DETECT:
                    first_kill.setdefault(b, {"k": r["k"], "verdict": verdict})
                elif verdict == "TIMING":
                    timing_only.setdefault(b, r["k"])
        print(f"resuming: {len(done)} stimuli done, killed so far {sorted(first_kill)}")

    gen = RandomGen(a.steps) if a.source == "random" else PolicyGen(a.policy, a.steps)
    golden = Runner(vtop_of("golden"), a.out / "wd" / "golden")
    pool = {b: Runner(vtop_of(b), a.out / "wd" / b) for b in bugs}
    if a.control:
        pool["golden_copy"] = Runner(vtop_of("golden"), a.out / "wd" / "golden_copy")
        bugs = bugs + ["golden_copy"]
    print(f"=== budget campaign: source={a.source} n={a.n} steps={a.steps} bugs={len(bugs)} "
          f"jitter={not a.no_jitter} oracle={a.oracle} jobs={a.jobs}", flush=True)
    g_end = 0
    n_disc = 0
    t_start = time.time()
    fails = 0
    with cf.ThreadPoolExecutor(a.jobs) as ex:
        for k in range(a.n):
            if k in done:
                continue
            t0 = time.time()
            acts = gen(k)
            env = dict(base_env) if a.no_jitter else {**base_env, "BUS_SEED": str(k + 1)}
            st, gt, pts = golden.run_trace(acts, timeout=900, extra_env=env, coverage=True)
            if st != "ok" and env:
                # golden failed with bus jitter: show why, retry without; keep it off if that works
                print(f"  golden failed with jitter ({st}); sim.log tail:\n{tail(golden.wd / 'sim.log')}", flush=True)
                env = dict(base_env)
                st, gt, pts = golden.run_trace(acts, timeout=900, extra_env=env, coverage=True)
                if st == "ok":
                    a.no_jitter = True
                    print("  -> works without jitter: bus jitter DISABLED for the rest of the campaign", flush=True)
            fails = 0 if st == "ok" else fails + 1
            if fails >= 3:
                raise SystemExit(f"golden failed {fails}x in a row ({st}); sim.log tail:\n{tail(golden.wd / 'sim.log')}")
            rec = {"k": k, "golden": st, "verdicts": {}, "core_s": {}}
            if st == "ok":
                for p, c in (pts or {}).items():
                    cum_pts[p] = max(cum_pts.get(p, 0), c)
                g_time = time.time() - t0
                tmo = max(120.0, 30 * g_time) if a.isa else max(60.0, 10 * g_time)
                g_end += bool(gt.get("end_reached"))
                alive = [b for b in bugs if b not in first_kill and core_s[b] < a.core_h_per_bug * 3600]
                if a.oracle == "cascade" and not gt.get("end_reached"):
                    alive = []                       # reference did not terminate: input discarded
                    rec["discarded"] = True
                elif a.spike:
                    # the paper's reference: Spike. Inputs where the non-injected design
                    # disagrees with Spike are discarded (their false-positive filter);
                    # on kept inputs golden's signature == Spike's, so bugs are judged vs Spike
                    import harness_v2 as H
                    import spike_check
                    t_s = time.time()
                    sst, ssig = spike_check.run_spike(acts, a.out / "wd" / "spike", timeout=max(60.0, 10 * g_time))
                    rec["spike"] = sst
                    s_time = time.time() - t_s
                    if ssig is None or ssig != H.flat_signature(gt):
                        alive = []
                        rec["discarded"] = True
                    g_time += s_time                 # reference cost is charged to every bug
                n_disc += bool(rec.get("discarded"))
                futs = {ex.submit(timed, pool[b], acts, tmo, env): b for b in alive}
                for f in cf.as_completed(futs):
                    b = futs[f]
                    (bst, bt, _), b_time = f.result()
                    rec["core_s"][b] = round(g_time + b_time, 2)
                    core_s[b] += g_time + b_time
                    verdict = judge(gt, bst, bt)
                    rec["verdicts"][b] = verdict
                    if verdict in DETECT:
                        first_kill[b] = {"k": k, "verdict": verdict, "core_h": round(core_s[b] / 3600, 3)}
                    elif verdict == "TIMING":
                        timing_only.setdefault(b, k)
                rec["golden_stats"] = {x: gt.get(x) for x in ("cycles", "end_reached", "watchdog_fires", "progress_pct")}
            with log_path.open("a") as fh:
                fh.write(json.dumps(rec) + "\n")
            new = sorted(b for b, v in rec["verdicts"].items() if v in DETECT)
            cs = cov_summary.summarize(cum_pts) if cum_pts else {}
            print(f"[{k + 1:4d}/{a.n}] golden={st:<7} new={','.join(x.replace('driver_', '') for x in new) or '-':<12} "
                  f"det={len(first_kill):2d}/{len(bugs)} disc={n_disc} cum_line={cs.get('line', {}).get('pct', 0):5.1f} "
                  f"cum_tog={cs.get('toggle', {}).get('pct', 0):5.1f}  {time.time() - t0:5.1f}s "
                  f"(total {(time.time() - t_start) / 60:.1f}m)", flush=True)
            curve.append({"k": k, "detected": len(first_kill),
                          "cum_line": cs.get("line", {}).get("pct"), "cum_toggle": cs.get("toggle", {}).get("pct")})
            sum_path.write_text(json.dumps({
                "source": a.source, "policy": str(a.policy) if a.policy else None, "n": a.n, "steps": a.steps,
                "jitter": not a.no_jitter, "isa": a.isa, "oracle": a.oracle,
                "core_h_per_bug": {b: round(core_s[b] / 3600, 3) for b in bugs},
                "golden_end_rate": round(g_end / max(1, len(curve)), 3),
                "spike": a.spike, "discarded": n_disc,
                "n_bugs": len(bugs), "detected": len(first_kill),
                "first_kill": first_kill, "timing_only_first": timing_only, "survivors": sorted(b for b in bugs if b not in first_kill),
                "curve": curve}, indent=1))
            if len(first_kill) == len(bugs):
                print("all bugs detected")
                break

    print(f"\nDetected {len(first_kill)}/{len(bugs)}:")
    for b in sorted(first_kill, key=lambda x: (not x.startswith("driver_"), int(x.split("_")[1]) if x.startswith("driver_") else 0)):
        ch = first_kill[b].get("core_h")
        print(f"  {b:<12} {first_kill[b]['verdict']:<7} at stimulus #{first_kill[b]['k'] + 1}"
              + (f"  ({ch:.2f} core-h)" if ch is not None else ""))
    surv = [b for b in bugs if b not in first_kill]
    print(f"survivors: {' '.join(b.replace('driver_', '') for b in surv)}")
    t = [b.replace('driver_', '') for b in surv if b in timing_only]
    if t:
        print(f"  of which timing-only divergence seen (not counted): {' '.join(t)}")
    print(f"summary: {sum_path}")


if __name__ == "__main__":
    main()
