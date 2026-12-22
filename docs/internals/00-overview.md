# Overview: what is built, and how it fits together

**What does this page answer?** Where does a call to `pve-storage-drs` go?
Which module owns which part? Which part of the section 2 architecture in
`IMPLEMENTATION_PLAN.md` exists today?

## The pipeline, as specified and as built

`IMPLEMENTATION_PLAN.md` section 2 describes seven stages: collect, join,
gate, solve, cost, order, execute. All seven exist. Stage 4 (solve) has
**two** interchangeable backends: the dependency-free heuristic and the
MILP path (CBC via `pulp`). The key `solver.backend` selects one. Stage 7
(execute) runs for all three `execution.mode` values. That includes
`auto`'s own section 9.1 time-window and migration-count budgets, the
section 9.2 re-plan loop, and the concurrent execution of section 8.1/9.2
(`execution.max_concurrent_migrations`/`max_concurrent_per_storage` above
their default of `1`, `auto`-only, strictly FIFO; see the "Concurrent
execution" section of [`92-execute.md`](92-execute.md)).

Do not take this page as a claim that every phase-8 knob does something.
[`../manual/30-safety-and-status.md`](../manual/30-safety-and-status.md) is
the authoritative per-command status. `plan` prints an ordered,
transient-feasible, payback-checked plan (see
[`../manual/27-plan.md`](../manual/27-plan.md)). `apply` (see
[`../manual/28-apply.md`](../manual/28-apply.md)) executes the plan in any
mode. It re-validates every move against the live cluster immediately
before it issues the move (section 9.2). It waits out a VM lock rather
than failing (section 9.3.1). It marks a move done only when the task
succeeded, the source volume is gone, and the VM's lock is clear
(section 9.3.2). See [`92-execute.md`](92-execute.md).

`show-load` and `plan` read `state.json` (the module `state.py`) for drift
history and cooldowns. `apply` also **writes** it after any run that
executed a migration. See [`15-state.md`](15-state.md),
[`80-gates.md`](80-gates.md) and [`92-execute.md`](92-execute.md).

A few short symbols recur below and on every page this page links to, so
this page fixes each one here. `D` is the set of every managed disk a group
places (pinned or not). `S` is the group's set of storages. `Uˢᵉˣᵗ` is the
bytes on a storage that belong to no managed disk at all: orphans and other
groups' foreign volumes (`60-topology.md`). `(C2)` is the plan's per-disk
eligibility constraint. A pinned disk cannot be reassigned. `(C4)` and `(C5)`
are the largest-VM-footprint and capacity/snapshot-reserve constraints.
`reserve.py` evaluates both per storage. Both live in `60-topology.md`.
`ℓ_d` is one disk's own blended load. `L_s` is a storage's summed load and
`u_s` its I/O-share utilization. `u*` is the group's average utilization.
All four appear in [`70-loadmodel.md`](70-loadmodel.md).

```
   ┌──────────────────────┐        ┌────────────────────────────┐
   │  Prometheus          │        │   Proxmox VE API           │
   │  (metrics.py)         │        │   (pve.py, via proxmoxer)  │
   └──────────┬────────────┘        └──────────────┬─────────────┘
              │ PrometheusClient,                   │ PveClient,
              │ PromQL builders,                    │ build_client()
              │ verify_metrics()                    │
              ▼                                     ▼
                                         topology.py (build_topology():
                                         the disk/storage/group join, D/S/U^ext)
                                                     │
                              ┌──────────────────────┴──────────────────────┐
                              ▼                                             ▼
                reserve.py (compute_reserve_status():           loadmodel.py (compute_group_load():
                (C4)/(C5), shared with the solver)               l_d/L_s/u_s, section 4)
                              │                                             │
                              └──────────────────────┬──────────────────────┘
                                                      ▼
                                     gates.py (evaluate_group_gates():
                                     reserve override / drift / imbalance, section 6)
                                                      │
                          heuristic.py (run_heuristic():          optimize.py (solve():
                          seed / repair / descend,                 CBC via pulp, lexicographic
                          section 5.4/5.5)                         reserve solve, section 5.5)
                                      └───────────────┬────────────────────┘
                                                      ▼
                                     schedule.py (order_moves():
                                     transient reserve invariant, section 8)
                                                      │
                                     payback.py (evaluate_plan_payback():
                                     cost/benefit acceptance test, section 7)
                                                      │
                                     execute.py (execute_plan(): pre-flight
                                     re-check, lock-wait, move_disk, three-
                                     condition completion, section 9)
                                                      │
        ┌───────────────────────────────────────────────────────────────────┐
        │            cli.py  (argument parsing, command dispatch,           │
        │  mode-override rule, show-load, verify-storages, plan, apply)     │
        └───────────────────────┬─────────────────────────────────────────┘
                                 │
                     config.py (load + validate)
                     state.py (state.json: drift/cooldowns in and out, section 11.2)
                     timewindow.py (current_deadline(): auto's time-window budget, section 9.1)
                     forecast.py (Holt-Winters forecast + backtest gate)
                     logging_setup.py (structured JSON to stderr)
                     units.py (duration/size parsing)
                     exceptions.py (error hierarchy)
```

## Module layout, as it stands

| Module | Responsibility | Plan section |
|---|---|---|
| `exceptions.py` | The `DrsError` hierarchy every deliberate failure raises | AGENTS.md section 5 |
| `units.py` | Duration/size parsing (`"24h"`, `"200MiB"`) and human-readable formatting | section 11 |
| `config.py` | Load `/etc/pve/drs.yaml`, jsonschema + semantic validation, the frozen dataclass config model | section 11 |
| `config_schema.json` | The jsonschema structural half of validation | section 11.1 |
| `state.py` | `state.json`: the load vector as of the last executed balance, cooldowns, the node-local advisory `flock()` — reading degrades, writing raises | section 11.2 |
| `forecast.py` | `required_range_seconds`, the Holt-Winters p95 forecast, the backtest gate and `ForecastReport` | sections 10, 12.1 |
| `logging_setup.py` | Structured JSON logging to **stderr** | section 2.1 (amended, see [`40-cli-and-logging.md`](40-cli-and-logging.md)) |
| `metrics.py` | `PrometheusClient`, PromQL construction, `verify_metrics()`, `compute_disk_coverage()` | sections 3.1-3.4 |
| `pve.py` | `PveClient` (built on `proxmoxer`), `build_client()` | section 3.5 |
| `topology.py` | `build_topology()`: the disk/storage/group join, `D`, `S`, `Uˢᵉˣᵗ`, (C2) pins; resolves `free_space.soft`/`.hard` onto `Storage.free_space_soft_bytes`/`.free_space_hard_bytes` (section 5.3.1) and `storage_type`/`allowed_formats` for `storage_accepts_format()` (C2) | sections 3.5-3.7, 5.1, 5.3 (C2), 5.3.1 |
| `reserve.py` | `vm_footprints_bytes()`/`compute_reserve_status()`: the per-VM footprint `F_{v,s}`, `Z_s = max_v F_{v,s}` and (C4)/(C5) against `storage.free_space_soft_bytes`, shared by `show-load`/`plan`/`explain` and the solver; `transient_charge_ok()`: section 8.1's transient invariant against `hard_b`, generalized to any number of concurrent charges on one target (an incoming disk joins its own VM's footprint), shared by `schedule.py` (model-based) and `execute.py` (live); `total_shortfall_bytes()`: `Σ r_s`, section 7.3's outcome trigger and revert test; `split_vm_caps()`/`split_excess_bytes()`: `V^split`, `T_v` and `o_v` of the large-VM split rule | section 5.3 (C4)/(C5)/5.3.1, section 8.1 |
| `loadmodel.py` | `compute_group_load()`: the raw-series-to-`ℓ_d` blend, `min_coverage` rejection, current `L_s`/`u_s` | section 4 |
| `gates.py` | `evaluate_group_gates()`: reserve override, capacity, split, drift, imbalance — the act/no-act verdict, with reasoning; `split_gate()` | section 6 |
| `heuristic.py` | `run_heuristic()`: seed/repair/descend, and `evaluate_assignment()`, the section 5.4 objective shared with the MILP path too; every candidate-generating helper excludes a (C2) format-ineligible target | sections 5.4/5.5, 5.3 (C2) |
| `optimize.py` | `solve()`: CBC via pulp, section 5.3's constraints (including (C2) format eligibility, `_fixed_zero_pairs()`), the lexicographic two-stage reserve solve | section 5.5, 5.3 (C2) |
| `schedule.py` | `order_moves()`: transient-feasible ordering of a target assignment's moves, deadlock reporting | section 8 |
| `durations.py` | `compute_move_durations_seconds()`: the mirror time and the wipe time of one move. `topology.py` uses it to pin a disk that is too slow to move. `payback.py` uses it for the cost | section 7.1 |
| `payback.py` | `evaluate_plan_payback()`: the cost/benefit acceptance test, with a plan-outcome repair exemption (`current_shortfall_bytes`/`final_shortfall_bytes`, section 7.3) mirroring `gates.py`'s reserve override in spirit but scored on the plan's own `Σ r_s`, not a per-move flag; `repair_markers()`/`executed_assignment()`: the section 7.3 revert test | section 7, 5.3.1 |
| `execute.py` | `execute_plan()`: pre-flight re-check per move, VM-lock wait, `move_disk`, the three-condition completion criterion, orphan detection on failure, `auto`'s own time-window/migration-count budgets | section 9 |
| `timewindow.py` | `current_deadline()`: is `now` (local time) inside a configured `execution.time_windows` entry, and when does it close | section 9.1 |
| `cli.py` | Argument parsing, command dispatch, `--manual`, the mode-override rule, `show-load`, `verify-storages`, `plan`, `apply`, `collect-testdata`, the global `--replay` | section 11.3 |
| `anonymize.py` | Allowlists, `pseudonym()`/`Mapper`, timestamp rebasing. Pure, no I/O — the shared implementation behind `collect.py` and `tests/corpus/validate_corpus.py`'s scrub audit | section 16.3 |
| `collect.py` | `capture_bundle()`: the recording client wrappers, the estimate/refusal, the deterministic writer | section 16.1-16.4 |
| `replay.py` | `ReplayPveClient`/`ReplayPrometheusClient`: real `PveClient`/`PrometheusClient` subclasses serving a bundle, no network | section 16.5 |

