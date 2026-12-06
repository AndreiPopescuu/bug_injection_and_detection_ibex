"""harness_v2 — trap-safe execution environment for the Encarsia Ibex.

Shared by the differential campaign and RL training. The goal is that NO
instruction can stop the core from making progress, so the action space can
contain the full privileged ISA (ECALL/EBREAK/MRET/WFI/DRET/illegal/...):

Memory map
----------
0x00000000..         data (unified: data reads that miss fall back to code)
0x00100080           PROLOGUE: mtvec := 0x00200001 (vectored), mie := all,
                     diverse register values (incl. code/data pointers)
agent_base           agent program (halfword stream from codec_enc2)
end_base             EPILOGUE: dump x1..x31 + key CSRs to memory, then `j .`
0x00200000           trap vector table (vectored mode) + handlers
0x1A110800           debug ROM (DmHaltAddr) / 0x1A110808 (DmExceptionAddr)
0xFFFFF800..EFF      bus-error region: data -> data_err_i, fetch -> instr_err_i
0xFFFFFF00..F1F      MMIO stimulus: writes raise irq_* / debug_req / clear
0xFFFFFFF4..FFC      trap-handler register save slots

Trap handler (exceptions): saves x30/x31, mcause==1 (instr access fault)
  -> mepc := ra, else mepc += length of the faulting instruction (2 or 4,
  read back through the unified memory), forces mstatus.MPP := M, MRET.
Interrupt / NMI handler: clears all MMIO-raised lines, MPP := M, MRET.
Debug ROM: saves x31 in dscratch0, clears debug_req, reads dcsr/dpc, arms
  trigger 0 at dpc+0x100 (execute match), uses dscratch1, DRET.
WFI waker: if core_busy_o stays low for WFI_WAKE cycles -> raise NMI.
PC aliasing: fetches from unmapped addresses return the agent program word
  at agent_base + ((addr - agent_base) mod agent_span), so wild JALR/MRET
  targets keep executing real code instead of an endless NOP slide.
Bus timing: BUS_SEED (env) enables random grant stalls and 1..3-cycle
  response latency with up to 2 outstanding requests (same seed for golden
  and bug -> differences come only from the DUT).
"""
from __future__ import annotations

import os
import random
from collections import deque

import codec_enc2 as C

BOOT = 0x00100080
TRAP_BASE = 0x00200000
DM_HALT = 0x1A110800
DM_EXC = 0x1A110808
ERR_LO, ERR_HI = C.BUS_ERR_BASE, C.MMIO_BASE
MMIO_LO, MMIO_HI = C.MMIO_BASE, C.MMIO_BASE + 0x20
CLEAR_OFF = C.MMIO_CLEAR - 0x100          # x0-relative offset of the clear register
WD_SLOT_OFF = -16                         # 0xFFFFFFF0: watchdog resume address
WD_SLOT = 0xFFFFFFF0

# CSR numbers
MSTATUS, MIE, MTVEC, MSCRATCH, MEPC, MCAUSE, MTVAL, MIP = 0x300, 0x304, 0x305, 0x340, 0x341, 0x342, 0x343, 0x344
TDATA1, TDATA2, DCSR, DPC, DSCRATCH0, DSCRATCH1 = 0x7A1, 0x7A2, 0x7B0, 0x7B1, 0x7B2, 0x7B3
CPUCTRL, MCOUNTINHIBIT, MINSTRET, MHPMCOUNTER3 = 0x7C0, 0x320, 0xB02, 0xB03

