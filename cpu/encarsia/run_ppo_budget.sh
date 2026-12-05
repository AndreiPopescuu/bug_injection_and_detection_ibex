#!/usr/bin/env bash
# Full PPO pipeline on harness_v2:
#   1) build all 15 bug variants + golden (skipped if already built)
#   2) train PPO on the golden core (coverage reward, no bug knowledge), one per TRAIN_SEED
#   3) big test-budget campaign with stochastic rollouts of each policy on all bugs
# Resumable: re-running skips finished training and continues the campaign.
#
#   bash run_ppo_budget.sh 2>&1 | tee /tmp/ppo_budget.log
# Knobs (env): TRAIN_SEEDS="0 1"  EPISODES=300  TRAIN_STEPS=2048
#              N=200 (stimuli per policy)  STEPS=4096 (instructions/actions per program)
#              JOBS=4 (parallel sims)  BUILD_JOBS=2
#              RANDOM_BASELINE=1 (also run uniform-random stimuli at the same budget, at the end)
#              VENV=~/ibex_env
set -euo pipefail
cd "$(dirname "$0")"
source "${VENV:-$HOME/ibex_env}/bin/activate"
: "${TRAIN_SEEDS:=0}" "${EPISODES:=300}" "${TRAIN_STEPS:=2048}"
: "${N:=200}" "${STEPS:=4096}" "${JOBS:=4}" "${BUILD_JOBS:=2}" "${RANDOM_BASELINE:=1}"
export PYTHONWARNINGS=ignore
echo "verilator: $(verilator --version 2>/dev/null)   cocotb: $(python3 -c 'import cocotb;print(cocotb.__version__)')"

echo "################ $(date +%H:%M:%S) 1) builds"
python3 budget_campaign.py --source random --n 0 --out results_budget/_build --build-jobs "$BUILD_JOBS"

for s in $TRAIN_SEEDS; do
  pol=ppo_enc2_s${s}_e${EPISODES}_t${TRAIN_STEPS}
  if [ ! -f "$pol.zip" ]; then
    echo "################ $(date +%H:%M:%S) 2) train $pol"
    python3 train_enc2_ppo.py --episodes "$EPISODES" --episode-steps "$TRAIN_STEPS" --seed "$s" \
      --out "$pol.zip" --log "${pol}_train.json" --ckpt-dir "${pol}_ckpts"
  else
    echo "################ 2) $pol.zip exists, skipping training"
  fi
  echo "################ $(date +%H:%M:%S) 3) budget $pol: N=$N x $STEPS steps"
  python3 budget_campaign.py --source policy --policy "$pol.zip" --n "$N" --steps "$STEPS" \
    --jobs "$JOBS" --out "results_budget/${pol}_n${N}_x${STEPS}"
done

if [ "$RANDOM_BASELINE" = 1 ]; then
  echo "################ $(date +%H:%M:%S) 4) random baseline: N=$N x $STEPS steps"
  python3 budget_campaign.py --source random --n "$N" --steps "$STEPS" --jobs "$JOBS" \
    --out "results_budget/random_n${N}_x${STEPS}"
fi

echo; echo "################ $(date +%H:%M:%S) SUMMARY  (bug@k = first detected at test #k)"
python3 - <<'PY'
import json, glob
union = set()
for p in sorted(glob.glob("results_budget/*/summary.json")):
    if "/_build/" in p:
        continue
    d = json.load(open(p)); k = sorted(d["first_kill"], key=lambda b: int(b.split("_")[1]))
    if p.split("/")[1].startswith("ppo_enc2_"):
        union |= set(k)
    print(f"{p.split('/')[1]:<45} {d['detected']:2d}/{d['n_bugs']}  "
          + " ".join(f"{b[7:]}@{d['first_kill'][b]['k'] + 1}" for b in k))
print(f"\nUNION PPO: {len(union)}/15  {' '.join(sorted((b[7:] for b in union), key=int))}")
PY
