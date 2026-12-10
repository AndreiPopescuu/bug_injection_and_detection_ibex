---
title: "Detecția bug-urilor Encarsia pe Ibex: de la 5/15 la 12/15"
subtitle: "Raport de progres"
---

# 1. Rezumat

Obiectivul este detecția celor 15 bug-uri de tip *signal mix-up* (driver) din corpusul Encarsia (USENIX Security 2025), injectate în procesorul RISC-V Ibex. Rezultatul e comparat cu cel raportat în paper pentru fuzzer-ul Cascade.

| Etapă | Commit | Bug-uri detectate | Procent |
|---|---|---|---|
| Punct de plecare | `cf2dc98` | 5/15 (ansamblu de stimuli PPO) | 33% |
| Trap handler | `dc05b22` | 7/15 (ansamblu) | 47% |
| Harness v2 + oracol Spike | `6ffeab9` | **12/15** | **80%** |
| PPO vs. CRT, 20 de programe fiecare | – | **12/15 ambele** | **80%** |
| Cascade, raportat în paper-ul Encarsia | – | 9/15 | 60% |

**Ce e la fel ca în paper:**

- același Ibex, adică netlist-urile din corpusul Encarsia;
- aceeași regulă de oracol: programul rulează pe Spike (simulatorul de referință RISC-V) și pe Ibex-ul cu bug, iar bug-ul e detectat dacă programul nu se termină sau dacă registrele finale diferă de Spike;
- același filtru de fals-pozitive: programele la care Ibex-ul corect diferă de Spike sunt aruncate.

**Ce e diferit:** generatorul de stimuli (PPO și generare aleatoare constrânsă, CRT) și harness-ul.

**Concluzia principală:** PPO și CRT ating amândouă 12/15 în 2–3 programe. Creșterea față de paper vine din harness și din observabilitate, nu din învățare.

# 2. Termeni

- **Registre (x0..x31):** cele 32 de locații de lucru ale procesorului, de câte 32 de biți fiecare. x0 e mereu 0. O eroare de calcul se vede de obicei într-un registru.
- **Semnătura:** valorile x1..x31 la finalul programului, scrise în memorie de epilog. Semnătura Ibex-ului cu bug se compară cu cea produsă de Spike.
- **Harness:** mediul în care rulează procesorul în simulare. Cuprinde memoria și magistrala, prologul (inițializează registrele, vectorul de excepții și întreruperile), trap handler-ul, și epilogul (salvează registrele și semnalează terminarea). Programul generat e pus între prolog și epilog.
- **KILLED:** programul se termină, dar cel puțin un registru diferă de Spike.
- **HANG:** Spike termină programul, Ibex-ul cu bug nu.
- **CRT (constrained random testing):** programe generate aleator din același spațiu de acțiuni pe care îl folosește PPO.

# 3. Punctul de plecare: 5/15 (commit `cf2dc98`)

Infrastructura de la acel moment:

- conversia netlist-urilor Encarsia (RTLIL) în Verilog cu Yosys, pentru cele 15 bug-uri și pentru varianta corectă (golden);
- un testbench cocotb + Verilator cu un oracol **diferențial pe magistrală**: bug-ul e detectat dacă adresele sau datele de pe bus diferă între golden și varianta cu bug;
- mai multe politici PPO (L5, L6, L9, `ppo_encarsia`), antrenate fie pe un Ibex standard, fie direct pe Ibex-ul Encarsia.

| Stimul | Bug-uri prinse |
|---|---|
| LLM-CRT L4 | 0/15 |
| L5 random | 4/15 – {526, 858, 963, 974} |
| L6 PPO stocastic | 4/15 – {526, 858, 963, 974} |
| `ppo_encarsia` (78 operații „sigure”) | 3/14 – {526, 779, 858} |
| **Reuniunea L6 + `ppo_encarsia`** | **5/15 (33%)** |

**Probleme identificate:**