# ---------------------------------------------------------------------------
# tiny assembler (32-bit only)
# ---------------------------------------------------------------------------
addi = lambda rd, rs1, imm: C.i_type(imm, rs1, 0, rd, 0x13)            # noqa: E731
andi = lambda rd, rs1, imm: C.i_type(imm, rs1, 7, rd, 0x13)            # noqa: E731
lui = lambda rd, imm20: C.u_type(imm20, rd, 0x37)                       # noqa: E731
sw = lambda rs2, off, rs1: C.s_type(off, rs2, rs1, 2)                   # noqa: E731
lw = lambda rd, off, rs1: C.i_type(off, rs1, 2, rd, 0x03)               # noqa: E731
lhu = lambda rd, off, rs1: C.i_type(off, rs1, 5, rd, 0x03)              # noqa: E731
csrrw = lambda rd, csr, rs1: C.csr_type(csr, rs1, 1, rd)                # noqa: E731
csrrs = lambda rd, csr, rs1: C.csr_type(csr, rs1, 2, rd)                # noqa: E731
csrrwi = lambda rd, csr, u: C.csr_type(csr, u, 5, rd)                   # noqa: E731
jal = lambda rd, off: C.j_type(off, rd)                                 # noqa: E731
bne = lambda rs1, rs2, off: C.b_type(off, rs2, rs1, 1)                  # noqa: E731
MRET, DRET, NOP = 0x30200073, 0x7B200073, 0x00000013


def li(rd, val):
    val &= 0xFFFFFFFF
    lo = val & 0xFFF
    if lo >= 0x800:
        lo -= 0x1000
    hi = ((val - lo) >> 12) & 0xFFFFF
    out = []
    if hi:
        out.append(lui(rd, hi))
        if lo:
            out.append(addi(rd, rd, lo))
    else:
        out.append(addi(rd, 0, lo))
    return out


def _mpp_m_and_mret(save_regs):
    """Force mstatus.MPP=M, restore saved regs, MRET."""
    seq = [lui(31, 0x2), addi(31, 31, -0x800), csrrs(0, MSTATUS, 31)]   # 0x1800
    for reg, off in save_regs:
        seq.append(lw(reg, off, 0))
    seq.append(MRET)
    return seq


def build_trap_handler():
    words = {}
    exc_entry = TRAP_BASE + 0x80
    irq_entry = None
    # exception handler at +0x80
    exc = [
        sw(31, -4, 0), sw(30, -8, 0),
        csrrs(31, MCAUSE, 0),
        addi(30, 0, 1),
        None,                              # bne x31, x30, L_notif
        csrrw(0, MEPC, 1),                 # instr access fault: resume at ra
        None,                              # jal x0, L_common
        # L_notif:
        csrrs(31, MEPC, 0),
        lhu(30, 0, 31),
        andi(30, 30, 3),
        addi(31, 31, 2),
        addi(30, 30, -3),
        None,                              # bne x30, x0, L_set
        addi(31, 31, 2),
        # L_set:
        csrrw(0, MEPC, 31),
        # L_common:
    ]
    i_notif, i_set, i_common = 7, 14, 15
    exc[4] = bne(31, 30, (i_notif - 4) * 4)
    exc[6] = jal(0, (i_common - 6) * 4)
    exc[12] = bne(30, 0, (i_set - 12) * 4)
    exc += _mpp_m_and_mret([(30, -8), (31, -4)])
    irq_entry = exc_entry + 4 * len(exc)
    irq = [sw(31, -12, 0), sw(0, CLEAR_OFF, 0)] + _mpp_m_and_mret([(31, -12)])
    # NMI (WFI waker + progress watchdog): if the harness left a resume
    # address in WD_SLOT, continue there (breaks infinite loops)
    nmi_entry = irq_entry + 4 * len(irq)
    nmi = [sw(31, -20, 0), sw(0, CLEAR_OFF, 0),
           lw(31, WD_SLOT_OFF, 0),
           C.b_type(12, 0, 31, 0),            # beq x31, x0, +12
           csrrw(0, MEPC, 31),
           sw(0, WD_SLOT_OFF, 0)] + _mpp_m_and_mret([(31, -20)])
    # vector table: slot 0 = exceptions, 1..30 = interrupts, 31 = NMI
    words[TRAP_BASE] = jal(0, exc_entry - TRAP_BASE)
    for slot in range(1, 32):
        a = TRAP_BASE + 4 * slot
        words[a] = jal(0, (nmi_entry if slot == 31 else irq_entry) - a)
    for k, w in enumerate(exc + irq + nmi):
        words[exc_entry + 4 * k] = w
    return words


