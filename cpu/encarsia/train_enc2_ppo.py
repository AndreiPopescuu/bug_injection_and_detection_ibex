"""PPO from scratch on the full codec_enc2 action space (88 ops) under
harness_v2, on the golden cellift Ibex.

Usage:
  python3 train_enc2_ppo.py --episodes 300 --out ppo_enc2.zip
  (needs work_v2/golden/sim_build_golden/Vtop -> run run_campaign_v2.sh once)
"""
from __future__ import annotations

import argparse
import json
import time
from pathlib import Path

from stable_baselines3 import PPO
from stable_baselines3.common.callbacks import BaseCallback

import codec_enc2 as C
from env_enc2 import Enc2Env

HERE = Path(__file__).resolve().parent
DEFAULT_VTOP = HERE / "work_v2" / "golden" / "sim_build_golden" / "Vtop"


class Logger(BaseCallback):
    def __init__(self, total, ckpt_every, ckpt_dir, log_path):
        super().__init__()
        self.total, self.ckpt_every, self.ckpt_dir, self.log_path = total, ckpt_every, ckpt_dir, log_path
        self.hist: list[dict] = []
        self.t0 = time.time()

    def _on_step(self):
        info = self.locals["infos"][0]
        if "reward" not in info and "vtop_failed" not in info:
            return True
        ep = len(self.hist) + 1
        self.hist.append({"ep": ep, **{k: (v.item() if hasattr(v, "item") else v) for k, v in info.items()
                                       if isinstance(v, (int, float, bool, str)) or getattr(v, "ndim", 1) == 0}})
        dt = time.time() - self.t0
        print(f"ep {ep:4d}/{self.total} r={info.get('reward', -1):7.2f} line={info.get('ep_line', 0):5.1f} "
              f"tog={info.get('ep_toggle', 0):5.1f} cum_line={info.get('cum_line', 0):5.1f} "
              f"cum_tog={info.get('cum_toggle', 0):5.1f} new={info.get('new_points', 0):4d} "
              f"prog={info.get('progress_pct', 0):5.1f}% cyc={info.get('cycles', 0):6d} "
              f"wd={info.get('watchdog_fires', 0)} t={dt / 60:5.1f}m eta={dt / ep * (self.total - ep) / 60:5.1f}m",
              flush=True)
        if ep % self.ckpt_every == 0:
            self.model.save(str(self.ckpt_dir / f"ppo_enc2_ep{ep:04d}.zip"))
            self.log_path.write_text(json.dumps({"episodes": self.hist}, indent=1))
        return True


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--episodes", type=int, default=300)
    ap.add_argument("--episode-steps", type=int, default=1024)
    ap.add_argument("--seed", type=int, default=0)
    ap.add_argument("--vtop", type=Path, default=DEFAULT_VTOP)
    ap.add_argument("--out", type=Path, default=HERE / "ppo_enc2.zip")
    ap.add_argument("--log", type=Path, default=HERE / "ppo_enc2_train.json")
    ap.add_argument("--ckpt-every", type=int, default=50)
    ap.add_argument("--ckpt-dir", type=Path, default=HERE / "ppo_enc2_ckpts")
    args = ap.parse_args()

    env = Enc2Env(args.vtop, episode_steps=args.episode_steps, seed=args.seed)
    args.ckpt_dir.mkdir(parents=True, exist_ok=True)
    # n_steps = 2 episodes per update; entropy bonus keeps the 88-op policy diverse
    model = PPO("MlpPolicy", env, n_steps=2 * args.episode_steps, batch_size=256, ent_coef=0.01,
                gamma=1.0, verbose=0, seed=args.seed)
    print(f"PPO enc2: N_OPS={C.N_OPS}, {args.episodes} episodes x {args.episode_steps} steps")
    cb = Logger(args.episodes, args.ckpt_every, args.ckpt_dir, args.log)
    model.learn(total_timesteps=args.episodes * args.episode_steps, callback=cb)
    model.save(str(args.out))
    # episode-constant obs features at the end of training (for faithful offline rollout)
    env.reset()
    ctx = [float(x) for x in env._obs()]
    Path(str(args.out) + ".obsctx.json").write_text(json.dumps(ctx))
    args.log.write_text(json.dumps({"episodes": cb.hist, "n_ops": C.N_OPS}, indent=1))
    print(f"saved {args.out}, log {args.log}")


if __name__ == "__main__":
    main()
