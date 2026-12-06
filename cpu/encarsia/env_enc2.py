"""Gym env: one episode = one 1024-action codec_enc2 program run on the
golden cellift Ibex under harness_v2 (direct Vtop invocation, no make).

Observation (fixed 36 dims):
  [0] step / episode_steps     [1] cumulative toggle fraction
  [2] min(1, episodes / 500)   [3..26] per-module toggle fraction (24 slots)
  [27..34] last 8 ops / N_OPS  [35] last episode progress_pct / 100
Reward (episode end): count-based rarity over toggle+line points
  sum_p 1/sqrt(1 + n_p) / 100, n_p = #previous episodes that hit p,
  so the policy is paid for rare behaviour instead of saturating to 0.
"""
from __future__ import annotations

import json
import os
import re
import subprocess
import sysconfig
import tempfile
from collections import Counter, deque
from pathlib import Path

import gymnasium as gym
import numpy as np
from gymnasium import spaces

import codec_enc2 as C
import cov_summary

HERE = Path(__file__).resolve().parent
N_MOD = 24
HIST = 8
N_OBS = 3 + N_MOD + HIST + 1
_MOD_RE = re.compile(r"\x01page\x02v_toggle/([^\x01]+)")


def _cocotb_cfg(flag):
    # use the cocotb-config next to this interpreter, so it works without an activated venv
    import sys
    exe = Path(sys.executable).parent / "cocotb-config"
    try:
        return subprocess.run([str(exe) if exe.exists() else "cocotb-config", flag],
                              capture_output=True, text=True).stdout.strip()
    except OSError:
        return ""


def _libpython():
    lp = _cocotb_cfg("--libpython")
    if lp and Path(lp).is_file():
        return lp
    try:
        import find_libpython
        lp = find_libpython.find_libpython()
        if lp:
            return lp
    except ImportError:
        pass
    raise SystemExit("cannot locate libpython (cocotb-config/find_libpython failed)")


def _cocotb_env():
    """Env for running a prebuilt Vtop directly (cocotb 1.9 and 2.x)."""
    import cocotb
    libs = _cocotb_cfg("--lib-dir") or str(Path(cocotb.__file__).parent / "libs")
    import sys
    venv = {"VIRTUAL_ENV": sys.prefix} if sys.prefix != sys.base_prefix else {}
    return {
        **venv,   # cocotb's embedded interpreter only uses the venv if this is set
        "LD_LIBRARY_PATH": f"{libs}:" + os.environ.get("LD_LIBRARY_PATH", ""),
        "LIBPYTHON_LOC": _libpython(),
        "PYGPI_PYTHON_BIN": sys.executable,
        # cocotb 1.x names + cocotb 2.x names
        "MODULE": "test_encarsia_v2", "TOPLEVEL": "encarsia_tb",
        "COCOTB_TEST_MODULES": "test_encarsia_v2", "COCOTB_TOPLEVEL": "encarsia_tb",
        "TOPLEVEL_LANG": "verilog",
    }