- **Lipsa trap handler-ului.** La prima excepție (CSR ilegal, acces nealiniat), procesorul intra într-o buclă și restul programului nu se mai executa.
- **WFI.** Politicile care conțineau WFI adormeau procesorul și 95% din program rămânea neexecutat.
- **Spațiu de acțiuni restrâns.** Ca să evite blocajele, generatorul nu emitea instrucțiuni care produc excepții, deci logica de excepții nu era testată.
- **Oracol diferit de paper.** Comparația pe magistrală nu e metoda din paper.

# 4. Etapa 1: trap handler → 7/15

Commit-uri: `c19d080`, `dc05b22`, `b844038`.

- Am adăugat în testbench un **trap handler minimal**: `mtvec` e setat în prolog, iar handler-ul citește `mepc`, îl avansează cu 4 și execută `mret`. **DUT-ul Encarsia nu a fost modificat.**
- După o excepție, instrucțiunea care a produs-o e sărită și execuția continuă, în loc să se blocheze.
- L6 PPO cu trap handler a prins **7/14**: {394, 526, 779, 858, 963, 974, 1198}. Acoperirea a crescut cu +11 pp pe linii și cu +20 pp pe toggle.
- Ansamblul a ajuns la **7/15 (46,7%)**. Bug-urile noi față de 5/15 sunt 394 și 1198.
- Am corectat comparația cu literatura: paper-ul raportează 9/15 pentru Cascade, nu ~40%.

**Concluzie:** harness-ul contează la fel de mult ca generatorul. Un program blocat la prima excepție nu poate expune bug-urile din logica de excepții.

# 5. Etapa 2: harness v2 și spațiu de acțiuni complet

Commit-uri: `a4b4d6f`, `03833fe`, `1994468`.

**Spațiul de acțiuni nou (`codec_enc2.py`), 88 de operații:**

- RV32IMC + Zicsr, inclusiv instrucțiuni compresate reale pe 16 biți;
- acces la CSR-uri, inclusiv `mie`, `mstatus`, `mtvec`, `mepc`;
- instrucțiuni privilegiate și de debug: `ecall`, `ebreak`, `mret`, `wfi`;
- stimuli pentru întreruperi, debug și erori de magistrală;
- codificările au fost verificate cu `objdump`.

**Harness-ul nou (`harness_v2.py`):**

- trap handler vectorizat, care știe dacă instrucțiunea care a produs excepția e compresată (avansează `mepc` cu 2 sau cu 4);
- handlere pentru NMI și întreruperi, un ROM de debug și un mecanism care trezește procesorul din WFI;
- watchdog și relocarea PC-urilor „sălbatice”;
- agent de magistrală OBI.

**Infrastructura de evaluare:**

- PPO cu recompensă bazată pe raritatea punctelor de acoperire (linie și toggle), antrenat pe Ibex-ul corect, fără cunoștințe despre bug-uri;
- `budget_campaign.py`: rulează N programe pe golden și pe toate bug-urile, construiește curba primei detecții și dă verdicte.

# 6. Etapa 3: oracolul din paper

Commit-uri: `99f6479`, `803ca73`, `40d9976`.

- **Modul ISA:** fără evenimente asincrone și fără variații de timing. CSR-urile dependente de timp sunt mascate, deci se compară doar starea arhitecturală.
- **`--oracle cascade`:** implementează regula din paper (neterminare sau semnătură diferită). Programele la care referința nu termină sunt aruncate.
- **Varianta de control `golden_copy`:** o copie a Ibex-ului corect, rulată ca și cum ar fi un bug. Nu trebuie raportată niciodată, iar în toate rulările **nu a fost raportată**, deci avem 0 fals-pozitive.
- Costul e contabilizat în core-ore per bug, cu plafonul de 24 h din paper.

# 7. Etapa 4: harness-ul singur prinde 3 bug-uri

Commit-uri: `b4263da`, `bce23c0`.

`sanity_trivial.py` rulează programe fără nicio instrucțiune generată (doar prolog și epilog). Chiar și așa, **3 bug-uri sunt detectate**:

- **293:** o parte din perechile `lui`/`addi` din prolog se pierd;
- **743:** x28 = 0 în loc de 0x1c;
- **779:** x1 = 0x300 în loc de 0x100180.

