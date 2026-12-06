"""codec_enc2 — complete RV32IMC action space for the Encarsia (cellift) Ibex.

Self-contained (no dependency on the rl-coverage level* chain).

Target configuration (read from the Encarsia netlist):
    RV32I + M (fast multdiv) + C + Zicsr + Zifencei, RV32B=None,
    WritebackStage=1, BranchTargetALU=1, BranchPredictor=0, ICache=0,
    PMPEnable=0, MHPMCounterNum=10 (width 32), DbgTriggerEn=1 (1 trigger),
    debug module halt/exception addr = 0x1A110800 / 0x1A110808.

The program runs under harness_v2, which provides a trap handler, a debug
ROM, a WFI waker (NMI), PC aliasing, and an MMIO stimulus region. That makes
every op "safe", so the action space no longer needs a trap-free subset.

Action = (op, rd, rs1, rs2, imm_bucket), MultiDiscrete([N_OPS, 32, 32, 32, 8]).

Changes vs codec_l9 / codec_encarsia
-----------------------------------
+ ECALL, EBREAK, C.EBREAK, MRET, WFI are back (handled by the harness).
+ DRET (illegal in M-mode -> exercises dret_insn decode + illegal path;
  legal inside the debug ROM).
+ ILLEGAL: 8 illegal encodings (custom-0, Zbb, F-ext, C.FLW, all-zero ...).
+ IRQ: MMIO write that raises irq_software/timer/external/fast/NMI.
+ DEBUG_REQ: MMIO write that raises debug_req_i (-> debug ROM, DRET, dpc,
  dcsr, triggers).
+ BUS_ERR: load access fault / store access fault / instr access fault.
+ CSR set rebuilt for the cellift config (32 entries, chosen via rs2):
  adds mie, mip, misa, mcountinhibit, mhpmevent/mhpmcounter(h), tselect,
  tdata1-3, mcontext, scontext, dcsr, dpc, dscratch0, cpuctrl, secureseed.
  mtvec is read-only for the agent (protects the trap vector).
- Removed: redundant constant CSRs (mvendorid/marchid/mimpid/mconfigptr),
  `time` (not implemented), mhpmcounter4..8 / mhpmevent4..8 duplicates,
  the 16-NOP tail, and the C.NOP padding of every compressed op.
* Compressed ops are emitted as real 16-bit parcels, so 32-bit instructions
  can straddle word boundaries (fetch-FIFO unaligned paths).
* Branch/jump offsets are given in INSTRUCTIONS (k actions forward) and
  resolved to byte offsets at emit time, so targets always land on an
  instruction boundary.
"""
from __future__ import annotations

from enum import IntEnum

IMM_BUCKETS = 8
MMIO_BASE = 0xFFFFFF00          # x0-relative: offset -256
MMIO_IRQ_SW, MMIO_IRQ_TIMER, MMIO_IRQ_EXT, MMIO_IRQ_FAST, MMIO_IRQ_NMI, MMIO_DEBUG, MMIO_CLEAR = (
    0x00, 0x04, 0x08, 0x0C, 0x10, 0x14, 0x18)
BUS_ERR_BASE = 0xFFFFF800       # x0-relative: offset -2048 ; [BUS_ERR_BASE, MMIO_BASE) -> err