class Runner:
    """Runs one program on a prebuilt Vtop in a private working dir."""

    def __init__(self, vtop: Path, workdir: Path | None = None):
        self.vtop = Path(vtop).resolve()
        if not self.vtop.exists():
            raise SystemExit(f"Vtop not found: {self.vtop} (run run_campaign_v2.sh once to build golden)")
        # absolute: Vtop runs with cwd=wd, so relative PROGRAM_JSON/TRACE_OUT paths would break
        self.wd = Path(workdir or tempfile.mkdtemp(prefix="enc2_rl_")).resolve()
        self.wd.mkdir(parents=True, exist_ok=True)
        self.env = os.environ.copy()
        self.env.update(_cocotb_env())
        self.env["PYTHONPATH"] = f"{HERE}:" + self.env.get("PYTHONPATH", "")

    def run(self, actions, timeout=600):
        prog = self.wd / "prog.json"
        stats = self.wd / "stats.json"
        cov = self.wd / "coverage.dat"
        for p in (stats, cov):
            p.unlink(missing_ok=True)
        prog.write_text(json.dumps({"actions": [list(map(int, a)) for a in actions]}))
        env = dict(self.env, PROGRAM_JSON=str(prog), STATS_OUT=str(stats))
        try:
            subprocess.run([str(self.vtop)], cwd=self.wd, env=env, timeout=timeout,
                           stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        except subprocess.TimeoutExpired:
            return None, None
        if not cov.exists() or not stats.exists():
            return None, None
        return json.loads(stats.read_text()), cov_summary.points(str(cov))

    def run_trace(self, actions, timeout=600, extra_env=None, coverage=False):
        """Run for the differential oracle. Returns (status, trace, cov_points):
        status 'ok' | 'timeout' | 'notrace'; trace has instr_trace/data_trace + stats."""
        prog, tr, cov = self.wd / "prog.json", self.wd / "trace.json", self.wd / "coverage.dat"
        for p in (tr, cov):
            p.unlink(missing_ok=True)
        prog.write_text(json.dumps({"actions": [list(map(int, a)) for a in actions]}))
        env = dict(self.env, PROGRAM_JSON=str(prog), TRACE_OUT=str(tr), **(extra_env or {}))
        try:
            with open(self.wd / "sim.log", "w") as log:   # kept for debugging failed runs
                subprocess.run([str(self.vtop)], cwd=self.wd, env=env, timeout=timeout,
                               stdout=log, stderr=subprocess.STDOUT)
        except subprocess.TimeoutExpired:
            return "timeout", None, None
        if not tr.exists():
            return "notrace", None, None
        pts = cov_summary.points(str(cov)) if coverage and cov.exists() else None
        return "ok", json.loads(tr.read_text()), pts


class Enc2Env(gym.Env):
    metadata = {"render_modes": []}

    def __init__(self, vtop: Path, episode_steps: int = 1024, seed: int | None = None, workdir=None):
        super().__init__()
        self.episode_steps = episode_steps
        self.runner = Runner(vtop, workdir)
        self.action_space = spaces.MultiDiscrete([C.N_OPS, 32, 32, 32, C.IMM_BUCKETS])
        self.observation_space = spaces.Box(0.0, 1.0, shape=(N_OBS,), dtype=np.float32)
        self._acts: list[tuple] = []
        self._hist = deque([0] * HIST, maxlen=HIST)
        self.n_episodes = 0
        self.hit_count: Counter = Counter()     # point -> #episodes that hit it
        self.modules: list[str] = []
        self.mod_tot: Counter = Counter()
        self.mod_cov: Counter = Counter()
        self.tog_total = 1
        self.last_progress = 0.0
        self.last_info: dict = {}

    def _obs(self):
        mods = [self.mod_cov[m] / max(1, self.mod_tot[m]) for m in self.modules[:N_MOD]]
        mods += [0.0] * (N_MOD - len(mods))
        cum_tog = sum(1 for p in self.hit_count if "v_toggle" in p) / self.tog_total
        return np.array([len(self._acts) / self.episode_steps, cum_tog, min(1.0, self.n_episodes / 500)]
                        + mods + [h / C.N_OPS for h in self._hist] + [self.last_progress / 100.0],
                        dtype=np.float32)

    def reset(self, *, seed=None, options=None):
        super().reset(seed=seed)
        self._acts = []
        self._hist = deque([0] * HIST, maxlen=HIST)
        return self._obs(), {}

    def step(self, action):
        a = tuple(int(x) for x in action)
        self._acts.append(a)
        self._hist.append(a[0])
        if len(self._acts) < self.episode_steps:
            return self._obs(), 0.0, False, False, {}
        stats, pts = self.runner.run(self._acts)
        self.n_episodes += 1
        if pts is None:
            self.last_info = {"vtop_failed": True}
            return self._obs(), -1.0, False, True, dict(self.last_info)
        hits = {p for p, c in pts.items() if c > 0 and ("v_toggle" in p or "v_line" in p)}
        reward = sum(1.0 / np.sqrt(1.0 + self.hit_count[p]) for p in hits) / 100.0
        new = [p for p in hits if self.hit_count[p] == 0]
        for p in hits:
            self.hit_count[p] += 1
        if not self.modules:
            for p in pts:
                m = _MOD_RE.search(p)
                if m:
                    self.mod_tot[m.group(1)] += 1
            self.modules = [m for m, _ in self.mod_tot.most_common(N_MOD)]
            self.tog_total = max(1, sum(self.mod_tot.values()))
        for p in new:
            m = _MOD_RE.search(p)
            if m:
                self.mod_cov[m.group(1)] += 1
        self.last_progress = float(stats.get("progress_pct", 0.0))
        summ = cov_summary.summarize(pts)
        cum = cov_summary.summarize({p: 1 for p in self.hit_count} | {p: 0 for p in pts if p not in self.hit_count})
        self.last_info = {
            "ep_line": summ.get("line", {}).get("pct", 0.0), "ep_toggle": summ.get("toggle", {}).get("pct", 0.0),
            "cum_line": cum.get("line", {}).get("pct", 0.0), "cum_toggle": cum.get("toggle", {}).get("pct", 0.0),
            "new_points": len(new), "reward": reward, **stats,
        }
        return self._obs(), float(reward), False, True, dict(self.last_info)