Every phase-8 knob is now real: time windows, `max_migrations_per_run`,
the re-plan loop, and concurrent execution
(`execution.max_concurrent_migrations`/`max_concurrent_per_storage`
above their default of `1`, `auto`-only, strictly FIFO). See
[`92-execute.md`](92-execute.md) and
[`../manual/28-apply.md`](../manual/28-apply.md).

`schedule.py` itself still only ever produces a strictly-sequential
*order* (see below). The concurrent executor in `execute.py` uses that
same order as a launch queue. It does not need `schedule.py` to reason
about overlapping in-flight windows. `optimize.py` (phase 6) is done:
`plan`/`apply` pick CBC or the heuristic per `solver.backend`. The MILP
backend excludes a cooldown storage as a move target, as the descent of the
heuristic does. Unlike the repair step of the heuristic, it does not exempt a
cooldown storage when it repairs a reserve violation (see
[`91-optimize.md`](91-optimize.md)).

Cooldowns and drift history are read *and written*. The (C2) per-disk pin
in `topology.py` and the per-storage target exclusion in `heuristic.py`
consume the cooldown data from `state.py`. `apply` writes a fresh cooldown
for every disk a run actually migrated and for **both** of a move's
storages (see [`15-state.md`](15-state.md), [`60-topology.md`](60-topology.md),
[`90-heuristic.md`](90-heuristic.md) and [`92-execute.md`](92-execute.md)).

