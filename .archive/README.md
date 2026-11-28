# Archive (`.archive/`)

The folder name starts with a dot so Backplane's project and part lists skip it; git and GitHub still show it.

Older rev C work, kept for reference. Only the rev C main board (`boards/neurband_c/`) and flex (`boards/neurband_c_flex/`) are published; earlier board revisions are not. Nothing here is current or ordered (every fab file here has
`"order": false`).

| Folder | What it is |
|---|---|
| `mech_rev_c1/` | Rev C1 housing (2026-11-26/27): cradle, holder and lid with foam dots, its bonding jig, print plates and fit checks. Superseded by `mech/rev_c2/` |
| `build_guide_rev_c1/` | The build guide, figures and PDF manual of that rev C1 housing |
| `docs_mech/` | Mechanical design notes of the early rev C housings (`mechanical_c.md`) |
| `neurband_c_layout_scripts/` | The one-off scripts used while laying out the rev C main board. They record how it was done; the board file itself is now the source. They expect to run from `boards/neurband_c/layout/` |
| `local/` | Local-only backups (working copies, layout build backups); not in git |
