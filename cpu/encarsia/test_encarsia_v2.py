"""cocotb entry point for harness_v2 (campaign + RL training).

Program source (first one set wins):
  PROGRAM_JSON  {"actions": [[op,rd,rs1,rs2,imm], ...]}  (codec_enc2 actions)
                or {"machine_code": [w, ...]}               (agent words)
  PROGRAM_HEX   `<addr> <word>` per line -> agent words (address ignored;
                harness_v2 places them after its prologue)
Outputs:
  TRACE_OUT     JSON with bus traces (differential oracle) + run stats
  STATS_OUT     small JSON with run stats only (RL)
  MAX_CYCLES    cycle cap (default 60 * image_words + 3000)
"""
from __future__ import annotations

import json
import os
from pathlib import Path

import cocotb

import harness_v2 as H


def _load_image() -> H.Image:
    pj = os.environ.get("PROGRAM_JSON")
    if pj:
        data = json.loads(Path(pj).read_text())
        if "actions" in data:
            return H.image_from_actions([tuple(a) for a in data["actions"]])
        return H.Image([int(w) for w in data["machine_code"]])
    ph = os.environ.get("PROGRAM_HEX")
    if not ph:
        raise RuntimeError("set PROGRAM_JSON or PROGRAM_HEX")
    words = []
    for line in Path(ph).read_text().splitlines():
        line = line.strip()
        if line and not line.startswith("#"):
            words.append(int(line.split()[1], 16))
    return H.Image(words)


@cocotb.test()
async def encarsia_v2(dut):
    image = _load_image()
    max_cycles = int(os.environ.get("MAX_CYCLES", str(60 * image.n_words + 3000)))
    res = await H.run_image(dut, image, max_cycles)
    stats = {k: res[k] for k in ("cycles", "end_reached", "wfi_wakes", "watchdog_fires",
                                 "relocations", "progress_pct", "stim_events")}
    stats.update(n_words=image.n_words, instr_fetches=len(res["instr_trace"]),
                 data_accesses=len(res["data_trace"]))
    print(f"[encarsia_v2] {stats}")
    if os.environ.get("TRACE_OUT"):
        Path(os.environ["TRACE_OUT"]).write_text(json.dumps({**stats, **res}))
    if os.environ.get("STATS_OUT"):
        Path(os.environ["STATS_OUT"]).write_text(json.dumps(stats))