def build_debug_rom():
    body = DM_HALT + 0x10
    rom = {
        DM_HALT: jal(0, body - DM_HALT),
        DM_HALT + 4: NOP,
        DM_EXC: csrrs(31, DSCRATCH0, 0),
        DM_EXC + 4: DRET,
    }
    seq = [
        csrrw(0, DSCRATCH0, 31),
        sw(0, CLEAR_OFF, 0),               # drop debug_req
        csrrs(31, DCSR, 0),
        csrrs(31, DPC, 0),
        addi(31, 31, 0x100),
        csrrw(0, TDATA2, 31),              # trigger 0 address
        csrrwi(0, TDATA1, 4),              # execute match -> re-enter debug
        csrrw(31, DSCRATCH1, 31),
        csrrs(31, DSCRATCH0, 0),
        DRET,
    ]
    for k, w in enumerate(seq):
        rom[body + 4 * k] = w
    return rom


def build_prologue(agent_base_guess):
    p = []
    p += li(10, TRAP_BASE | 1) + [csrrw(0, MTVEC, 10)]
    p += [addi(10, 0, -1), csrrw(0, MIE, 10)]
    init = {
        1: agent_base_guess + 0x40, 2: 0x00010000, 3: 0xFFFFFFFF, 4: 0x7FFFFFFF,
        5: agent_base_guess + 0x100, 6: 0x80000000, 7: 0x55555555, 8: 0x00010100,
        9: 0x00010200, 10: 0xAAAAAAAA, 11: 0x12345678, 12: 0xFEDCBA98, 13: 1, 14: 2,
        15: 0x00010004, 16: 0xFFFFFFFE, 17: 3, 18: 0x0000FFFF, 19: 0xFFFF0000,
        20: 0x00010000, 21: 7, 22: 0x80, 23: 0x800,
    }
    for r in range(24, 32):
        init[r] = r
    for r in sorted(init):
        p += li(r, init[r])
    return p


EPILOGUE_CSRS = [MSTATUS, MIE, MEPC, MCAUSE, MTVAL, MSCRATCH, MIP, MINSTRET, TDATA1, TDATA2,
                 CPUCTRL, MCOUNTINHIBIT, MHPMCOUNTER3]


def isa_mode() -> bool:
    """ISA_MODE=1: ISS-equivalent run (no async events, no bus jitter, no timing
    watchdog, address-only memory aliasing, no timing CSRs in the signature)."""
    return os.environ.get("ISA_MODE", "") == "1"


def flat_mode() -> bool:
    """FLAT_MEM=1 (implies ISA_MODE): memory an ISS (Spike) models exactly. Code pages
    are read-only (store -> access fault), everything else is plain zero-initialised
    unified RAM (fetch sees stores), the bus-error/MMIO window and the Spike boot-ROM /
    CLINT windows fault. No PC/address aliasing. Signature = x1..x31 only (Cascade)."""
    return os.environ.get("FLAT_MEM", "") == "1"


PAGE = 0x1000
TOHOST = 0x5A5A0000                     # Spike HTIF mailbox (RAM, used only by the Spike image)
SPIKE_HOLES = ((0x00001000, 0x00002000),   # Spike boot ROM
               (0x02000000, 0x03000000))   # Spike CLINT


PREBOOT = BOOT & ~(PAGE - 1)            # 0x100000: free ROM words before the prologue


def build_preboot():
    """Flat mode, executed only by Spike (RTL resets straight to BOOT), but present in
    both images so data reads of these words agree. The Encarsia Ibex has PMPEnable=0
    (U-mode may access everything); Spike has PMP and denies U-mode without an entry,
    so one NAPOT RWX entry over the whole space reproduces 'no PMP'. Clobbers x5 only,
    which the prologue re-initialises."""
    return [addi(5, 0, -1), csrrw(0, 0x3B0, 5),        # pmpaddr0 = all ones
            addi(5, 0, 0x1F), csrrw(0, 0x3A0, 5),      # pmpcfg0 = NAPOT | RWX
            jal(0, BOOT - (PREBOOT + 16))]


