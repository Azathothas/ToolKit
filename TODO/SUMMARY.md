# SUMMARY.md

[PROGRESS.md](PROGRESS.md) carries the work order.

## 2026-12-18 Bridge 0.1.15 installer fix

| Area | Result | Evidence |
| --- | --- | --- |
| Checkout | 0.1.15 assembled on main over released 0.1.14 at 4005c3e | TOOL-103 |
| Records | total 349  open 23  blocked 0  done 326 | INDEX.md |
| Documentation | 100% coverage | Package documentation check |
| Discovery | Eight agent tools. Maximum JSON tools result 8,022 bytes stdio and 8,040 bytes HTTP | Local listing measurements |
| Installer | Pipe-block regression fails on 0.1.14 and passes on 0.1.15 under `powershell.exe` | `tests/test_h6e.py` |
| Next | Roll out through the installer, rescore, and build 0.1.16 for issues #145 to #148 | PROGRESS.md |
