# Bug memory

| Bug | Date | What was seen | Cause | Tests | Status |
|---|---|---|---|---|---|
| B-001 | 2026-12-19 | using a profile while the values file could not be written left the old profile marked in use | op use returned before moving `active` | P-PROF-18 | fixed |
| B-002 | 2026-12-19 | an unreadable profiles file would be written over by the next change | load kept going with the same path | P-PROF-14 | fixed |
| B-003 | 2026-12-19 | with the TV app silent, or its stream going out as sent, the type's values looked live on the page | page marked only the type's own switch | C-DEP-01 | fixed |
| B-004 | 2026-12-19 | Lift row stayed grey while the TV level could not be read, though the fixed lift was in use | page rule ignored the 3 s hold | C-DEP-02 | fixed |
| B-005 | 2026-12-19 | Keep white looked live at 6500 K where it does nothing | no mark | C-DEP-03 | fixed |
| B-006 | 2026-12-19 | Follows the boards lit while no board was read (brightness untouched) | tile text did not say so | C-DEP-03 | fixed |
