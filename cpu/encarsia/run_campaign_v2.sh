#!/usr/bin/env bash
# Encarsia differential campaign on harness_v2 (trap handler, debug ROM,
# WFI waker, PC aliasing, MMIO irq/debug/bus-error stimulus, netlist RF).
#
# Builds each variant ONCE into work_v2/<id>/ (reused across stimuli), then
# runs the stimulus with a wall-clock timeout per variant.
#
# Verdicts:  SURVIVE  bus trace identical to golden
#            KILLED   bus trace differs
#            HANG     variant produced no trace within RUN_TIMEOUT while the
#                     golden did (liveness failure; counted as detected)
#
# Usage:
#   PROGRAM_JSON=enc2_random_s0.json [CAMPAIGN_NAME=enc2_random_s0] [BUS_SEED=1]
#   [PARALLEL=4] [RUN_TIMEOUT=900] [MAX_CYCLES=...] bash run_campaign_v2.sh
#   (PROGRAM_HEX=... also accepted: agent words, harness adds prologue etc.)
set -euo pipefail

HERE=$(cd "$(dirname "$0")" && pwd)
cd "$HERE"

if [ -z "${PROGRAM_JSON:-}" ] && [ -z "${PROGRAM_HEX:-}" ]; then
  echo "PROGRAM_JSON or PROGRAM_HEX required"; exit 1
fi
STIM=${PROGRAM_JSON:-$PROGRAM_HEX}
STIM=$(readlink -f "$STIM")
CNAME=${CAMPAIGN_NAME:-$(basename "${STIM%.*}")}
: "${PARALLEL:=4}"
: "${RUN_TIMEOUT:=900}"
: "${BUS_SEED:=}"
: "${MAX_CYCLES:=}"
# TEST_MODULE=test_encarsia -> legacy harness (no trap handler), for baselines
: "${TEST_MODULE:=test_encarsia_v2}"
TAG=$CNAME${BUS_SEED:+_bus$BUS_SEED}
[ "$TEST_MODULE" = test_encarsia ] && TAG=${TAG}_legacy
WORK=$HERE/work_v2
OUT_DIR=$HERE/traces_v2/$TAG
mkdir -p "$WORK" "$OUT_DIR"

if [ -n "${PROGRAM_JSON:-}" ]; then STIM_ENV="PROGRAM_JSON=$STIM"; else STIM_ENV="PROGRAM_HEX=$STIM"; fi

JOBS=("golden converted/reference_driver.v ibex_golden_driver")
for f in converted/driver_*.v; do
  id=$(basename "$f" .v)
  JOBS+=("$id $f ibex_bug_${id}")
done

echo "=== Encarsia v2 campaign: $CNAME  (${#JOBS[@]} variants, P=$PARALLEL, bus_seed='${BUS_SEED}') ==="
export HERE WORK OUT_DIR STIM_ENV RUN_TIMEOUT BUS_SEED MAX_CYCLES TEST_MODULE
printf '%s\n' "${JOBS[@]}" | xargs -n 3 -P "$PARALLEL" bash -c '
  id=$1; verilog=$2; module=$3
  wd=$WORK/$id
  mkdir -p "$wd"
  for f in Makefile encarsia_tb.sv harness_v2.py codec_enc2.py test_encarsia_v2.py test_encarsia.py; do
    cmp -s "$HERE/$f" "$wd/$f" || cp "$HERE/$f" "$wd/$f"
  done
  cd "$wd"
  MK="make MODULE=$TEST_MODULE DUT_MODULE=$module DUT_VERILOG=$HERE/$verilog BUILD=$id"
  if [ ! -x sim_build_$id/Vtop ]; then echo "[$id] $(date +%H:%M:%S) building (~10-20 min)..."; fi
  tb=$(date +%s)
  if ! $MK sim_build_$id/Vtop > build.log 2>&1; then echo "[$id] BUILD FAIL (see $wd/build.log)"; exit 0; fi
  [ $(( $(date +%s) - tb )) -gt 30 ] && echo "[$id] $(date +%H:%M:%S) built in $(( $(date +%s) - tb ))s"
  rm -f coverage.dat "$OUT_DIR/${id}_trace.json"
  t0=$(date +%s)
  env $STIM_ENV TRACE_OUT="$OUT_DIR/${id}_trace.json" BUS_SEED="$BUS_SEED" ${MAX_CYCLES:+MAX_CYCLES=$MAX_CYCLES} \
    timeout "$RUN_TIMEOUT" $MK sim > "$OUT_DIR/${id}.log" 2>&1 || true
  [ -f coverage.dat ] && cp coverage.dat "$OUT_DIR/${id}_coverage.dat"
  echo "[$id] done in $(( $(date +%s) - t0 ))s"
