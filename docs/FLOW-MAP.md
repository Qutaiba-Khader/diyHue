# Flow map — hue-strips

The stored, complete, deterministic set of this project's code paths and the checks each needs. **Update it with every code
change, run one full pass, fix, re-run until a pass is clean, stop.** Skill: `hue-strips-flowmap`.

```bash
python3 tools/flow/flowmap.py check     # the full pass. CLEAN = stop
python3 tools/flow/flowmap.py quick     # after a change: affected tests + map consistency
python3 tools/flow/flowmap.py update    # mechanical update: line numbers, skeleton rows, entries
```

<!-- TOTALS:START -->
**Last clean pass 2026-12-23 07:22:32 +0300:** 54 paths, 35 gate tests, 5 combination flows, 11 UI rules, 6 bugs remembered (0 regression tests) · lines 1412/1870 (75.5%) · branches 510/694 (73.5%) · 2 justified, 0 unjustified.
<!-- TOTALS:END -->

## Areas

| Area | Prefix | Map | Tests | Owns |
|---|---|---|---|---|
| profiles | P-PROF | [profiles.md](flow-map/profiles.md) | tests/test_hue_strips_profiles.py | class Profiles, Box.put profile branch |
| deps | G-DEP | [deps.md](flow-map/deps.md) | tests/test_hue_strips_marks.py | settings that cancel each other; page marks() |
| areas | P-AREA, P-SW | [areas.md](flow-map/areas.md) | tests/test_hue_strips_areas.py | profiles for each area, the area in use follows the stream, the area switch command |

## Entry points

[flow-map/entries.md](flow-map/entries.md) lists every way work enters the code. A path not reachable from one of them is dead
code: remove it or justify it.

## Main flows

One chain per main flow, from an entry to its visible result. Name files and symbols, not line numbers, and mark each boundary:
`[NET]` network, `[DB]` database, `[BIN]` external program, `[DEV]` device. Each boundary has a fake in the tests.

```
page button → PUT /box {profile} [NET] → Box.put → Profiles.op → Types.put → colour-types.json / colour-profiles.json [DB] → tv_spec_now type block → strips, diyHue
level: quick. Old code (before 2026-12-19) is in the ledger; everything new is covered.
```

## Critical gates

Branch coverage can pass while a sub-condition never decides anything. Each compound condition that decides what the user gets,
loses data or restarts work has a decision table: per atomic condition, a pair of inputs where only that condition changes and the
outcome changes. Tests are named `G-<GATE>-<condition>`; `flow-map/mutants.json` proves each one can fail.

| Gate | Where | Conditions | Outcome decided |
|---|---|---|---|
| PROF | Profiles.op delete / new | last, inuse, max, dupname | a profile is lost or refused |
| DEP | tv_spec_now, Box.apply, LiftFollow, prepare, philips_bri_factor | typeoff, tvsilent, assent-switch, assent-sender, follow-lift, order-lift, stale-lift, apl-order, warm-kw, boards-bri, measure | whether a setting reaches the lights |

## The update rule

Every code change, with no exceptions:

1. Add or edit the rows in `flow-map/<area>.md` and their tests for each new or changed branch, mode or edge case. Removed code
   loses its rows. A changed compound condition updates its gate table.
2. `flowmap.py check`. New gaps get a test or a justified row.
3. Clean: commit map, tests and code together. A defect found: fix it, add its path, run the full pass again. Stop at the first
   clean pass. No random rounds in place of the pass.
