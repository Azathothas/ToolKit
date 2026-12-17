# SUMMARY.md

[PROGRESS.md](PROGRESS.md) carries the work order.

## 2026-12-17 Bridge 0.1.8 integration

| Area | Result | Evidence |
| --- | --- | --- |
| Checkout | Main at 705be71 plus the assembled 0.1.8 changes | TOOL-96 |
| Records | total 342  open 23  blocked 0  done 319 | INDEX.md |
| Usage | Fixed-clock replay preserved 7,451,297,180 tokens and classified 2,435,950,141 across homes | TOOL-95 |
| Documentation | 100% coverage for 117 commands and 960 examples | TOOL-96 |
| Discovery | Maximum listing size 8,171 bytes stdio and 8,189 HTTP | INT18 measurements |
| Integration | 5,444 passed, 12 skipped; the 5 baseline TLS failures are fixed (key identifiers in remote setup certificates) | `.tmp/t57/fix32/INT18-result.md`, `tests/test_fix32_tls_aki.py` |
| Next | Independent release scoring, live outage drill and open R1 recovery work | PROGRESS.md |