class Op(IntEnum):
    # RV32I register-register
    ADD = 0; SUB = 1; SLL = 2; SLT = 3; SLTU = 4; XOR = 5; SRL = 6; SRA = 7; OR = 8; AND = 9
    # RV32I register-immediate
    ADDI = 10; SLTI = 11; SLTIU = 12; XORI = 13; ORI = 14; ANDI = 15; SLLI = 16; SRLI = 17; SRAI = 18
    # loads / stores
    LB = 19; LH = 20; LW = 21; LBU = 22; LHU = 23; SB = 24; SH = 25; SW = 26
    # control flow + upper immediates
    BEQ = 27; BNE = 28; BLT = 29; BGE = 30; BLTU = 31; BGEU = 32
    JAL = 33; JALR = 34; LUI = 35; AUIPC = 36
    FENCE = 37; FENCE_I = 38
    # M extension
    MUL = 39; MULH = 40; MULHSU = 41; MULHU = 42; DIV = 43; DIVU = 44; REM = 45; REMU = 46
    # Zicsr
    CSRRW = 47; CSRRS = 48; CSRRC = 49; CSRRWI = 50; CSRRSI = 51; CSRRCI = 52
    # system / privileged
    ECALL = 53; EBREAK = 54; MRET = 55; WFI = 56; DRET = 57
    # RV32C (all 26 non-NOP RV32C instructions; C.NOP == C.ADDI with imm 0)
    C_ADDI4SPN = 58; C_LW = 59; C_SW = 60; C_ADDI = 61; C_JAL = 62; C_LI = 63
    C_ADDI16SP = 64; C_LUI = 65; C_SRLI = 66; C_SRAI = 67; C_ANDI = 68; C_SUB = 69
    C_XOR = 70; C_OR = 71; C_AND = 72; C_J = 73; C_BEQZ = 74; C_BNEZ = 75
    C_SLLI = 76; C_LWSP = 77; C_JR = 78; C_MV = 79; C_EBREAK = 80; C_JALR = 81
    C_ADD = 82; C_SWSP = 83
    # harness-level stimulus
    ILLEGAL = 84; IRQ = 85; DEBUG_REQ = 86; BUS_ERR = 87


N_OPS = len(Op)  # 88

# ---------------------------------------------------------------------------
# Value buckets
# ---------------------------------------------------------------------------
I_IMM = [0, 1, -1, 4, 0x7FF, -0x800, 0x555, -0x2AB]
SHAMT = [0, 1, 3, 7, 15, 16, 24, 31]
LS_OFF = [0, 1, 2, 3, 4, -1, -4, 0x7FF]                    # odd -> misaligned split
U_IMM = [0x00001, 0x12345, 0xABCDE, 0xFFFFF, 0x80000, 0x7FFFF, 0x00100, 0x00010]
AUIPC_IMM = [0x00000, 0x00001, 0x00010, 0xFFFFF, 0x80000, 0x12345, 0x7FFFF, 0x00100]
JALR_OFF = [0, 4, 8, -4, 1, 2, 3, 0x7FF]                   # odd -> branch_target_ex[0]=1
# forward distance in instructions (resolved at emit time)
BR_K = [2, 3, 4, 6, 8, 12, 16, 32]
JAL_K = [2, 3, 4, 8, 16, 32, 64, 128]
CBR_K = [2, 3, 4, 5, 6, 8, 12, 16]
UIMM5 = [0, 1, 2, 4, 8, 16, 31, 7]                         # CSR*I; 8 = mstatus.MIE
C_IMM6 = [0, 1, -1, 5, 31, -32, 15, -16]
C_SHAMT = [1, 2, 4, 7, 8, 16, 24, 31]
C_LSW_OFF = [0, 4, 8, 12, 16, 32, 64, 124]                 # C.LW/C.SW uimm (x4, <=124)
C_LSWSP_OFF = [0, 4, 8, 12, 16, 64, 128, 252]              # C.LWSP/C.SWSP uimm
C_ADDI4SPN_IMM = [4, 8, 16, 32, 64, 256, 512, 1020]
C_ADDI16SP_IMM = [16, 32, -16, 48, -32, 256, -512, 496]
C_LUI_IMM = [1, 2, 0x1F, -1, -32, 0x10, 7, -16]           # nzimm[17:12]

# CSR selected by rs2 (32 entries). Order matters only for the agent.
CSRS = [
    0x300,  # mstatus
    0x301,  # misa
    0x304,  # mie
    0x305,  # mtvec          (read-only for the agent, see CSR_READ_ONLY)
    0x320,  # mcountinhibit
    0x323,  # mhpmevent3
    0x32C,  # mhpmevent12
    0x340,  # mscratch
    0x341,  # mepc
    0x342,  # mcause
    0x343,  # mtval
    0x344,  # mip
    0x7A0,  # tselect
    0x7A1,  # tdata1
    0x7A2,  # tdata2         (shares cellift_ibex_csr module with dcsr/dpc/dscratch0)
    0x7A3,  # tdata3
    0x7A8,  # mcontext
    0x7AA,  # scontext
    0x7B0,  # dcsr           (debug-mode only: illegal in M-mode)
    0x7B1,  # dpc            (debug-mode only)
    0x7B2,  # dscratch0      (debug-mode only)
    0x7C0,  # cpuctrl
    0x7C1,  # secureseed
    0xB00,  # mcycle
    0xB02,  # minstret
    0xB03,  # mhpmcounter3
    0xB0C,  # mhpmcounter12
    0xB80,  # mcycleh
    0xB82,  # minstreth
    0xB83,  # mhpmcounter3h
    0xF14,  # mhartid        (read-only CSR: writes -> illegal instruction)
    0xC00,  # cycle          (user counter; illegal/legal decode path)
]
assert len(CSRS) == 32
CSR_READ_ONLY = {0x305}   # agent writes are turned into reads