' _

mkdir -p "$HERE/results_v2"
python3 - "$OUT_DIR" "$HERE/results_v2/${TAG}_summary.json" <<'PY'
import json, sys, pathlib
out_dir, summary_path = pathlib.Path(sys.argv[1]), pathlib.Path(sys.argv[2])
sys.path.insert(0, str(summary_path.parent.parent))
import cov_summary

def coverage_pct(dat):
    if not dat.exists():
        return None
    return cov_summary.summary_of(str(dat))

def load(p):
    try:
        return json.loads(p.read_text())
    except Exception:
        return None

def first_div(a, b, key):
    ta, tb = a[key], b[key]
    for i, (x, y) in enumerate(zip(ta, tb)):
        if x != y:
            return {"bus": key, "index": i, "golden": x, "bug": y}
    if len(ta) != len(tb):
        return {"bus": key, "index": min(len(ta), len(tb)), "golden_len": len(ta), "bug_len": len(tb)}
    return None

golden = load(out_dir / "golden_trace.json")
if golden is None:
    sys.exit("golden trace missing -> see golden.log")
TR = ("instr_trace", "data_trace")
results = []
for log in sorted(out_dir.glob("*.log")):
    name = log.stem
    t = load(out_dir / f"{name}_trace.json")
    cov = coverage_pct(out_dir / f"{name}_coverage.dat")
    if name == "golden":
        verdict, div = "GOLDEN", None
    elif t is None:
        verdict, div = "HANG", None
    elif all(t[k] == golden[k] for k in TR):
        verdict, div = "SURVIVE", None
    else:
        verdict = "KILLED"
        div = first_div(golden, t, "data_trace") or first_div(golden, t, "instr_trace")
    results.append({"id": name, "verdict": verdict, "coverage": cov, "first_divergence": div,
                    "stats": {k: (t or {}).get(k) for k in ("cycles", "end_reached", "wfi_wakes", "watchdog_fires",
                                                            "relocations", "progress_pct", "stim_events")}})

bugs = [r for r in results if r["verdict"] != "GOLDEN"]
det = [r for r in bugs if r["verdict"] in ("KILLED", "HANG")]
g = next(r for r in results if r["verdict"] == "GOLDEN")
summary = {"name": out_dir.name, "killed": sorted(r["id"] for r in det), "n_bugs": len(bugs),
           "golden_stats": g["stats"], "golden_coverage": g["coverage"], "results": results}
summary_path.write_text(json.dumps(summary, indent=2))
print(f"\nDetected: {len(det)}/{len(bugs)} ({100*len(det)/len(bugs):.1f}%)  "
      f"[KILLED={sum(r['verdict']=='KILLED' for r in bugs)} HANG={sum(r['verdict']=='HANG' for r in bugs)}]")
c = g["coverage"] or {}
for k in ("line", "toggle"):
    if c.get(k):
        print(f"golden {k:<6} {c[k]['pct']:6.2f}%  ({c[k]['hit']}/{c[k]['total']})")
print(f"golden stats: {g['stats']}")
print(f"\n{'variant':<14} {'verdict':<8} {'line%':>7} {'toggle%':>8}  first divergence")
for r in sorted(results, key=lambda r: r["id"]):
    c = r["coverage"] or {}
    ln = c.get("line", {}) or {}
    tg = c.get("toggle", {}) or {}
    d = r["first_divergence"]
    ds = f"{d['bus']}[{d['index']}]" if d else ""
    print(f"{r['id']:<14} {r['verdict']:<8} {ln.get('pct', float('nan')):7.2f} {tg.get('pct', float('nan')):8.2f}  {ds}")
print(f"\nsummary: {summary_path}")
PY
