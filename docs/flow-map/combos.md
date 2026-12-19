# Combination flows

| ID | Flow | Factors (all mixes) | Rules | If it fails |
|---|---|---|---|---|
| C-PROF-01 | profiles | 4000 changes in a fixed order: 7 ops + edits + bad op x 5 types x good/bad names | 1..12 profiles, names differ, in use is listed, changed = real difference, a refusal changes nothing, file loads back equal | Profiles.op: the branch the failing step names |
| C-DEP-01 | type values used? | type switch x TV app answering x as-sent switch x sender (24) | page greys the type exactly when the strips get the colours as sent, always with a reason | marks().type vs tv_spec_now |
| C-DEP-02 | lift / follow | follow x order x TV level read (12) | page greys lift / follow exactly when two values give the same light | marks().lift, .follow vs LiftFollow |
| C-DEP-03 | keep white, boards | 5 warmths x briSync x boards (30) | page greys exactly when the service result does not change | marks().kw, .bri |