# 8. Etapa 5: Spike ca referință → 12/15

Commit: `6ffeab9`.

Ibex-ul golden a fost înlocuit cu **Spike** ca judecător, ca în paper.

- **Modul de memorie `FLAT_MEM`:** harta de memorie e reproductibilă în Spike (cod read-only, RAM inițializat cu zero, fără aliasing).
- **Preboot:** se execută doar pe Spike și configurează PMP, pentru că Ibex-ul Encarsia nu are PMP.
- **Epilog:** scrie x1..x31 în memorie, apoi semnalează terminarea prin `tohost`.
- **Filtrul de CSR-uri:** accesele la CSR-urile definite de implementare (`misa`, `mhpmevent`, `cpuctrl` etc.) sunt înlocuite cu acces la `mscratch`. CSR-urile standard, inclusiv `mie`, rămân.
- **Calibrare:** Ibex-ul corect e identic cu Spike pe 35/40 programe de 1024 de pași și pe 31/40 programe de 4096 de pași. Restul sunt aruncate.

Prima campanie, cu 4 programe CRT, a dat **12/15**.

# 9. Etapa 6: PPO vs. CRT

Am rulat ambele generatoare cu aceleași setări:

- oracol Spike și modul ISA;
- 20 de programe a câte 4096 de pași;
- varianta de control `golden_copy` inclusă.

Politica PPO folosită e checkpoint-ul `ppo_enc2_ep0050`, antrenat 50 de episoade din cele 300 planificate.

![Detecție PPO vs. CRT](ppo_vs_random_detectie.png)

| | PPO | CRT (random) |
|---|---|---|
| Bug-uri detectate | 12/15 | 12/15 |
| Prinse la primul program | 10 | 11 |
| Toate 12 prinse până la programul | 3 | 2 |
| Programe aruncate (golden ≠ Spike) | 4/20 | 6/20 |
| Cost de simulare | 1,48 core-ore | 0,86 core-ore |
| Fals-pozitive | 0 | 0 |

Programul la care e prins fiecare bug pentru prima dată:

| Bug | 39 | 293 | 394 | 526 | 743 | 779 | 820 | 858 | 945 | 963 | 974 | 1198 |
|---|---|---|---|---|---|---|---|---|---|---|---|---|
| PPO | 1 | 1 | 1 | 1 | 2 | 1 | 1 | 1 | 3 | 1 | 1 | 1 |
| CRT | 1 | 1 | 2 | 1 | 1 | 1 | 1 | 1 | 1 | 1 | 1 | 1 |

**Interpretare:**

- PPO nu aduce un avantaj față de CRT în această configurație. Diferențele sunt de 1–2 programe, la un singur seed, deci nu sunt semnificative statistic.
- Bug-urile se împart în două grupuri:
  - bug-uri declanșate de aproape orice program (12);
  - bug-uri pe care judecătorul Spike nu le poate vedea, sau care depind de timing (3).
- Nu există bug-uri care să ceară o secvență rară de instrucțiuni, deci RL nu are ce învăța.
- **Limita era observabilitatea** (harness și oracol), nu generarea stimulilor.

# 10. Verificarea detecțiilor de tip HANG

În campanie, verdictul HANG era dat de o limită de **timp real** (secunde), care depinde de cât de încărcată e mașina. Ca să excludem posibilitatea ca o variantă cu bug să fie doar lentă, am rulat cele 9 bug-uri HANG din programul 1 cu o limită de **cicluri**: de 20× mai multe cicluri decât are nevoie golden (143.500, față de 7.075).

| Bug | Termină? | Cât din program a executat | Unde rămâne PC-ul |
|---|---|---|---|
| 39 | nu | 23,7% | buclă în trap handler |
| 293 | nu | 0,2% | între trap handler și prolog |
| 526 | nu | 4,1% | intrare repetată în trap handler |
| 779 | nu | 0,2% | între trap handler și prolog |
| 820 | nu | 11,0% | buclă în trap handler |
| 858 | nu | 4,0% | intrare repetată în trap handler |
| 963 | nu | 0,1% | buclă la adresa 0x0 |
| 974 | nu | 0,1% | buclă la adresa 0x0 (identic cu 963) |
| 1198 | nu | 0,1% | buclă în trap handler |