ILLEGAL_32 = [0xFFFFFFFF, 0x0000000B, 0x40007033, 0x02000053, 0x8000_0073, 0x0000_500B]
ILLEGAL_16 = [0x0000, 0x6000]   # all-zero (c.unimp), C.FLW (no F ext)


def _imm(bucket_list, b):
    return bucket_list[b % len(bucket_list)]


# ---------------------------------------------------------------------------
# 32-bit formats
# ---------------------------------------------------------------------------
def r_type(f7, rs2, rs1, f3, rd, opc=0x33):
    return ((f7 & 0x7F) << 25) | ((rs2 & 31) << 20) | ((rs1 & 31) << 15) | ((f3 & 7) << 12) | ((rd & 31) << 7) | opc


def i_type(imm, rs1, f3, rd, opc):
    return ((imm & 0xFFF) << 20) | ((rs1 & 31) << 15) | ((f3 & 7) << 12) | ((rd & 31) << 7) | opc


def s_type(imm, rs2, rs1, f3, opc=0x23):
    imm &= 0xFFF
    return ((imm >> 5) << 25) | ((rs2 & 31) << 20) | ((rs1 & 31) << 15) | ((f3 & 7) << 12) | ((imm & 31) << 7) | opc


def b_type(off, rs2, rs1, f3):
    off &= 0x1FFF
    return (((off >> 12) & 1) << 31) | (((off >> 5) & 0x3F) << 25) | ((rs2 & 31) << 20) | ((rs1 & 31) << 15) \
        | ((f3 & 7) << 12) | (((off >> 1) & 0xF) << 8) | (((off >> 11) & 1) << 7) | 0x63


def j_type(off, rd):
    off &= 0x1FFFFF
    return (((off >> 20) & 1) << 31) | (((off >> 1) & 0x3FF) << 21) | (((off >> 11) & 1) << 20) \
        | (((off >> 12) & 0xFF) << 12) | ((rd & 31) << 7) | 0x6F


def u_type(imm20, rd, opc):
    return ((imm20 & 0xFFFFF) << 12) | ((rd & 31) << 7) | opc


def csr_type(csr, rs1_or_uimm, f3, rd):
    return ((csr & 0xFFF) << 20) | ((rs1_or_uimm & 31) << 15) | ((f3 & 7) << 12) | ((rd & 31) << 7) | 0x73


# ---------------------------------------------------------------------------
# 16-bit formats
# ---------------------------------------------------------------------------
def _cj_bits(off):
    off &= 0xFFE
    b = lambda i: (off >> i) & 1  # noqa: E731
    return (b(11) << 12) | (b(4) << 11) | (b(9) << 10) | (b(8) << 9) | (b(10) << 8) | (b(6) << 7) \
        | (b(7) << 6) | (b(3) << 5) | (b(2) << 4) | (b(1) << 3) | (b(5) << 2)


def c_j(off, f3):
    return (f3 << 13) | _cj_bits(off) | 0b01


def c_b(off, rs1p, f3):
    off &= 0x1FE
    b = lambda i: (off >> i) & 1  # noqa: E731
    return (f3 << 13) | (b(8) << 12) | (b(4) << 11) | (b(3) << 10) | ((rs1p & 7) << 7) | (b(7) << 6) \
        | (b(6) << 5) | (b(2) << 4) | (b(1) << 3) | (b(5) << 2) | 0b01


def c_ci(f3, imm6, rd, quad):
    imm6 &= 0x3F
    return (f3 << 13) | (((imm6 >> 5) & 1) << 12) | ((rd & 31) << 7) | ((imm6 & 31) << 2) | quad


