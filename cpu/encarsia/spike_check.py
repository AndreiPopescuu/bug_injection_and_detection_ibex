"""Run harness programs on Spike (the paper's reference model) and compare with RTL.

The FLAT_MEM harness (harness_v2.flat_mode) gives every program a memory map Spike
reproduces exactly: read-only code pages (hmem 'rom' plugin), zero-initialised RAM
elsewhere, faulting bus-error/MMIO window (hmem 'hpage'), signature x1..x31 read
from page 0 (hmem 'sig'). Spike stops through HTIF: the Spike image only replaces
the final `j .` of the epilogue by a write to `tohost`.

  # calibration: does golden RTL agree with Spike?
  python3 spike_check.py calib --n 50 --steps 4096 [--source random|policy --policy x.zip]
  # confirm detections: bug RTL vs Spike on given stimuli
  python3 spike_check.py confirm --bugs 39,394 --k 0,1 --steps 4096

env SPIKE (default ~/spike/bin/spike, then ~/tools/spike/bin/spike, then PATH)
"""
from __future__ import annotations

import argparse
import concurrent.futures as cf
import json
import os
import shutil
import struct
import subprocess
import sys
from pathlib import Path

os.environ["FLAT_MEM"] = "1"          # before harness import users build Images
os.environ["ISA_MODE"] = "1"

import harness_v2 as H                 # noqa: E402
from budget_campaign import PolicyGen, RandomGen, vtop_of   # noqa: E402
from env_enc2 import Runner            # noqa: E402

HERE = Path(__file__).resolve().parent
SPIKE_ENV = {"FLAT_MEM": "1", "ISA_MODE": "1"}
ISA = os.environ.get("SPIKE_ISA", "rv32imc")
PRIV = os.environ.get("SPIKE_PRIV", "mu")


def spike_bin():
    for p in (os.environ.get("SPIKE"), Path.home() / "spike/bin/spike", Path.home() / "tools/spike/bin/spike"):
        if p and Path(p).exists():
            return str(p)
    p = shutil.which("spike")
    if p:
        return p
    raise SystemExit("spike not found (set SPIKE=...)")


def spike_prefix():
    return Path(spike_bin()).resolve().parent.parent


def plugin_so():
    """Build spike/hmem.so against the Spike installation (once)."""
    src = HERE / "spike" / "hmem.cc"
    so = HERE / "spike" / "hmem.so"
    if not so.exists() or so.stat().st_mtime < src.stat().st_mtime:
        inc = spike_prefix() / "include"
        subprocess.run(["g++", "-O2", "-std=c++17", "-fPIC", "-shared", f"-I{inc}", str(src), "-o", str(so)],
                       check=True)
    return so


# ------------------------------------------------------------------ minimal ELF32 (tohost/fromhost only)
def write_elf(path: Path, entry: int):
    data = bytes(16)                                   # tohost (8) + fromhost (8)
    shstr = b"\0.data\0.symtab\0.strtab\0.shstrtab\0"
    strtab = b"\0tohost\0fromhost\0"
    sym = lambda name, val: struct.pack("<IIIBBH", name, val, 8, 0x11, 0, 1)   # GLOBAL OBJECT, shndx=1
    symtab = bytes(16) + sym(1, H.TOHOST) + sym(8, H.TOHOST + 8)
    ehsz, phsz, shsz = 52, 32, 40
    off_data = ehsz + phsz
    off_sym = off_data + len(data)
    off_str = off_sym + len(symtab)
    off_shs = off_str + len(strtab)
    off_sh = (off_shs + len(shstr) + 3) & ~3
    eh = (b"\x7fELF\x01\x01\x01" + bytes(9) +
          struct.pack("<HHIIIIIHHHHHH", 2, 243, 1, entry, ehsz, off_sh, 0, ehsz, phsz, 1, shsz, 5, 4))
    ph = struct.pack("<IIIIIIII", 1, off_data, H.TOHOST, H.TOHOST, len(data), len(data), 6, 4)
    sh = [bytes(shsz),
          struct.pack("<IIIIIIIIII", 1, 1, 3, H.TOHOST, off_data, len(data), 0, 0, 8, 0),
          struct.pack("<IIIIIIIIII", 7, 2, 0, 0, off_sym, len(symtab), 3, 1, 4, 16),
          struct.pack("<IIIIIIIIII", 15, 3, 0, 0, off_str, len(strtab), 0, 0, 1, 0),
          struct.pack("<IIIIIIIIII", 23, 3, 0, 0, off_shs, len(shstr), 0, 0, 1, 0)]
    blob = eh + ph + data + symtab + strtab + shstr
    blob += bytes(off_sh - len(blob)) + b"".join(sh)
    path.write_bytes(blob)


PREBOOT = H.PREBOOT


def ram_regions(img):
    holes = sorted([(0x0, 0x2000), (0x02000000, 0x03000000), (0xFFFFF000, 1 << 32)] + list(img.rom))
    out, cur = [], 0
    for lo, hi in holes:
        while lo > cur:                   # Spike rejects huge regions: 256 MiB chunks
            s = min(0x10000000, lo - cur)
            out.append((cur, s))
            cur += s
        cur = max(cur, hi)
    return out


