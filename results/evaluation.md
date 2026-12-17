# RootLens evaluation - 2026-12-17 12:00

Machine: Windows-11-10.0.26300-SP0, Python 3.12.10, Intel64 Family 6 Model 183 Stepping 1, GenuineIntel

Runs: 4 (1 per scenario, shuffled, seed 7). Load: ~15 requests/s across 6 services.

**Correct root cause: 4/4**

Failure -> diagnosis: median 2.33 s, max 3.03 s
Fix approved -> recovered: median 6.96 s, max 7.50 s

| Run | Scenario | Diagnosed root | Correct | Failure -> diagnosis (s) | Fix | Fix -> recovered (s) |
|---|---|---|---|---|---|---|
| 1 | auth-crash | auth | yes | 3.03 | `rootlens-ctl restart auth` | 6.42 |
| 2 | inventory-db-pool | inventory | yes | 2.3 | `rootlens-ctl restart inventory` | 7.5 |
| 3 | payments-bad-deploy | payments | yes | 1.87 | `rootlens-ctl rollback payments --to 1.4.2` | 6.47 |
| 4 | ledger-slow-disk | ledger | yes | 2.35 | `rootlens-ctl restart ledger` | 7.45 |