def build_epilogue(isa: bool = False, flat: bool = False):
    e = [sw(r, 4 * r, 0) for r in range(1, 32)]
    if flat:
        # tohost := 1 stops Spike (HTIF); on RTL it is a harmless RAM store
        return e + [lui(1, TOHOST >> 12), addi(2, 0, 1), sw(2, 0, 1), jal(0, 0)]
    csrs = [c for c in EPILOGUE_CSRS if not (isa and c in C.TIMING_CSRS)]
    for k, csr in enumerate(csrs):
        e += [csrrs(1, csr, 0), sw(1, 0x100 + 4 * k, 0)]
    e.append(jal(0, 0))                    # j .   (end marker)
    return e


def flat_signature(trace):
    """x1..x31 as dumped by the flat epilogue: final value stored at 4*r (r=1..31).
    None if the program did not reach the end."""
    if not trace or not trace.get("end_reached"):
        return None
    sig = {}
    for e in trace["data_trace"]:
        a, we, be, wd = e[1], e[2], e[3], e[4]
        if we and be == 0xF and 4 <= a < 128 and a % 4 == 0:
            sig[a] = wd
    return [sig.get(4 * r) for r in range(1, 32)]


class Image:
    """Full instruction memory image for one test (stateful: tracks progress
    through the agent program and relocates wild PCs to the resume point)."""

    WILD_WINDOW = 0x1000

    def __init__(self, agent_words: list[int], bounds: list[int] | None = None, isa: bool | None = None):
        self.flat = flat_mode()
        self.isa = True if self.flat else (isa_mode() if isa is None else isa)
        self.dmem: dict[int, int] | None = None     # flat mode: unified RAM, set by run_image
        # prologue length depends only on constants -> compute with a guess, then fix
        guess = BOOT + 4 * 80
        pro = build_prologue(guess)
        self.agent_base = BOOT + 4 * len(pro)
        pro = build_prologue(self.agent_base)
        assert BOOT + 4 * len(pro) == self.agent_base
        self.mem: dict[int, int] = {}
        for k, w in enumerate(pro):
            self.mem[BOOT + 4 * k] = w
        for k, w in enumerate(agent_words):
            self.mem[self.agent_base + 4 * k] = w
        self.end_base = self.agent_base + 4 * len(agent_words)
        epi = build_epilogue(self.isa, self.flat)
        for k, w in enumerate(epi):
            self.mem[self.end_base + 4 * k] = w
        self.end_loop = self.end_base + 4 * (len(epi) - 1)
        self.mem.update(build_trap_handler())
        self.mem.update(build_debug_rom())
        if self.flat:
            for k, w in enumerate(build_preboot()):
                self.mem[PREBOOT + 4 * k] = w
        # read-only code pages (flat mode)
        lo = BOOT & ~(PAGE - 1)
        hi = (self.end_loop + 4 + PAGE - 1) & ~(PAGE - 1)
        self.rom = [(lo, hi), (TRAP_BASE, TRAP_BASE + PAGE), (DM_HALT & ~(PAGE - 1), (DM_HALT & ~(PAGE - 1)) + PAGE)]
        self.n_words = len(pro) + len(agent_words) + len(epi)
        # word-aligned instruction starts usable as resume points
        if bounds is None:
            bounds = [self.agent_base + 4 * k for k in range(len(agent_words))]
        self.resume_pts = sorted({b for b in bounds if b % 4 == 0} | {self.end_base})
        self.progress = self.agent_base - 4   # highest agent address fetched
        self.wild_off = None
        self.wmin = self.wmax = 0
        self.relocations = 0

    def resume_point(self) -> int:
        import bisect
        i = bisect.bisect_right(self.resume_pts, self.progress)
        return self.resume_pts[min(i, len(self.resume_pts) - 1)]

    def _note(self, a: int):
        if self.agent_base <= a < self.end_base and a > self.progress:
            self.progress = a

    def _wild_map(self, a: int, update: bool):
        if self.isa:
            # memory is a pure function of the address (mirrored agent program), so an
            # ISS could model it; no dependence on how far the prefetcher has run
            span = (self.end_base - self.agent_base) // 4
            if span == 0:
                return self.end_loop
            if update:
                self.relocations += 1
            return self.agent_base + 4 * ((a >> 2) % span)
        if self.wild_off is not None and self.wmin - self.WILD_WINDOW <= a <= self.wmax + self.WILD_WINDOW:
            m = a + self.wild_off
        elif update:
            self.wild_off = self.resume_point() - a
            self.wmin = self.wmax = a
            self.relocations += 1
            m = a + self.wild_off
        else:
            return None
        if update:
            self.wmin, self.wmax = min(self.wmin, a), max(self.wmax, a)
        r = self.resume_point()
        if not (self.agent_base <= m < self.end_base) and r < self.end_base:
            # mapped outside the agent program (before it, or into the epilogue)
            # while it is not finished: re-anchor here instead of ending the test
            # early (this used to cut ~10% of programs short at 7-25% progress)
            if update:
                self.wild_off = r - a
                self.wmin = self.wmax = a
                self.relocations += 1
            m = r
        elif m < self.agent_base or m > self.end_loop:
            m = self.end_loop
        return m

    def kind(self, a: int) -> str:
        """Flat-mode region of a word address: 'rom' | 'ram' | 'err'."""
        if any(lo <= a < hi for lo, hi in self.rom):
            return "rom"
        if ERR_LO <= a < MMIO_HI or any(lo <= a < hi for lo, hi in SPIKE_HOLES):
            return "err"
        return "ram"

    def canon(self, addr: int) -> int:
        """Address of the image word served for `addr` (no state change)."""
        a = addr & 0xFFFFFFFC
        if a in self.mem:
            return a
        m = self._wild_map(a, update=False)
        return a if m is None else m

    def fetch(self, addr: int):
        """(word, err, canonical_addr) for an instruction fetch."""
        a = addr & 0xFFFFFFFC
        if self.flat:
            k = self.kind(a)
            self._note(a)
            if k == "rom":
                return self.mem.get(a, 0), False, a
            if k == "ram":
                return self.dmem.get(a, 0), False, a
            return 0, True, a
        if a in self.mem:
            self._note(a)
            return self.mem[a], False, a
        if ERR_LO <= a:
            return 0, True, a
        m = self._wild_map(a, update=True)
        self._note(m)
        return self.mem[m], False, m

    def code_word(self, addr: int):
        """Data-side view of code (unified memory), following the wild map."""
        a = addr & 0xFFFFFFFC
        if a in self.mem:
            return self.mem[a]
        m = self._wild_map(a, update=False)
        return None if m is None else self.mem.get(m)