Some parts of the modules that exist are still missing:

- Heuristic step 4 "polish" in `heuristic.py` (see
  [`90-heuristic.md`](90-heuristic.md)).
- In `schedule.py`: priority-2 ordering, staging, and reasoning about which pairs
  of moves could safely be *scheduled* to overlap. `schedule.py` still only ever
  produces a strictly sequential order. The concurrent *execution* of that order in
  `execute.py` is real (see above). See [`95-schedule.md`](95-schedule.md).
- The loop of `payback.py` that solves again and retries (see
  [`96-payback.md`](96-payback.md)).

## Why config.py depends on forecast.py

The semantic validation in `config.py` (`_check_forecast_window`) rejects a
`window.lookback` that is too short for the configured `forecast.model` at
startup (section 11.1). The check needs `forecast.required_range_seconds()`.
`forecast.py` in turn needs `config.ForecastConfig` for its type
signatures. `config.py` therefore defers the import to inside the
validation function, not to module level. That breaks the import cycle
that would otherwise form. Read the comment at the top of
`_check_forecast_window` in `config.py` if you touch this.

## Where to read next

- [`10-configuration.md`](10-configuration.md): how a YAML file becomes a
  validated `Config`, and where every default lives.
- [`15-state.md`](15-state.md): the dataclasses of `state.json`. Why reading
  degrades but writing raises. The real `flock()` lock, and the bug of rename
  versus in-place writing that breaks it. What `show-load`/`plan` get from the file
  today. How its cooldown data reaches `topology.py`/`heuristic.py`.