**Toate sunt blocaje reale, nu execuții lente.** Majoritatea intră într-o „furtună de excepții”. Spike și golden termină același program cu registre identice.

Cele 3 detecții KILLED (394, 743, 945) nu depind de nicio limită de timp.

# 11. Comparația cu Cascade

**Diferențe de harness și oracol:**

| Aspect | Cascade | Noi |
|---|---|---|
| Referință | Spike | Spike |
| Registre comparate | doar cele „libere/consumate” din x1..x24 | x1..x31 |
| Registre rezervate | x25..x31 (relocator, măști de privilegiu, FPU) | niciunul |
| Instrucțiuni compresate | nu (`-march=rv32im`) | da (RV32IMC) |
| `mie` / întreruperi | niciodată scris / legate la 0 | setat în prolog, accesibil agentului |
| Trap handler | `mtvec` = 0, flux construit de generator | handler care sare peste instrucțiunea cu excepție |

**De ce nu compară Cascade toate registrele:** x25..x31 sunt folosite intern de generatorul lui, ca „schele” pentru relocare și schimbarea privilegiului. Din x1..x24 compară doar registrele cu valori complet determinate de program, ca să evite alarmele false. E o alegere de design rezonabilă. Noi putem compara tot pentru că harness-ul nostru nu rezervă registre, iar varianta de control confirmă 0 fals-pozitive.

**Cele 3 bug-uri prinse de noi și ratate de Cascade:**

| Bug | De ce îl ratează Cascade | Tipul limitării |
|---|---|---|
| 945 | Nu scrie niciodată `mie`, iar întreruperile sunt dezactivate. La noi, programul gol nu-l prinde: e nevoie de accesele la CSR-uri ale programului generat. | Generator + harness |
| 743 | Eroarea apare în x28, pe care Cascade nu îl compară. | Oracol (registre comparate) |
| 293 | Nestabilit. La noi îl prinde chiar prologul. | Probabil harness, neconfirmat |

Instrucțiunile compresate **nu** explică niciuna dintre aceste diferențe.

**Cele 3 bug-uri neprinse de nimeni:**

- **565:** afectează doar contorul de performanță pentru instrucțiuni compresate. Spike nu modelează contoarele Ibex, deci e o limită a oricărui judecător Spike, inclusiv a celui din paper.
- **619:** scrierile în `mhpmcounter` sunt ignorate când valoarea contorului e impară. Aceeași limită: contoarele nu sunt modelate de Spike.
- **254:** bug în buffer-ul de prefetch. Probabil se declanșează doar la o anumită sincronizare a memoriei, iar latența memoriei e fixă. Ar putea fi atins cu latențe aleatoare pe partea de Ibex, fără să schimbăm judecătorul.

**Plafon:** 963 și 974 sunt netlist-uri identice, deci sunt 14 bug-uri distincte. Fără 565 și 619, maximul atins de un judecător Spike este 12 din 15 ID-uri, iar acesta a fost atins.

# 12. Limitări și pași următori

1. **Corespondența ID-urilor.** Lista celor 9 bug-uri prinse de Cascade e reconstruită presupunând că „Signal Mix-up N” din paper corespunde ordinii crescătoare a ID-urilor. Trebuie verificată în artefactul Encarsia.
2. **Oracol strict Cascade.** Trebuie rulată campania comparând doar x1..x24, pentru o cifră 1:1. Ne așteptăm la 11/15 în cel mai rău caz.
3. **Verdictul HANG pe cicluri.** `budget_campaign.py` trebuie modificat să folosească limita de 20× ciclurile golden în locul timpului real.
4. **PPO complet antrenat** și mai multe seed-uri pentru PPO vs. CRT, cu medie și dispersie.
5. **Bug-ul 254:** experiment cu latențe aleatoare ale memoriei.
6. **Bug-urile multiplexer** (încă 15 bug-uri broken conditional): aici RL ar putea conta mai mult.
