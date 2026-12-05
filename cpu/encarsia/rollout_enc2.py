"""Roll out a trained enc2 PPO policy into PROGRAM_JSON stimuli (offline,
no simulation). The episode-constant obs features (coverage fractions,
episode counter, last progress) are taken from <policy>.obsctx.json written
at the end of training, so the policy sees the same context as in training.

Usage: python3 rollout_enc2.py --policy ppo_enc2.zip --seeds 0 1 2 --out-prefix ppo_enc2
"""
from __future__ import annotations

import argparse
import collections
import json
from pathlib import Path

import numpy as np
from stable_baselines3 import PPO

import codec_enc2 as C
import env_enc2


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--policy", type=Path, required=True)
    ap.add_argument("--seeds", type=int, nargs="+", default=[0])
    ap.add_argument("--steps", type=int, default=1024)
    ap.add_argument("--out-prefix", default="ppo_enc2")
    ap.add_argument("--deterministic", action="store_true")
    a = ap.parse_args()

    model = PPO.load(str(a.policy))
    ctx_path = Path(str(a.policy) + ".obsctx.json")
    ctx = np.array(json.loads(ctx_path.read_text()), dtype=np.float32) if ctx_path.exists() \
        else np.zeros(env_enc2.N_OBS, dtype=np.float32)
    for seed in a.seeds:
        model.set_random_seed(seed)
        hist = collections.deque([0] * env_enc2.HIST, maxlen=env_enc2.HIST)
        acts = []
        for i in range(a.steps):
            obs = ctx.copy()          # coverage features are constant within an episode
            obs[0] = i / a.steps
            obs[3 + env_enc2.N_MOD:3 + env_enc2.N_MOD + env_enc2.HIST] = [h / C.N_OPS for h in hist]
            act, _ = model.predict(obs, deterministic=a.deterministic)
            act = [int(x) for x in act]
            acts.append(act)
            hist.append(act[0])
        out = Path(f"{a.out_prefix}_s{seed}.json")
        out.write_text(json.dumps({"actions": acts, "policy": str(a.policy), "seed": seed}))
        top = collections.Counter(C.Op(x[0]).name for x in acts).most_common(6)
        print(f"wrote {out}  distinct ops={len({x[0] for x in acts})}  top={top}")


if __name__ == "__main__":
    main()