def image_from_actions(actions) -> Image:
    # agent base only depends on the prologue length, which is constant
    probe = Image([])
    if probe.isa:
        actions = C.isa_filter(actions, spike=probe.flat)
    hws, _ = C.emit(actions, probe.agent_base, probe.isa)
    bounds, _ = C.boundaries(actions, probe.agent_base, probe.isa)
    return Image(C.halfwords_to_words(hws), bounds)


# ---------------------------------------------------------------------------
# cocotb side
# ---------------------------------------------------------------------------
try:
    import cocotb
    from cocotb.clock import Clock
    from cocotb.triggers import ClockCycles, ReadWrite, RisingEdge, Timer
except ImportError:  # codec / image building works without cocotb
    cocotb = None


_UNIT_KW = "units" if (cocotb is not None and cocotb.__version__.startswith("1.")) else "unit"


def _clock(sig, period_ns):
    return Clock(sig, period_ns, **{_UNIT_KW: "ns"})


def _timer(ns):
    return Timer(ns, **{_UNIT_KW: "ns"})


class Stimulus:
    """irq / debug lines raised via MMIO, auto-cleared after a timeout."""
    LINES = ("irq_software_i", "irq_timer_i", "irq_external_i", "irq_fast_i", "irq_nm_i", "debug_req_i")
    AUTO_CLEAR = 256

    def __init__(self, dut):
        self.dut = dut
        self.val = {n: 0 for n in self.LINES}
        self.age = {n: 0 for n in self.LINES}
        self.events = []

    def raise_line(self, name, value=1, cycle=0):
        self.val[name] = value
        self.age[name] = 0
        self.events.append((cycle, name, value))

    def clear_all(self):
        for n in self.LINES:
            self.val[n] = 0

    def apply(self):
        for n in self.LINES:
            if self.val[n]:
                self.age[n] += 1
                if self.age[n] > self.AUTO_CLEAR:
                    self.val[n] = 0
            getattr(self.dut, n).value = self.val[n]