def run_spike(acts, wd: Path, timeout=120, log=False):
    """Returns (status, sig) with status 'ok' (tohost reached) | 'timeout' | 'error:<rc>'."""
    wd.mkdir(parents=True, exist_ok=True)
    img = H.image_from_actions(acts)
    words = img.mem                    # identical to the RTL image (preboot + tohost epilogue included)
    devs = [f"--device=hmem,0x0,sig:4096:{wd / 'sig.bin'}", "--device=hmem,0xfffff000,hpage:4096"]
    for i, (lo, hi) in enumerate(img.rom):
        f = wd / f"rom{i}.bin"
        f.write_bytes(b"".join(struct.pack("<I", words.get(a, 0)) for a in range(lo, hi, 4)))
        devs.append(f"--device=hmem,{lo:#x},rom:{hi - lo}:{f}")
    (wd / "sig.bin").unlink(missing_ok=True)
    elf = wd / "prog.elf"
    write_elf(elf, PREBOOT)
    mem = ",".join(f"{b:#x}:{s:#x}" for b, s in ram_regions(img))
    cmd = [spike_bin(), f"--isa={ISA}", f"--priv={PRIV}", f"--pc={PREBOOT:#x}", f"-m{mem}",
           f"--extlib={plugin_so()}", *devs]
    if log:
        cmd += ["-l", "--log-commits", f"--log={wd / 'spike.log'}"]
    cmd.append(str(elf))
    (wd / "cmd.txt").write_text(" ".join(cmd))
    try:
        p = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
    except subprocess.TimeoutExpired:
        return "timeout", None
    (wd / "spike.out").write_text(p.stdout + p.stderr)
    if p.returncode != 0:
        return f"error:{p.returncode}", None
    sig = wd / "sig.bin"
    if not sig.exists():
        return "nosig", None
    return "ok", list(struct.unpack("<31I", sig.read_bytes()))


rtl_sig = H.flat_signature


def gen_from(a):
    return RandomGen(a.steps) if a.source == "random" else PolicyGen(a.policy, a.steps)


def fmt_diff(x, y):
    return ", ".join(f"x{i + 1}: {u:#010x}!={v:#010x}" for i, (u, v) in enumerate(zip(x, y)) if u != v)


def calib(a):
    gen = gen_from(a)
    out = a.out / "calib"
    stats = {"agree": 0, "sig_diff": 0, "golden_noend": 0, "spike_noend": 0}
    rows = []

    def one(k):
        acts = gen(k)
        g = Runner(vtop_of("golden"), out / f"k{k}" / "rtl")
        st, gt, _ = g.run_trace(acts, 1800, SPIKE_ENV)
        sst, ssig = run_spike(acts, out / f"k{k}" / "spike", log=a.log)
        return k, st, gt, sst, ssig

    with cf.ThreadPoolExecutor(a.jobs) as ex:
        for k, st, gt, sst, ssig in ex.map(one, range(a.k0, a.k0 + a.n)):
            gsig = rtl_sig(gt) if st == "ok" else None
            if gsig is None:
                verdict = "golden_noend"
            elif ssig is None:
                verdict = "spike_noend"
            else:
                verdict = "agree" if gsig == ssig else "sig_diff"
            stats[verdict] += 1
            extra = fmt_diff(gsig, ssig) if verdict == "sig_diff" else (sst if verdict == "spike_noend" else "")
            print(f"[k={k:4d}] {verdict:<13} {extra[:200]}", flush=True)
            rows.append({"k": k, "verdict": verdict, "spike": sst, "golden": st,
                         "golden_end": bool(gt and gt.get("end_reached"))})
    print("\n", json.dumps(stats))
    (out / "calib.json").write_text(json.dumps({"stats": stats, "rows": rows}, indent=1))


def confirm(a):
    gen = gen_from(a)
    bugs = [f"driver_{b.strip()}" for b in a.bugs.split(",")]
    out = a.out / "confirm"
    for k in [int(x) for x in a.k.split(",")]:
        acts = gen(k)
        sst, ssig = run_spike(acts, out / f"k{k}" / "spike")
        g = Runner(vtop_of("golden"), out / f"k{k}" / "golden")
        st, gt, _ = g.run_trace(acts, 1800, SPIKE_ENV)
        gsig = rtl_sig(gt) if st == "ok" else None
        ref_ok = ssig is not None and gsig == ssig
        print(f"\n=== stimulus k={k}: spike={sst}  golden==spike: {ref_ok}")
        if not ref_ok:
            print("   reference disagreement -> input discarded (paper's false-positive filter)")
            continue
        cap = str(20 * gt["cycles"] + 2000)

        def run(b):
            r = Runner(vtop_of(b), out / f"k{k}" / b)
            return b, r.run_trace(acts, 3600, dict(SPIKE_ENV, MAX_CYCLES=cap))

        with cf.ThreadPoolExecutor(a.jobs) as ex:
            for b, (bst, bt, _) in ex.map(run, bugs):
                bsig = rtl_sig(bt) if bst == "ok" else None
                if bsig is None:
                    v = "DETECTED (does not terminate; Spike does)"
                elif bsig != ssig:
                    v = "DETECTED (" + fmt_diff(bsig, ssig)[:120] + ")"
                else:
                    v = "not detected"
                print(f"   {b:<12} {v}", flush=True)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("mode", choices=["calib", "confirm"])
    ap.add_argument("--source", choices=["random", "policy"], default="random")
    ap.add_argument("--policy", type=Path)
    ap.add_argument("--steps", type=int, default=4096)
    ap.add_argument("--n", type=int, default=20)
    ap.add_argument("--k0", type=int, default=0)
    ap.add_argument("--k", default="0")
    ap.add_argument("--bugs", default="")
    ap.add_argument("--jobs", type=int, default=4)
    ap.add_argument("--log", action="store_true", help="keep a Spike commit log per program")
    ap.add_argument("--out", type=Path, default=HERE / "results_budget" / "_spike")
    a = ap.parse_args()
    a.out = a.out.resolve()
    calib(a) if a.mode == "calib" else confirm(a)


if __name__ == "__main__":
    sys.exit(main())
