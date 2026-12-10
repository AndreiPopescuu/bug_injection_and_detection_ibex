"""Detection speed: PPO vs random under the Spike (paper) oracle.
usage: python plot_ppo_vs_random.py <results_budget dir> <out.png>"""
import json, sys
from pathlib import Path
import matplotlib.pyplot as plt

root, out = Path(sys.argv[1]), Path(sys.argv[2])
RUNS = [("PPO", root / "_sp_ppo20", "#257de0", "-", "o"),
        ("Random", root / "_sp_rand20", "#f47230", "--", "s")]
INK, INK2, GRID = "#191919", "#666666", "#e6e6e6"

def load(d):
    s = json.loads((d / "summary.json").read_text())
    log = [json.loads(l) for l in (d / "log.jsonl").read_text().splitlines() if l.strip()]
    return s, log

data = {name: load(d) for name, d, *_ in RUNS}
bugs = sorted({b for s, _ in data.values() for b in s["core_h_per_bug"] if b != "golden_copy"},
              key=lambda b: int(b.split("_")[1]))

plt.rcParams.update({"font.size": 10, "axes.edgecolor": INK2, "axes.labelcolor": INK,
                     "xtick.color": INK2, "ytick.color": INK2, "font.family": "DejaVu Sans"})
fig, (a1, a2) = plt.subplots(1, 2, figsize=(12, 5.2), gridspec_kw={"width_ratios": [1.1, 1]})

# (a) cumulative detected vs programs
for name, d, col, ls, mk in RUNS:
    s, _ = data[name]
    xs = [p["k"] + 1 for p in s["curve"]]
    ys = [p["detected"] for p in s["curve"]]
    a1.step(xs, ys, where="post", color=col, lw=2, ls=ls, label=name)
    a1.annotate(f"{name}: {ys[-1]}/15", (xs[-1], ys[-1]), xytext=(6, 4 if name == "PPO" else -12),
                textcoords="offset points", color=INK, fontsize=9)
a1.axhline(9, color=INK2, lw=1, ls=":")
a1.text(1, 9.15, "Cascade (paper Encarsia): 9/15", color=INK2, fontsize=9)
a1.set_xlabel("Număr de programe rulate (din 20)")
a1.set_ylabel("Bug-uri detectate (cumulativ)")
a1.set_title("Bug-uri detectate vs. programe", color=INK, loc="left")
a1.set_ylim(0, 15.5); a1.set_xlim(0.5, max(len(data[n][0]["curve"]) for n in data) + 2.5)
a1.set_xticks([1,5,10,15,20])
a1.grid(axis="y", color=GRID, lw=0.8); a1.set_axisbelow(True)
a1.legend(frameon=False, loc="lower right")
for sp in ("top", "right"): a1.spines[sp].set_visible(False)

# (b) per-bug: program index of first detection
nmax = max(len(data[n][0]["curve"]) for n in data)
miss = nmax + 1.5
for i, (name, d, col, ls, mk) in enumerate(RUNS):
    s, _ = data[name]
    off = -0.17 if i == 0 else 0.17
    for j, b in enumerate(bugs):
        fk = s["first_kill"].get(b)
        x = fk["k"] + 1 if fk else miss
        a2.plot(x, j + off, marker=mk if fk else "x", ms=8, ls="none", color=col,
                mec="white" if fk else col, mew=1.5 if fk else 2,
                label=name if j == 0 else None)
a2.set_yticks(range(len(bugs)), [b.replace("driver_", "") for b in bugs])
a2.set_xticks(list(range(1, nmax + 1, 2)) + [miss], [str(t) for t in range(1, nmax + 1, 2)] + ["neprins"])
a2.set_xlim(0.3, miss + 0.8); a2.invert_yaxis()
a2.set_xlabel("Programul la care bug-ul e prins prima dată")
a2.set_ylabel("Bug Encarsia (driver ID)")
a2.set_title("Viteza de detecție pe bug", color=INK, loc="left")
a2.grid(axis="x", color=GRID, lw=0.8); a2.set_axisbelow(True)
a2.legend(frameon=False, loc="lower right", fontsize=9)
for sp in ("top", "right"): a2.spines[sp].set_visible(False)

fig.suptitle("PPO vs. random — oracol Spike (ca în paper-ul Encarsia), programe de 4096 instrucțiuni",
             color=INK, x=0.01, ha="left", fontsize=11)
fig.tight_layout()
fig.savefig(out, dpi=160, facecolor="white")

# table view
print("bug," + ",".join(n for n, *_ in RUNS))
for b in bugs:
    print(b.replace("driver_", "") + "," + ",".join(
        str(data[n][0]["first_kill"][b]["k"] + 1) if b in data[n][0]["first_kill"] else "-" for n, *_ in RUNS))
for n, *_ in RUNS:
    s, _ = data[n]
    print(n, "detected", s["detected"] - (1 if "golden_copy" in s["first_kill"] else 0),
          "discarded", s["discarded"], "core_h", round(sum(s["core_h_per_bug"].values()), 3))