class ObiAgent:
    """OBI responder with optional random timing; records a bus trace."""

    def __init__(self, dut, name, image: Image, dmem: dict | None, stim: Stimulus | None, rng):
        self.dut = dut
        self.name = name
        self.image = image
        self.dmem = dmem
        self.stim = stim
        self.rng = rng
        self.req = getattr(dut, f"{name}_req_o")
        self.addr = getattr(dut, f"{name}_addr_o")
        self.gnt = getattr(dut, f"{name}_gnt_i")
        self.rvalid = getattr(dut, f"{name}_rvalid_i")
        self.rdata = getattr(dut, f"{name}_rdata_i")
        self.err = getattr(dut, f"{name}_err_i")
        if name == "data":
            self.we = dut.data_we_o
            self.be = dut.data_be_o
            self.wdata = dut.data_wdata_o
        self.pending = deque()
        self.trace = []
        self.end_hits = 0
        self.last_due = 0

    def _access(self, cyc):
        a = int(self.addr.value)
        if self.name == "instr":
            w, err, canon = self.image.fetch(a)
            self.trace.append([cyc, a])
            if canon == self.image.end_loop:
                self.end_hits += 1
            return w, err
        we = int(self.we.value)
        be = int(self.be.value)
        wd = int(self.wdata.value) if we else 0
        self.trace.append([cyc, a, we, be, wd])
        wa = a & 0xFFFFFFFC
        if self.image.flat:
            k = self.image.kind(wa)
            if k == "err" or (k == "rom" and we):
                return 0, True
            if k == "rom":
                return self.image.mem.get(wa, 0), False
            if we:
                old = self.dmem.get(wa, 0)
                for i in range(4):
                    if (be >> i) & 1:
                        m = 0xFF << (8 * i)
                        old = (old & ~m) | (wd & m)
                self.dmem[wa] = old
                return 0, False
            return self.dmem.get(wa, 0), False
        if ERR_LO <= wa < ERR_HI:
            return 0, True
        if MMIO_LO <= wa < MMIO_HI:
            if we and self.stim is not None:
                off = wa - MMIO_LO
                if off == C.MMIO_CLEAR:
                    self.stim.clear_all()
                elif off == C.MMIO_IRQ_FAST:
                    self.stim.raise_line("irq_fast_i", (wd & 0x7FFF) or 1, cyc)
                else:
                    name = {C.MMIO_IRQ_SW: "irq_software_i", C.MMIO_IRQ_TIMER: "irq_timer_i",
                            C.MMIO_IRQ_EXT: "irq_external_i", C.MMIO_IRQ_NMI: "irq_nm_i",
                            C.MMIO_DEBUG: "debug_req_i"}.get(off)
                    if name:
                        self.stim.raise_line(name, 1, cyc)
            return 0, False
        if we:
            old = self.dmem.get(wa, 0)
            for i in range(4):
                if (be >> i) & 1:
                    m = 0xFF << (8 * i)
                    old = (old & ~m) | (wd & m)
            self.dmem[wa] = old
            return 0, False
        if wa in self.dmem:
            return self.dmem[wa], False
        cw = self.image.code_word(wa)
        if cw is not None:
            return cw, False
        return (wa ^ 0xDEADBEEF) & 0xFFFFFFFF, False

    def step(self, cyc):
        # response phase
        if self.pending and self.pending[0][0] <= cyc:
            _, rd, er = self.pending.popleft()
            self.rvalid.value = 1
            self.rdata.value = rd
            self.err.value = int(er)
        else:
            self.rvalid.value = 0
            self.err.value = 0
        # grant phase
        jitter = self.rng is not None
        if self.req.value and len(self.pending) < 2 and (not jitter or self.rng.random() < 0.7):
            self.gnt.value = 1
            rd, er = self._access(cyc)
            lat = self.rng.randint(1, 3) if jitter else 1
            due = max(cyc + lat, self.last_due + 1)
            self.last_due = due
            self.pending.append((due, rd, er))
        else:
            self.gnt.value = 0