def c_alu_imm(f2, imm6, rdp):     # C.SRLI / C.SRAI / C.ANDI  (quadrant 1, funct3 100)
    imm6 &= 0x3F
    return (0b100 << 13) | (((imm6 >> 5) & 1) << 12) | ((f2 & 3) << 10) | ((rdp & 7) << 7) | ((imm6 & 31) << 2) | 0b01


def c_alu_rr(f2b, rdp, rs2p):     # C.SUB / C.XOR / C.OR / C.AND
    return (0b100011 << 10) | ((rdp & 7) << 7) | ((f2b & 3) << 5) | ((rs2p & 7) << 2) | 0b01


def c_lw_sw(f3, uimm, rs1p, rp):
    return (f3 << 13) | (((uimm >> 3) & 7) << 10) | ((rs1p & 7) << 7) | (((uimm >> 2) & 1) << 6) \
        | (((uimm >> 6) & 1) << 5) | ((rp & 7) << 2) | 0b00


def c_addi4spn(nzuimm, rdp):
    u = nzuimm & 0x3FC
    return (((u >> 4) & 3) << 11) | (((u >> 6) & 0xF) << 7) | (((u >> 2) & 1) << 6) | (((u >> 3) & 1) << 5) \
        | ((rdp & 7) << 2) | 0b00


def c_addi16sp(nzimm):
    n = nzimm & 0x3FF
    return (0b011 << 13) | (((n >> 9) & 1) << 12) | (2 << 7) | (((n >> 4) & 1) << 6) | (((n >> 6) & 1) << 5) \
        | (((n >> 7) & 3) << 3) | (((n >> 5) & 1) << 2) | 0b01


def c_lwsp(uimm, rd):
    return (0b010 << 13) | (((uimm >> 5) & 1) << 12) | ((rd & 31) << 7) | (((uimm >> 2) & 7) << 4) \
        | (((uimm >> 6) & 3) << 2) | 0b10


def c_swsp(uimm, rs2):
    return (0b110 << 13) | (((uimm >> 2) & 0xF) << 9) | (((uimm >> 6) & 3) << 7) | ((rs2 & 31) << 2) | 0b10


# ---------------------------------------------------------------------------
# Per-op encoding. Returns (size_bytes, encoder(pc, target_pc_of_k) -> int, k)
# k = forward distance in instructions for branch-type ops, else None.
# ---------------------------------------------------------------------------
_R = {Op.ADD: (0, 0), Op.SUB: (0x20, 0), Op.SLL: (0, 1), Op.SLT: (0, 2), Op.SLTU: (0, 3),
      Op.XOR: (0, 4), Op.SRL: (0, 5), Op.SRA: (0x20, 5), Op.OR: (0, 6), Op.AND: (0, 7),
      Op.MUL: (1, 0), Op.MULH: (1, 1), Op.MULHSU: (1, 2), Op.MULHU: (1, 3),
      Op.DIV: (1, 4), Op.DIVU: (1, 5), Op.REM: (1, 6), Op.REMU: (1, 7)}
_I = {Op.ADDI: 0, Op.SLTI: 2, Op.SLTIU: 3, Op.XORI: 4, Op.ORI: 6, Op.ANDI: 7}
_LD = {Op.LB: 0, Op.LH: 1, Op.LW: 2, Op.LBU: 4, Op.LHU: 5}
_ST = {Op.SB: 0, Op.SH: 1, Op.SW: 2}
_BR = {Op.BEQ: 0, Op.BNE: 1, Op.BLT: 4, Op.BGE: 5, Op.BLTU: 6, Op.BGEU: 7}
_CSR = {Op.CSRRW: 1, Op.CSRRS: 2, Op.CSRRC: 3, Op.CSRRWI: 5, Op.CSRRSI: 6, Op.CSRRCI: 7}
_CRR = {Op.C_SUB: 0, Op.C_XOR: 1, Op.C_OR: 2, Op.C_AND: 3}

RVC_OPS = {o for o in Op if o.name.startswith("C_")}


def _nz(r, avoid=(0,)):
    r &= 31
    while r in avoid:
        r = (r + 1) & 31
    return r


