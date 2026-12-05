"""Inspect a harness_v2 trace: disassemble the executed fetch stream.

Usage: python3 trace_tool.py <PROGRAM_JSON> <trace.json> [--n 80]
Prints, per instruction fetch, the address, its canonical (aliased) address,
region and the disassembly of the fetched word (GNU objdump).
"""
from __future__ import annotations

import argparse
import json
import subprocess
import tempfile
from pathlib import Path

import harness_v2 as H


def dis_word(w):
    with tempfile.NamedTemporaryFile(suffix=".bin", delete=False) as f:
        f.write(w.to_bytes(4, "little"))
        p = f.name
    out = subprocess.run(["riscv64-unknown-elf-objdump", "-D", "-b", "binary", "-m", "riscv:rv32",
                          "-M", "numeric", p], capture_output=True, text=True).stdout
    Path(p).unlink()
    ins = [ln.split("\t", 2)[-1].strip().replace("\t", " ") for ln in out.splitlines()
           if ln.strip()[:2] in ("0:", "2:")]
    return " | ".join(ins)


def region(img, a):
    if H.BOOT <= a < img.agent_base:
        return "prologue"
    if img.agent_base <= a < img.end_base:
        return "agent"
    if img.end_base <= a <= img.end_loop:
        return "epilogue"
    if H.TRAP_BASE <= a < H.TRAP_BASE + 0x200:
        return "trap"
    if H.DM_HALT <= a < H.DM_HALT + 0x100:
        return "debugrom"
    if H.ERR_LO <= a:
        return "ERR"
    return "ALIAS"


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("program")
    ap.add_argument("trace")
    ap.add_argument("--n", type=int, default=80)
    ap.add_argument("--skip", type=int, default=0)
    a = ap.parse_args()
    data = json.loads(Path(a.program).read_text())
    img = H.image_from_actions([tuple(x) for x in data["actions"]]) if "actions" in data else H.Image(data["machine_code"])
    tr = json.loads(Path(a.trace).read_text())
    print({k: tr[k] for k in ("cycles", "end_reached", "wfi_wakes", "stim_events")})
    print(f"agent_base=0x{img.agent_base:x} end_base=0x{img.end_base:x} end_loop=0x{img.end_loop:x}")
    for cyc, addr in tr["instr_trace"][a.skip:a.skip + a.n]:
        c = img.canon(addr)
        w, err = img.fetch(addr)
        print(f"{cyc:6d} {addr:08x} -> {c:08x} {region(img, addr):9s} {'ERR ' if err else ''}{dis_word(w)}")


if __name__ == "__main__":
    main()
