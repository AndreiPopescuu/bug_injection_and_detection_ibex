#!/usr/bin/env bash
# Runs the whole harness_v2 evaluation batch, then prints a kill table + union.
#   bash run_all_v2.sh 2>&1 | tee /tmp/run_all_v2.log
# First run builds the 15 bug variants (~1-1.5h at PARALLEL=2); later runs ~1-2 min per stimulus.
set -uo pipefail
cd "$(dirname "$0")"
source "${VENV:-$HOME/ibex_env}/bin/activate"
export PARALLEL=${PARALLEL:-2}

run() { echo; echo "################ $(date +%H:%M:%S) $*"; env "$@" bash run_campaign_v2.sh; }

# 1) full enc2 action space, random stimulus (also triggers the builds)
run PROGRAM_JSON=enc2_random_s0.json
# 2) old L9 stimuli, now with trap handler (before: 2/15)
run PROGRAM_HEX=l9_s0_stoch.hex
run PROGRAM_HEX=ppo_cellift_s0.hex
# 3) old best baselines on the legacy harness (comparable numbers on this PC)
run TEST_MODULE=test_encarsia MAX_CYCLES=25000 PROGRAM_HEX=ppo_encarsia_s0.hex
run TEST_MODULE=test_encarsia MAX_CYCLES=25000 PROGRAM_HEX=rvc_s0_stoch.hex
# 4) old best stimuli on the new harness
run PROGRAM_HEX=ppo_encarsia_s0.hex
run PROGRAM_HEX=rvc_s0_stoch.hex
# 5) more random enc2 seeds + bus timing jitter
for s in 1 2 3 4; do
  [ -f enc2_random_s$s.json ] || python3 gen_random_enc2.py --seed $s --out enc2_random_s$s.json
  run PROGRAM_JSON=enc2_random_s$s.json
done
run PROGRAM_JSON=enc2_random_s0.json BUS_SEED=1
run PROGRAM_JSON=enc2_random_s0.json BUS_SEED=2

echo; echo "################ SUMMARY"
python3 - <<'PY'
import json, glob, os
union_new, union_all = set(), set()
print(f"{'stimulus':<40} {'det':>5} {'line%':>7} {'tog%':>7}  killed")
for p in sorted(glob.glob("results_v2/*_summary.json"), key=os.path.getmtime):
    d = json.load(open(p)); name = os.path.basename(p)[:-13]
    k = [x.replace("driver_", "") for x in d["killed"]]
    c = d.get("golden_coverage") or {}
    ln = (c.get("line") or {}).get("pct", float("nan")); tg = (c.get("toggle") or {}).get("pct", float("nan"))
    print(f"{name:<40} {len(k):>2}/{d['n_bugs']:<2} {ln:7.2f} {tg:7.2f}  {' '.join(sorted(k, key=int))}")
    union_all |= set(k)
    if not name.endswith("_legacy"):
        union_new |= set(k)
print(f"\nUNION harness_v2 : {len(union_new)}/15  {' '.join(sorted(union_new, key=int))}")
print(f"UNION all        : {len(union_all)}/15  {' '.join(sorted(union_all, key=int))}")
PY