async def run_image(dut, image: Image, max_cycles: int, wfi_wake: int = 16, end_hits: int = 16,
                    watchdog: int = 1000):
    """Reset, run until the epilogue loop is reached (or max_cycles). Returns stats dict."""
    isa = image.isa
    seed = "" if isa else os.environ.get("BUS_SEED", "")
    rng_i = random.Random(int(seed) * 2 + 1) if seed not in ("", "off") else None
    rng_d = random.Random(int(seed) * 2 + 2) if seed not in ("", "off") else None
    stim = Stimulus(dut)
    dmem: dict[int, int] = {}
    image.dmem = dmem                 # flat mode: fetches see the same RAM as data
    imem = ObiAgent(dut, "instr", image, None, None if isa else stim, rng_i)
    dbus = ObiAgent(dut, "data", image, dmem, None if isa else stim, rng_d)
    if isa:                       # no timing-triggered events in ISA mode
        wfi_wake = watchdog = 1 << 62

    for s in ("instr_gnt_i", "instr_rvalid_i", "instr_err_i", "data_gnt_i", "data_rvalid_i", "data_err_i"):
        getattr(dut, s).value = 0
    stim.apply()

    cocotb.start_soon(_clock(dut.clk_i, 10).start())
    dut.rst_ni.value = 1
    await _timer(15)
    dut.rst_ni.value = 0
    await ClockCycles(dut.clk_i, 3)
    await _timer(5)
    dut.rst_ni.value = 1

    idle = 0
    wakes = 0
    wd_fires = 0
    last_prog, last_prog_cyc = image.progress, 0
    cyc = 0
    while cyc < max_cycles:
        await RisingEdge(dut.clk_i)
        await ReadWrite()
        cyc += 1
        imem.step(cyc)
        dbus.step(cyc)
        # WFI waker
        if int(dut.core_busy_o.value) == 0:
            idle += 1
            if idle == wfi_wake:
                stim.raise_line("irq_nm_i", 1, cyc)
                wakes += 1
        else:
            idle = 0
        # progress watchdog: no new agent address for `watchdog` cycles -> NMI
        # whose handler resumes at the next instruction after the progress point
        if image.progress != last_prog:
            last_prog, last_prog_cyc = image.progress, cyc
        elif cyc - last_prog_cyc >= watchdog and image.progress < image.end_base:
            dmem[WD_SLOT] = image.resume_point()
            stim.raise_line("irq_nm_i", 1, cyc)
            wd_fires += 1
            last_prog_cyc = cyc
        stim.apply()
        if imem.end_hits >= end_hits:
            break

    return {
        "cycles": cyc,
        "end_reached": imem.end_hits >= end_hits,
        "wfi_wakes": wakes,
        "watchdog_fires": wd_fires,
        "relocations": image.relocations,
        "progress_pct": round(100.0 * (image.progress - image.agent_base) /
                              max(4, image.end_base - image.agent_base), 1),
        "stim_events": len(stim.events),
        "isa_mode": isa,
        "instr_trace": imem.trace,
        "data_trace": dbus.trace,
        "dmem_signature": {f"{a:08x}": v for a, v in sorted(dmem.items()) if a < 0x200},
    }