def _isa_indirect(op, rd, rs1, rs2, b):
    """ISA mode: indirect jumps get a computed forward target (k actions ahead), like
    ISS-referenced fuzzers do, so programs cannot loop through wild addresses.
      JALR   -> auipc r,hi ; addi r,r,lo ; jalr rd, off(r)      (off keeps odd values)
      C.JR   -> auipc r,hi ; addi r,r,lo ; c.jr r   ; c.nop
      C.JALR -> auipc r,hi ; addi r,r,lo ; c.jalr r ; c.nop     (ra -> the c.nop)"""
    r = _nz(rs1)
    off = _imm(JALR_OFF, b) if op == Op.JALR else 0
    k = JAL_K[(rs2 if op == Op.JALR else b) & 7]

    def enc(pc, t):
        delta = (t - off) - pc
        hi = ((delta + 0x800) >> 12) & 0xFFFFF
        lo = delta - (((delta + 0x800) >> 12) << 12)
        head = [u_type(hi, r, 0x17), i_type(lo, r, 0, r, 0x13)]
        if op == Op.JALR:
            return head + [i_type(off, r, 0, rd, 0x67)]
        cj = ((0b1000 if op == Op.C_JR else 0b1001) << 12) | (r << 7) | 0b10
        return head + [cj | (0x0001 << 16)]
    return 12, k, enc


