# UI and owner rules

| ID | Rule | Where it came from | Checks | If it fails |
|---|---|---|---|---|
| U-PROF-01 | every change the page asks for is one the service takes; the page's limits are the service's | build 2026-12-19 | op names from page.html against Profiles.op, PROFILE_MAX, PROFILE_NAME_MAX | pf() calls in page.html |
| U-PROF-02 | delete asks first; closed for the last profile and the one in use | coordinator 2026-12-19: "Delete asks for confirmation on the page and can never delete the last profile" | confirm text, disabled rule | pfClick, drawPf |
| U-PROF-03 | a name the owner types is shown as text, never run as page code | build 2026-12-19 | every name in the list goes through esc() | drawPf |
| U-DEP-01 | every grey mark comes from marks() and carries a reason starting with the cross | owner 2026-12-19: "الخيارات الي تتاثر ببعضها او تعمل disable لبعضها ... لفة شاملة"; rule: dead options marked | draw() wiring strings, 7 reasons | draw(), marks() |
| U-DEP-02 | switches that need something else say so | same order | keepalive, numbers, as-sent tile, Dolby Vision tile | show() |
| U-DEP-03 | the follow mark shows only for the type playing while a stream runs | sweep 2026-12-19 | marks() for another type / no stream | marks() stale rule |
