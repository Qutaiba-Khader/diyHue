# Entry points

Every way work enters the code. Found by `flowmap.py update`; rows whose owner starts with `manual` are added by hand (timers, queues, UI events no pattern finds) and stay.
Owner = the area or test family that exercises it. A row with `TODO` fails the gate.

| Kind | Entry | File | Owner |
|---|---|---|---|
| main | `main` | `local/hue-strips/hue_strips.py` | manual: service start, P-PROF-01, P-PROF-02, P-PROF-14 |
| http | `PUT /box {profile}` | `local/hue-strips/hue_strips.py` | manual: profiles, P-PROF-17 |
| http | `PUT /box {types}` live edit | `local/hue-strips/hue_strips.py` | manual: profiles, P-PROF-04 |
| ui | profile buttons (use, save, back, new, rename, copy, delete) | `local/hue-strips/page.html` | manual: U-PROF-01, U-PROF-02 |
| ui | marks() on every draw | `local/hue-strips/page.html` | manual: deps, C-DEP-01 |
| frame | `Box.apply` per stream frame | `local/hue-strips/hue_strips.py` | manual: deps, G-DEP-typeoff |