def plan(action, isa=False):
    """Return (size, k, enc) for one action; enc(pc, target_pc) -> int."""
    op, rd, rs1, rs2, b = (int(x) for x in action)
    op = Op(op)
    if isa and op in (Op.JALR, Op.C_JR, Op.C_JALR):
        return _isa_indirect(op, rd, rs1, rs2, b)

    if op in _R:
        f7, f3 = _R[op]
        return 4, None, lambda pc, t: r_type(f7, rs2, rs1, f3, rd)
    if op in _I:
        return 4, None, lambda pc, t: i_type(_imm(I_IMM, b), rs1, _I[op], rd, 0x13)
    if op in (Op.SLLI, Op.SRLI, Op.SRAI):
        sh = _imm(SHAMT, b) | (0x400 if op == Op.SRAI else 0)
        f3 = 1 if op == Op.SLLI else 5
        return 4, None, lambda pc, t: i_type(sh, rs1, f3, rd, 0x13)
    if op in _LD:
        return 4, None, lambda pc, t: i_type(_imm(LS_OFF, b), rs1, _LD[op], rd, 0x03)
    if op in _ST:
        return 4, None, lambda pc, t: s_type(_imm(LS_OFF, b), rs2, rs1, _ST[op])
    if op in _BR:
        return 4, _imm(BR_K, b), lambda pc, t: b_type(t - pc, rs2, rs1, _BR[op])
    if op == Op.JAL:
        return 4, _imm(JAL_K, b), lambda pc, t: j_type(t - pc, rd)
    if op == Op.JALR:
        return 4, None, lambda pc, t: i_type(_imm(JALR_OFF, b), rs1, 0, rd, 0x67)
    if op == Op.LUI:
        return 4, None, lambda pc, t: u_type(_imm(U_IMM, b), rd, 0x37)
    if op == Op.AUIPC:
        return 4, None, lambda pc, t: u_type(_imm(AUIPC_IMM, b), rd, 0x17)
    if op == Op.FENCE:
        return 4, None, lambda pc, t: 0x0FF0000F
    if op == Op.FENCE_I:
        return 4, None, lambda pc, t: 0x0000100F
    if op in _CSR:
        csr = CSRS[rs2 & 31]
        f3 = _CSR[op]
        if f3 >= 5:
            src = _imm(UIMM5, b)
        else:
            src = rs1
        if csr in CSR_READ_ONLY:       # turn any write into a pure read
            f3, src = (6 if f3 >= 5 else 2), 0
        return 4, None, lambda pc, t: csr_type(csr, src, f3, rd)
    if op == Op.ECALL:
        return 4, None, lambda pc, t: 0x00000073
    if op == Op.EBREAK:
        return 4, None, lambda pc, t: 0x00100073
    if op == Op.MRET:
        # macro: auipc r,0 ; addi r,r,16 ; csrw mepc,r ; mret  -> returns to the
        # next instruction (a bare MRET jumps to a stale mepc and loops/escapes)
        r = _nz(rd)
        return 16, None, lambda pc, t: [u_type(0, r, 0x17), i_type(16, r, 0, r, 0x13),
                                        csr_type(0x341, r, 1, 0), 0x30200073]
    if op == Op.WFI:
        return 4, None, lambda pc, t: 0x10500073
    if op == Op.DRET:
        return 4, None, lambda pc, t: 0x7B200073

    # ---- RVC ----
    p = lambda r: r & 7  # noqa: E731   x8..x15 selector
    if op == Op.C_ADDI4SPN:
        return 2, None, lambda pc, t: c_addi4spn(_imm(C_ADDI4SPN_IMM, b), p(rd))
    if op == Op.C_LW:
        return 2, None, lambda pc, t: c_lw_sw(0b010, _imm(C_LSW_OFF, b), p(rs1), p(rd))
    if op == Op.C_SW:
        return 2, None, lambda pc, t: c_lw_sw(0b110, _imm(C_LSW_OFF, b), p(rs1), p(rs2))
    if op == Op.C_ADDI:
        return 2, None, lambda pc, t: c_ci(0b000, _imm(C_IMM6, b), _nz(rd), 0b01)
    if op == Op.C_JAL:
        return 2, _imm(JAL_K, b), lambda pc, t: c_j(t - pc, 0b001)
    if op == Op.C_LI:
        return 2, None, lambda pc, t: c_ci(0b010, _imm(C_IMM6, b), _nz(rd), 0b01)
    if op == Op.C_ADDI16SP:
        return 2, None, lambda pc, t: c_addi16sp(_imm(C_ADDI16SP_IMM, b))
    if op == Op.C_LUI:
        return 2, None, lambda pc, t: c_ci(0b011, _imm(C_LUI_IMM, b), _nz(rd, (0, 2)), 0b01)
    if op == Op.C_SRLI:
        return 2, None, lambda pc, t: c_alu_imm(0, _imm(C_SHAMT, b), p(rd))
    if op == Op.C_SRAI:
        return 2, None, lambda pc, t: c_alu_imm(1, _imm(C_SHAMT, b), p(rd))
    if op == Op.C_ANDI:
        return 2, None, lambda pc, t: c_alu_imm(2, _imm(C_IMM6, b), p(rd))
    if op in _CRR:
        return 2, None, lambda pc, t: c_alu_rr(_CRR[op], p(rd), p(rs2))
    if op == Op.C_J:
        return 2, _imm(JAL_K, b), lambda pc, t: c_j(t - pc, 0b101)
    if op == Op.C_BEQZ:
        return 2, _imm(CBR_K, b), lambda pc, t: c_b(t - pc, p(rs1), 0b110)
    if op == Op.C_BNEZ:
        return 2, _imm(CBR_K, b), lambda pc, t: c_b(t - pc, p(rs1), 0b111)
    if op == Op.C_SLLI:
        return 2, None, lambda pc, t: c_ci(0b000, _imm(C_SHAMT, b), _nz(rd), 0b10)
    if op == Op.C_LWSP:
        return 2, None, lambda pc, t: c_lwsp(_imm(C_LSWSP_OFF, b), _nz(rd))
    if op == Op.C_JR:
        return 2, None, lambda pc, t: (0b1000 << 12) | (_nz(rs1) << 7) | 0b10
    if op == Op.C_MV:
        return 2, None, lambda pc, t: (0b1000 << 12) | (_nz(rd) << 7) | (_nz(rs2) << 2) | 0b10
    if op == Op.C_EBREAK:
        return 2, None, lambda pc, t: 0x9002
    if op == Op.C_JALR:
        return 2, None, lambda pc, t: (0b1001 << 12) | (_nz(rs1) << 7) | 0b10
    if op == Op.C_ADD:
        return 2, None, lambda pc, t: (0b1001 << 12) | (_nz(rd) << 7) | (_nz(rs2) << 2) | 0b10
    if op == Op.C_SWSP:
        return 2, None, lambda pc, t: c_swsp(_imm(C_LSWSP_OFF, b), rs2)

    # ---- harness-level stimulus ----
    if op == Op.ILLEGAL:
        if b % 8 < len(ILLEGAL_16):
            w16 = ILLEGAL_16[b % 8]
            return 2, None, lambda pc, t: w16
        w32 = ILLEGAL_32[(b % 8) - len(ILLEGAL_16)]
        return 4, None, lambda pc, t: w32
    if op == Op.IRQ:
        off = [MMIO_IRQ_SW, MMIO_IRQ_TIMER, MMIO_IRQ_EXT, MMIO_IRQ_FAST, MMIO_IRQ_NMI,
               MMIO_IRQ_TIMER, MMIO_IRQ_EXT, MMIO_IRQ_FAST][b % 8]
        return 4, None, lambda pc, t: s_type(off - 0x100, rs2, 0, 2)
    if op == Op.DEBUG_REQ:
        return 4, None, lambda pc, t: s_type(MMIO_DEBUG - 0x100, rs2, 0, 2)
    if op == Op.BUS_ERR:
        kind = b % 3
        off = -0x800 + 4 * (rs1 & 7) + (b // 3)   # (b//3) in {0,1,2}: some misaligned
        if kind == 0:   # load access fault
            return 4, None, lambda pc, t: i_type(off, 0, 2, rd, 0x03)
        if kind == 1:   # store access fault
            return 4, None, lambda pc, t: s_type(off, rs2, 0, 2)
        # instruction access fault: jalr ra, -2048(x0); handler resumes at ra
        return 4, None, lambda pc, t: i_type(-0x800, 0, 0, 1, 0x67)
    raise ValueError(op)


_FWD_LIMIT = {**{o: 0xFFE for o in _BR}, Op.C_BEQZ: 0xFE, Op.C_BNEZ: 0xFE, Op.C_J: 0x7FE, Op.C_JAL: 0x7FE}


def emit(actions, base_pc, isa=False):
    """Two-pass emission into a halfword stream.

    Returns (halfwords, end_offset_bytes). Branch-type ops jump k actions
    forward; targets past the last action resolve to the end of the program
    (the harness places the epilogue there).
    """
    plans = [plan(a, isa) for a in actions]
    offs = []
    o = 0
    for size, _, _ in plans:
        offs.append(o)
        o += size
    end = o
    hws: list[int] = []
    for i, (size, k, enc) in enumerate(plans):
        pc = base_pc + offs[i]
        if k is not None:
            j = i + k
            tgt = base_pc + (offs[j] if j < len(offs) else end)
            # clamp to the encodable forward range of this format
            lim = _FWD_LIMIT.get(Op(int(actions[i][0])), 0xFFFFE)
            while tgt - pc > lim:
                j -= 1
                tgt = base_pc + offs[j]
        else:
            tgt = pc
        w = enc(pc, tgt)
        if size == 2:
            hws.append(w & 0xFFFF)
        else:
            for x in (w if isinstance(w, list) else [w]):
                hws.append(x & 0xFFFF)
                hws.append((x >> 16) & 0xFFFF)
    return hws, end


# ---------------------------------------------------------------- ISA-level mode
# What an ISS-referenced fuzzer could also check: no asynchronous events and no
# timing-dependent CSR values. Same action space, so any policy can be evaluated.
TIMING_CSRS = {0xB00, 0xB02, 0xB03, 0xB0C, 0xB80, 0xB82, 0xB83, 0xC00}   # cycle/instret/hpm counters
ASYNC_OPS = {Op.IRQ, Op.DEBUG_REQ, Op.WFI}                                 # need an external event / timing
_SAFE_CSR_IDX = CSRS.index(0x340)                                          # mscratch


# CSRs whose behaviour the RISC-V spec fixes, so Spike and the Encarsia Ibex agree
# (FLAT_MEM / Spike-judged mode). Everything else is implementation-defined (misa is
# writable in Spike but fixed in Ibex, mcause is WLRL, mhpmevent/mcountinhibit/trigger/
# cpuctrl/secureseed are Ibex-specific) and is remapped to mscratch.
SPIKE_CSRS = {0x300, 0x304, 0x305, 0x340, 0x341, 0x343, 0x344, 0x7B0, 0x7B1, 0x7B2, 0xF14}


def isa_filter(actions, spike=False):
    """Map an action list to its ISA-level variant: async ops -> NOP (addi x0,x0,0),
    CSR accesses to timing counters -> mscratch (spike=True: every CSR outside
    SPIKE_CSRS -> mscratch). Keeps the program layout stable."""
    out = []
    for a in actions:
        op, rd, rs1, rs2, b = (int(x) for x in a)
        if Op(op) in ASYNC_OPS:
            out.append((int(Op.ADDI), 0, 0, 0, 0))
            continue
        if Op(op) in _CSR and (CSRS[rs2 & 31] in TIMING_CSRS or
                               (spike and CSRS[rs2 & 31] not in SPIKE_CSRS)):
            rs2 = _SAFE_CSR_IDX
        out.append((op, rd, rs1, rs2, b))
    return out


def boundaries(actions, base_pc, isa=False):
    """Start address of every action (for resume-point selection)."""
    out, o = [], 0
    for a in actions:
        out.append(base_pc + o)
        o += plan(a, isa)[0]
    return out, base_pc + o


def halfwords_to_words(hws):
    if len(hws) % 2:
        hws = hws + [0x0001]   # pad with C.NOP
    return [hws[i] | (hws[i + 1] << 16) for i in range(0, len(hws), 2)]


def op_name(i: int) -> str:
    return Op(i).name


def _self_test():
    import random
    rng = random.Random(0)
    for op in Op:
        for b in range(IMM_BUCKETS):
            size, k, enc = plan((op, 5, 9, 10, b))
            w = enc(0x100080, 0x100080 + 16)
            if isinstance(w, list):
                assert size == 4 * len(w) and all((x & 3) == 3 for x in w), (op, w)
                continue
            assert 0 <= w < (1 << (8 * size)), (op, b, hex(w))
            if size == 2:
                assert (w & 3) != 3, (op, hex(w))
            else:
                assert (w & 3) == 3, (op, hex(w))
    acts = [(rng.randrange(N_OPS), rng.randrange(32), rng.randrange(32), rng.randrange(32),
             rng.randrange(IMM_BUCKETS)) for _ in range(2000)]
    hws, end = emit(acts, 0x100100)
    words = halfwords_to_words(hws)
    print(f"[OK] codec_enc2: N_OPS={N_OPS}, 2000 random actions -> {len(words)} words ({end} bytes)")
    # spot checks against known encodings
    assert plan((Op.C_EBREAK, 0, 0, 0, 0))[2](0, 0) == 0x9002
    assert plan((Op.MRET, 0, 0, 0, 0))[2](0, 0)[-1] == 0x30200073
    assert plan((Op.ADDI, 1, 0, 0, 1))[2](0, 0) == 0x00100093           # addi x1, x0, 1
    assert plan((Op.JAL, 1, 0, 0, 0))[2](0, 8) == 0x008000EF            # jal x1, +8
    assert plan((Op.BEQ, 0, 1, 2, 0))[2](0, 8) == 0x00208463            # beq x1, x2, +8
    assert plan((Op.C_J, 0, 0, 0, 0))[2](0, 4) == 0xA011                # c.j +4
    assert plan((Op.C_LI, 10, 0, 0, 1))[2](0, 0) == 0x4505              # c.li a0, 1
    assert plan((Op.C_ADDI4SPN, 8, 0, 0, 0))[2](0, 0) == 0x0040         # c.addi4spn s0, sp, 4
    assert plan((Op.C_LW, 9, 10, 0, 1))[2](0, 0) == 0x4144              # c.lw s1, 4(a0)
    assert plan((Op.C_SWSP, 0, 0, 10, 1))[2](0, 0) == 0xC22A            # c.swsp a0, 4(sp)
    assert plan((Op.C_LWSP, 10, 0, 0, 1))[2](0, 0) == 0x4512            # c.lwsp a0, 4(sp)
    assert plan((Op.C_ADDI16SP, 0, 0, 0, 0))[2](0, 0) == 0x6141         # c.addi16sp sp, 16
    assert plan((Op.C_BEQZ, 0, 8, 0, 0))[2](0, 8) == 0xC401             # c.beqz s0, +8
    print("[OK] spot-check encodings")


if __name__ == "__main__":
    _self_test()
