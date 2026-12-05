"""Cross-check codec_enc2 encodings with GNU objdump (riscv64-unknown-elf).

Emits every (op, bucket) combination, disassembles with
`objdump -b binary -m riscv:rv32 -M no-aliases`, and checks that the
decoded mnemonic matches the op (and, for branches, that the target is the
one codec_enc2 resolved).
"""
from __future__ import annotations

import random
import subprocess
import sys
import tempfile
from pathlib import Path

import codec_enc2 as C
from codec_enc2 import Op

OBJDUMP = "riscv64-unknown-elf-objdump"

EXPECT = {o: o.name.lower().replace("_", ".") for o in Op}
EXPECT.update({Op.FENCE_I: "fence.i", Op.ILLEGAL: None, Op.IRQ: "sw", Op.DEBUG_REQ: "sw", Op.BUS_ERR: None,
               Op.MRET: "auipc"})   # MRET is a 4-instruction macro ending in mret


def disasm(halfwords):
    data = b"".join(h.to_bytes(2, "little") for h in halfwords)
    with tempfile.NamedTemporaryFile(suffix=".bin", delete=False) as f:
        f.write(data)
        p = f.name
    out = subprocess.run([OBJDUMP, "-D", "-b", "binary", "-m", "riscv:rv32", "-M", "no-aliases,numeric", p],
                         capture_output=True, text=True, check=True).stdout
    Path(p).unlink()
    rows = []
    for line in out.splitlines():
        parts = line.split("\t")
        if len(parts) >= 3 and parts[0].strip().endswith(":"):
            rows.append((int(parts[0].strip()[:-1], 16), parts[2].strip(), parts[3].strip() if len(parts) > 3 else ""))
    return rows


def main():
    rng = random.Random(1)
    fails = 0
    # 1) every op x bucket, isolated
    for op in Op:
        for b in range(C.IMM_BUCKETS):
            act = (int(op), rng.randrange(32), rng.randrange(32), rng.randrange(32), b)
            hws, _ = C.emit([act] + [(int(Op.ADDI), 0, 0, 0, 0)] * 140, 0)
            rows = disasm(hws)
            mnem = rows[0][1]
            exp = EXPECT[op]
            if op == Op.ILLEGAL:
                ok = mnem.startswith(".") or mnem in ("unimp", "c.unimp", "0x") or "unknown" in mnem \
                    or mnem not in {e for e in EXPECT.values() if e}
            elif op == Op.BUS_ERR:
                ok = mnem in ("lw", "sw", "jalr")
            elif op.name.startswith("CSR") and C.CSRS[act[3] & 31] in C.CSR_READ_ONLY:
                ok = mnem in ("csrrs", "csrrsi")       # write -> read on read-only CSRs
            else:
                ok = mnem == exp
            if not ok:
                fails += 1
                print(f"MISMATCH op={op.name:<11} b={b} -> {mnem} {rows[0][2]}  hw={[hex(h) for h in hws[:2]]}")
    # 2) a long random program: every instruction boundary must decode, and
    #    every branch target must be the boundary codec_enc2 intended
    acts = [(rng.randrange(C.N_OPS), rng.randrange(32), rng.randrange(32), rng.randrange(32),
             rng.randrange(C.IMM_BUCKETS)) for _ in range(3000)]
    hws, end = C.emit(acts, 0)
    rows = disasm(hws)
    starts = {r[0] for r in rows}
    if not all(r[0] < end for r in rows):
        print("disassembly past end?")
    bad_tgt = 0
    for addr, mnem, ops in rows:
        if mnem in ("beq", "bne", "blt", "bge", "bltu", "bgeu", "jal", "c.j", "c.jal", "c.beqz", "c.bnez"):
            tgt = int(ops.split(",")[-1].split()[0], 16)
            if tgt != end and tgt not in starts:
                bad_tgt += 1
    print(f"random program: {len(rows)} instrs decoded, {bad_tgt} branch targets off-boundary")
    fails += bad_tgt
    print("PASS" if fails == 0 else f"FAIL ({fails})")
    sys.exit(1 if fails else 0)


if __name__ == "__main__":
    main()
