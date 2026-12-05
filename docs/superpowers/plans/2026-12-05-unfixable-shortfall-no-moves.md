# Unfixable Shortfall: No Moves Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** A reserve/free-space shortfall that no plan can clear must stop moving disks: it no longer opens the gate, no longer exempts a plan from the payback test, and the report names the disk that cannot fit anywhere.

**Architecture:** "Repair" is redefined from "the plan lowers `Σ r_s`" to "the plan's executed endpoint brings at least one storage that is short today to `r_s = 0`" (a *cleared* storage). The gate cannot know that before solving, so `_plan_group()` keeps opening on the reserve override, solves once, and then — if nothing is cleared — re-evaluates the gates with the reserve override switched off and reuses the same solve. The payback exemption requires a cleared storage. A new pure diagnostic in `reserve.py` finds disks whose own size plus their own reserve exceed every storage.

**Tech Stack:** Python 3.11+, pytest, existing modules `reserve.py`, `gates.py`, `payback.py`, `cli.py`.

**Spec:** `IMPLEMENTATION_PLAN.md` §5.3.1 (the "An unsatisfiable requirement thrashes" paragraph, ~line 1548), §6 (gating, ~line 2159), §7.3 (acceptance / outcome trigger, ~line 2418, and ~line 2484), §9.5 (the unfixable-shortfall line, ~line 3052). This plan changes those sections; Task 5 rewrites them.

**Motivation (real bundle `c4`, 0.1.21):** VM 17891 has a 6.84 TiB disk. With `reserve_factor: 2.25` it needs 6.84 + 15.39 = 22.23 TiB on one storage; every storage holds 20 TiB. Whichever storage holds it is short forever. Each run, the reserve override opened the gate, a 200 GiB "repair" lowered `Σ r_s` 7.44 → 6.81 TiB without clearing anything, and that exempted a 60-move plan (payback ratio −58, needed 10) from the economic test. Repeated every run.

## Global Constraints

- Branch: `fix/unfixable-shortfall-no-moves` (already checked out). Never commit to `main`. Do not merge, do not push.
- Every edited file with a copyright line keeps `2026` (current year 2026 — no change needed). New files get the two SPDX lines from AGENTS.md §0 rule 2.
- `from __future__ import annotations`; type-annotate everything; docstrings with units and plan-section reference (`See IMPLEMENTATION_PLAN.md §7.3.`).
- Sizes in names carry units: `_bytes`.
- One implementation per rule (AGENTS.md §5): the reserve requirement is `max(round(reserve_factor * Z), free_space_soft_bytes)` exactly as `reserve.compute_reserve_status()` computes it — reuse, do not re-derive differently.
- The reserve is never traded for balance: nothing in this change may let a plan *increase* any storage's shortfall. The lexicographic solve and `order_moves()` are untouched.
- Dry-run stays default; no new config knob.
- Shipped prose (manual, internals, manpage) follows ASD-STE100 (AGENTS.md §8.7): short active sentences, one idea each, no idioms, no contractions.
- After changing `IMPLEMENTATION_PLAN.md` or anything under `docs/manual/`/`docs/internals/`, run `make docs` and commit the regenerated PDFs and `.sha256` stamps in the same commit. If `make docs` fails on LaTeX, `rm -rf docs/.build` and retry first.
- `make check` must be green before the final commit. Commit messages: imperative subject ≤72 chars, body says why, end with `Co-Authored-By: Claude Sonnet 5.5 <noreply@anthropic.com>`.

## Review Focus

1. **A plan that clears one short storage while another stays unfixable** — must stay a repair (override + payback exemption), exactly as today. Test in Task 4.
2. **Unfixable shortfall, normal gates closed** — no moves at all, gate line explains why, the status-file shortfall (`_GroupPlan.shortfall_bytes`) still reports the current `Σ r_s` so monitoring keeps warning. Test in Task 4.
3. **Unfixable shortfall, normal gates open** (e.g. imbalance) — the plan proceeds but is *not* payback-exempt; a plan that does not pay is rejected. Test in Task 4.
4. **`apply`'s re-plan loop** calls `_plan_group()` too — it must get the same verdict; no second code path. Covered by construction; Task 4 asserts via `plan --json` only.
5. **A disk that fits nowhere only because of foreign usage or `free_space.soft`** — the diagnostic must use the same requirement as `compute_reserve_status()` (including `foreign_used_bytes` and `soft`). Test in Task 1.

