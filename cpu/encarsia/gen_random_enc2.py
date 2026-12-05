"""Uniform-random stimulus over the full codec_enc2 action space.

Writes a PROGRAM_JSON ({"actions": [...]}) for test_encarsia_v2.

Usage: python3 gen_random_enc2.py --seed 0 --n 1024 --out enc2_random_s0.json
       [--exclude OP,OP,...]   (e.g. to ablate harness-level ops)
"""
from __future__ import annotations

import argparse
import collections
import json
import random
from pathlib import Path

import codec_enc2 as C


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--seed", type=int, default=0)
    ap.add_argument("--n", type=int, default=1024)
    ap.add_argument("--out", type=Path, required=True)
    ap.add_argument("--exclude", default="")
    args = ap.parse_args()

    excl = {C.Op[x.strip()] for x in args.exclude.split(",") if x.strip()}
    ops = [o for o in C.Op if o not in excl]
    rng = random.Random(args.seed)
    acts = [[int(rng.choice(ops)), rng.randrange(32), rng.randrange(32), rng.randrange(32),
             rng.randrange(C.IMM_BUCKETS)] for _ in range(args.n)]
    args.out.write_text(json.dumps({"actions": acts, "seed": args.seed, "codec": "enc2"}))
    hist = collections.Counter(C.Op(a[0]).name for a in acts)
    print(f"wrote {args.out}: {len(acts)} actions over {len(ops)} ops; "
          f"top: {hist.most_common(3)}")


if __name__ == "__main__":
    main()