- [`20-forecasting.md`](20-forecasting.md): the Holt-Winters forecast, its
  backtest gate, and how it scales the load of a disk.
- [`30-metrics.md`](30-metrics.md): the Prometheus client and the
  `verify-metrics` checks.
- [`40-cli-and-logging.md`](40-cli-and-logging.md): command dispatch, the
  `--mode` escalation rule, and why logs go to stderr.
- [`50-pve-api.md`](50-pve-api.md): the PVE API client, why it uses `proxmoxer`,
  and facts that tests on a real cluster confirmed.
- [`60-topology.md`](60-topology.md): the join of disks, storages and groups. The
  foreign-volume accounting of section 5.1.1. The shared (C4)/(C5) evaluator. The
  cooldown pin per disk.
- [`70-loadmodel.md`](70-loadmodel.md): the blend of section 4 from raw series to
  `ℓ_d`. The `min_coverage` rejection. Why `tpmstate0`/`unusedN` are exempt from it
  but `efidisk0` is not.
- [`80-gates.md`](80-gates.md): the act/no-act verdict of section 6. How the drift
  history of `state.json` reaches it. Why the cooldowns per disk and per storage
  live in `topology.py`/`heuristic.py` instead.
- [`90-heuristic.md`](90-heuristic.md): the objective of sections 5.4/5.5 and the
  seed/repair/descend search, checked against the exact objective totals of section
  14. The destination filter of the storage cooldown and its exemption for repair.
  What "polish" still lacks.
- [`91-optimize.md`](91-optimize.md): the CBC MILP backend. Why it deliberately
  uses no scaling, and why the LP conditioning still makes it work in whole MiB. Why
  it solves the reserve in two lexicographic stages instead of one big-M objective.
  The `solver.backend` dispatch of `cli.py`: what `auto` selects, and why a CBC
  failure stops the run by default (`solver.fallback: none`).
- [`95-schedule.md`](95-schedule.md): the ordering of the moves of a target
  assignment under the transient invariant of section 8. Why `cost_m = z_d` is
  exact today (not an approximation). Why the scheduler can report a deadlock even
  when the heuristic accepts a remaining violation.
- [`96-payback.md`](96-payback.md): the cost/benefit test of section 7. The
  `headroom_src`/`headroom_dst` gap in the cost formula of the plan. Why a plan
  that repairs the reserve always passes the economic test.
- [`92-execute.md`](92-execute.md): why a completed move needs three conditions,
  not one. Why the tool waits out a VM lock instead of using a whitelist. The
  injectable `Clock`. How `_plan_group()` of `cli.py` gives `plan` and `apply` one
  shared pipeline. The time-window budget and re-plan loop of `auto` mode
  (`timewindow.py`, `cli._run_auto_group()`).
- [`93-crashrecovery.md`](93-crashrecovery.md): the startup scan of section 13 for
  a `move_disk` that a crash or a second instance left running. The cluster-wide
  read of `/cluster/tasks`, which the `flock()` of `state.json` cannot replace. How
  a UPID reaches disk *before* the move that owns it can crash the engine.