---

### Task 1: Cleared storages and fits-nowhere diagnostic in `reserve.py`

**Files:**
- Modify: `src/proxmox_storage_drs/reserve.py`
- Test: `tests/unit/test_reserve.py`

**Interfaces:**
- Produces:
  - `cleared_storage_ids(storages: Iterable[Storage], disks: Iterable[Disk], *, storage_of: StorageOf) -> frozenset[str]` — ids of storages whose `compute_reserve_status(...).shortfall_bytes > 0` at the current placement (default `storage_of`) and `== 0` under the given `storage_of`.
  - `@dataclass(frozen=True, slots=True) class DiskFitsNowhere` with fields `disk_key: str`, `vmid: int`, `size_bytes: int` (the disk's size on `best_storage_id`, via `topology.disk_size_on`), `needed_bytes: int`, `best_storage_id: str`, `best_capacity_bytes: int`.
  - `disks_fitting_nowhere(storages: Sequence[Storage], disks: Iterable[Disk]) -> tuple[DiskFitsNowhere, ...]`, sorted by `disk_key`.

- [ ] **Step 1: Write the failing tests** in `tests/unit/test_reserve.py` (reuse that file's existing `Storage`/`Disk` builders):
  - `test_cleared_storage_ids_reports_only_storages_brought_to_zero`: storage `a` short today, `b` short today; an assignment that clears `a` and only reduces `b` → `frozenset({"a"})`.
  - `test_cleared_storage_ids_ignores_storages_not_short_today`: nothing short today → `frozenset()` for any assignment.
  - `test_disks_fitting_nowhere_finds_a_disk_larger_than_any_storage_with_its_reserve`: two storages, `capacity_bytes = 20 TiB`, `reserve_factor = 2.25`, `free_space_soft_bytes = 4 TiB`, `foreign_used_bytes = 0`; disk `17891:scsi1` of 6.84 TiB → one result, `needed_bytes == 6.84 TiB + round(2.25 * 6.84 TiB)`, `best_capacity_bytes == 20 TiB`. A 1 TiB disk in the same group is not reported.
  - `test_disks_fitting_nowhere_counts_soft_and_foreign_usage`: disk 3 TiB, `reserve_factor = 1.0`, capacity 10 TiB: with `soft = 0`, `foreign = 0` it fits (3 + 3 = 6); with `soft = 8 TiB` it does not (3 + 8 = 11); with `soft = 0`, `foreign = 5 TiB` it does not (3 + 3 + 5 = 11).

- [ ] **Step 2:** Run `.venv/bin/pytest tests/unit/test_reserve.py -q --no-cov` — expect ImportError / failures.

- [ ] **Step 3: Implement** both functions and the dataclass in `reserve.py`.
  - `cleared_storage_ids`: materialize `disks` once; compare `compute_reserve_status(s, disks)` with `compute_reserve_status(s, disks, storage_of=storage_of)` per storage.
  - `disks_fitting_nowhere`: for each disk and storage, `z = disk_size_on(disk, storage)`, `need = z + max(round(storage.reserve_factor * z), storage.free_space_soft_bytes) + storage.foreign_used_bytes`. A disk fits nowhere when `need > storage.capacity_bytes` for **every** storage. `best_storage_id` minimizes `need - capacity_bytes` (ties: lowest id). Reason in the docstring: the VM footprint `Z_s` on a storage is at least its largest disk, so this is a lower bound on what that storage needs; if it exceeds capacity on every storage, no placement has `r_s = 0` where the disk sits. Pinned disks are included (they also cause permanent shortfalls).

- [ ] **Step 4:** Run the tests — PASS.
- [ ] **Step 5: Commit** `Add cleared-storage and fits-nowhere reserve helpers`.

---

### Task 2: `evaluate_group_gates(..., ignore_reserve=True)` in `gates.py`

**Files:**
- Modify: `src/proxmox_storage_drs/gates.py` (`GateDecision`, `evaluate_group_gates`)
- Test: `tests/unit/test_gates.py`

**Interfaces:**
- Produces:
  - `evaluate_group_gates(..., cooldown_storages=frozenset(), ignore_reserve: bool = False) -> GateDecision`. With `ignore_reserve=True` the reserve-override branch is skipped; every other gate runs exactly as before (they still receive `reserve_statuses`).
  - `GateDecision` gains `unfixable_reserve_storages: tuple[str, ...] = ()` (sorted storage ids). `evaluate_group_gates` itself never sets it; Task 4 does via `dataclasses.replace`.

- [ ] **Step 1: Write the failing tests:**
  - `test_ignore_reserve_skips_the_reserve_override`: a group with one violated storage and loads below every threshold → default call: `act is True`, `reserve_override is True`; with `ignore_reserve=True`: `act is False`, `reserve_override is False`.
  - `test_ignore_reserve_still_lets_the_imbalance_gate_open`: violated storage plus imbalance above threshold → `ignore_reserve=True` gives `act is True`, `reserve_override is False`, `imbalance_fraction is not None`.
- [ ] **Step 2:** Run — fail.
- [ ] **Step 3: Implement.** Docstring: why the flag exists (§6 as changed by Task 5: the override is for shortfalls a plan can clear; `cli._plan_group` decides that after solving).
- [ ] **Step 4:** Run — pass. **Step 5: Commit** `Let gates be evaluated without the reserve override`.

---

### Task 3: Payback exemption requires a cleared storage (`payback.py`)

**Files:**
- Modify: `src/proxmox_storage_drs/payback.py` (`evaluate_plan_payback`, `PaybackResult`)
- Test: `tests/unit/test_payback.py` (and any other test that calls `evaluate_plan_payback`; `grep -rn evaluate_plan_payback tests src`)

**Interfaces:**
- Produces: `evaluate_plan_payback(move_costs, benefit_load_seconds, payback_ratio, current_shortfall_bytes, final_shortfall_bytes, *, cleared_storage_ids: frozenset[str]) -> PaybackResult` — keyword-only and **required**, so no caller can silently keep the old rule. `repair_exempt = bool(cleared_storage_ids) and final_shortfall_bytes < current_shortfall_bytes`. `PaybackResult` gains `cleared_storage_ids: tuple[str, ...] = ()` (sorted).

- [ ] **Step 1: Write the failing tests:**
  - `test_shortfall_reduction_without_a_cleared_storage_is_not_exempt`: current 7.44 TiB, final 6.81 TiB, `cleared_storage_ids=frozenset()`, benefit negative → `repair_exempt is False`, `aggregate_ok is False`.
  - `test_a_cleared_storage_makes_the_plan_exempt`: current > final, `cleared_storage_ids=frozenset({"a"})`, benefit negative → `repair_exempt is True`, `aggregate_ok is True`, `cleared_storage_ids == ("a",)`.
- [ ] **Step 2:** Run — fail.
- [ ] **Step 3: Implement**; update every existing caller in tests to pass `cleared_storage_ids` matching what the test means (an existing "repair is exempt" test passes the storage it clears). Rewrite the docstring paragraph "A plan that repairs is exempt" to the new trigger and say why: a shortfall no plan can clear is permanent; exempting a plan that only trims it disables payback on every run forever (bundle c4).
- [ ] **Step 4:** Run `tests/unit/test_payback.py` — pass. `cli.py` will not type-check until Task 4; that is expected. **Step 5: Commit** `Exempt a plan from payback only when it clears a storage` (WIP note in body: cli.py wired in the next commit).

---

### Task 4: Wire it into `cli._plan_group` and the reports

**Files:**
- Modify: `src/proxmox_storage_drs/cli.py` — `_plan_group` (~line 2860), `_UnfixableShortfall` / `_unfixable_shortfall` / `_render_unfixable_shortfall_lines` (~lines 1267–1360), the JSON gate dict in the plan JSON renderer (~line 1680, add `"unfixable_reserve_storages"`), the payback lines renderer (~line 1236, "overridden: this plan repairs …" — name the cleared storages).
- Test: `tests/unit/test_cli.py`

**Interfaces:**
- Consumes: `cleared_storage_ids`, `disks_fitting_nowhere`, `DiskFitsNowhere` (Task 1); `evaluate_group_gates(..., ignore_reserve=True)`, `GateDecision.unfixable_reserve_storages` (Task 2); `evaluate_plan_payback(..., cleared_storage_ids=...)` (Task 3).
- Produces: `_UnfixableShortfall` gains `disks_fitting_nowhere: tuple[DiskFitsNowhere, ...] = ()`; its `as_dict()` adds `"disks_fitting_nowhere": [{"disk_key", "vmid", "size_bytes", "needed_bytes", "best_storage", "best_capacity_bytes"}]`.

Behaviour of `_plan_group` after the solve/schedule/payback block (the solve itself does not change):

1. `cleared = cleared_storage_ids(group.storages, group.disks, storage_of=<executed endpoint lookup already used for final_shortfall_bytes>)`; pass it to `evaluate_plan_payback`.
2. If `decision.reserve_override and not cleared`:
   - `fallback = evaluate_group_gates(<same args>, ignore_reserve=True)`.
   - `short = sorted(ids of storages violated today)`; reason prefix, exact wording:
     `f"reserve short on {', '.join(short)} ({format_bytes(current_shortfall_bytes)}), but no plan clears it -- not moving disks for it"`, then, when `disks_fitting_nowhere(group.storages, group.disks)` is non-empty, `"; " + "; ".join(f"{d.disk_key} needs {format_bytes(d.needed_bytes)} on one storage, the best one holds {format_bytes(d.best_capacity_bytes)}" for d in ...)`, then `"; " + fallback.reason`.
   - `decision = dataclasses.replace(fallback, reason=<that>, unfixable_reserve_storages=tuple(short))`.
   - If `not decision.act`: return `_GroupPlan(group_load=..., decision=decision, shortfall_bytes=current_shortfall_bytes, forecast=forecast)` — no solve/schedule/payback fields, so nothing is executed or rendered as moves.
   - Else continue with the existing plan (payback already non-exempt because `cleared` is empty).
3. Log exactly one gate decision per group per run — the final one (move the existing `_log_gate_decision` call or skip it on the override path until the decision is final).
4. `_unfixable_shortfall()` fills `disks_fitting_nowhere`; `_render_unfixable_shortfall_lines` prints one indented line per entry after the existing `⚠ unfixable shortfall` line:
   `f"    {key}{name}: needs {format_bytes(needed)} on one storage ({format_bytes(size)} + its reserve), the best storage ({best_storage}) holds {format_bytes(cap)} -- lower reserve_factor/free_space for this group or shrink the disk"`.

`show-load`'s gate preview (cli.py ~lines 902/984) does not solve and stays unchanged; document that in Task 5.

- [ ] **Step 1: Write the failing tests** in `tests/unit/test_cli.py`, using that file's existing plan-test helpers (look for the tests around `reserve violated` / `unfixable` / `free-space-repair` and copy their setup style; build the topology and loads through the same fakes):
  - `test_plan_does_not_move_disks_for_a_shortfall_no_plan_can_clear`: two 20 TiB storages, `reserve_factor 2.25`, `free_space` soft 0; VM 17891 with a 6.84 TiB disk and a 0.2 TiB disk on `s1`; another VM's 1 TiB disk on `s2`; loads balanced (no drift/imbalance/capacity gate). `plan --json` → group `gate.act is False`, `gate.reserve_override is False`, `gate.unfixable_reserve_storages == ["s1"]`, `"no plan clears it" in gate.reason`, `"17891:scsi1" in gate.reason`, `moves == []`.
  - `test_plan_still_repairs_a_shortfall_it_can_clear`: an existing fixable reserve scenario (reuse one) → still `reserve_override True`, payback `repair_exempt True`, moves non-empty.
  - `test_plan_clearing_one_storage_stays_exempt_while_another_is_unfixable`: three storages; `s1` short and fixable by one move, `s2` holds a fits-nowhere disk → act with override, payback exempt, `unfixable_shortfall.disks_fitting_nowhere[0].disk_key` is the big disk.
  - `test_unfixable_shortfall_with_imbalance_is_judged_by_payback`: unfixable `s1` plus an I/O imbalance above `gates.imbalance_threshold` → `gate.act True`, `gate.reserve_override False`, `payback.repair_exempt False`.
  - `test_status_shortfall_still_reported_when_not_moving`: for the first scenario `_plan_group(...).shortfall_bytes == total_shortfall_bytes(group.storages, group.disks)` and `> 0`.
- [ ] **Step 2:** Run — fail.
- [ ] **Step 3: Implement** as described above.
- [ ] **Step 4:** `.venv/bin/pytest -q --no-cov tests` — all pass. `make lint typecheck` — clean.
- [ ] **Step 5: Real-bundle check** (not committed): replay the user's bundle with the coverage query stubbed:
  `.venv/bin/python /tmp/claude-1000/-home-bzed-workspace-proxmox-proxmox-storage-drs/72be7d82-061b-42ae-ba37-15ee2cdea9da/scratchpad/plan.py /tmp/claude-1000/-home-bzed-workspace-proxmox-proxmox-storage-drs/72be7d82-061b-42ae-ba37-15ee2cdea9da/scratchpad/c4/c4 plan`
  Expected for `group-bec97534`: no moves executed — either `NO ACTION` with the "no plan clears it … 17891:scsi1 needs 22.23 TiB …" reason, or a plan whose payback line shows `✗` and no "overridden" line. Report the actual output lines in the final summary.
- [ ] **Step 6: Commit** `Stop moving disks for a shortfall no plan can clear`.

---

### Task 5: Specification and documentation

**Files:**
- Modify: `IMPLEMENTATION_PLAN.md` §5.3.1 (rewrite "An unsatisfiable requirement thrashes, and that is a deliberate cost." paragraph ~1548: it no longer thrashes; explain the cleared-storage rule and why it is not hysteresis — no timer, no memory, decided fresh each run from that run's solve), §6 (reserve override opens the gate, but `_plan_group` withdraws it after the solve when no storage is cleared and re-runs the other gates), §7.3 (outcome trigger becomes "at least one storage short today ends the executed plan at `r_s = 0`, and `Σ r_s` strictly decreases"; fix the ~line 2484 paragraph that references the thrash paragraph), §9.5 (unfixable line gains the fits-nowhere sub-lines; JSON `disks_fitting_nowhere`; gate JSON `unfixable_reserve_storages`).
- Modify: `docs/internals/80-gates.md`, `docs/internals/96-payback.md` (the rule as built, the c4 numbers as the worked example: 6.84 TiB + 2.25 × 6.84 TiB = 22.23 TiB > 20 TiB).
- Modify: `docs/manual/27-plan.md` (new gate reason and fits-nowhere lines, what to do: lower `reserve_factor`/`free_space` for the group, or shrink/split the disk), `docs/manual/30-safety-and-status.md` (safety property: the tool never moves disks for a shortfall it cannot clear; the reserve is still never traded — no plan increases a shortfall), `docs/manual/10-configuration.md` where `reserve_factor`/`free_space.soft` describe the override/exemption (grep `exempt`, `override`).
- Regenerate: `make docs`; commit PDFs and stamps with the Markdown.

- [ ] **Step 1:** Edit the plan and docs (ASD-STE100 for manual/internals).
- [ ] **Step 2:** `make docs` then `make check` — green.
- [ ] **Step 3: Commit** `Document the cleared-storage repair rule` (or fold into Task 4's commit if preferred; same commit as any behaviour it describes is required only for manual text that would otherwise be false — so if Task 4 is committed first, commit this immediately after, before any merge).

---

## Final report (for the implementing agent)

Return: branch tip SHA, `make check` result (last lines), the Task 4 Step 5 replay output for `group-bec97534` (gate line + payback/unfixable lines), and any deviation from this plan with the reason.
