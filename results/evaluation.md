# RootLens evaluation - 2026-12-17 19:56

Machine: Windows-11-10.0.26300-SP0, Python 3.12.10, Intel64 Family 6 Model 183 Stepping 1, GenuineIntel

Runs: 12 (3 per scenario, shuffled, seed 7). Load: ~15 requests/s across 6 services.

**Correct root cause: 12/12**

Failure -> diagnosis: median 2.50 s, max 2.98 s
Fix approved -> recovered: median 7.21 s, max 7.98 s

| Run | Scenario | Diagnosed root | Correct | Failure -> diagnosis (s) | Fix | Fix -> recovered (s) |
|---|---|---|---|---|---|---|
| 1 | ledger-slow-disk | ledger | yes | 2.52 | `rootlens-ctl restart ledger` | 7.92 |
| 2 | auth-crash | auth | yes | 2.9 | `rootlens-ctl restart auth` | 6.0 |
| 3 | inventory-db-pool | inventory | yes | 1.99 | `rootlens-ctl restart inventory` | 6.99 |
| 4 | auth-crash | auth | yes | 2.98 | `rootlens-ctl restart auth` | 5.98 |
| 5 | ledger-slow-disk | ledger | yes | 2.47 | `rootlens-ctl restart ledger` | 7.97 |
| 6 | inventory-db-pool | inventory | yes | 2.46 | `rootlens-ctl restart inventory` | 7.46 |
| 7 | auth-crash | auth | yes | 2.84 | `rootlens-ctl restart auth` | 7.44 |
| 8 | payments-bad-deploy | payments | yes | 2.82 | `rootlens-ctl rollback payments --to 1.4.2` | 6.92 |
| 9 | payments-bad-deploy | payments | yes | 2.41 | `rootlens-ctl rollback payments --to 1.4.2` | 6.49 |
| 10 | ledger-slow-disk | ledger | yes | 2.88 | `rootlens-ctl restart ledger` | 7.98 |
| 11 | payments-bad-deploy | payments | yes | 1.96 | `rootlens-ctl rollback payments --to 1.4.2` | 6.46 |
| 12 | inventory-db-pool | inventory | yes | 2.35 | `rootlens-ctl restart inventory` | 7.45 |
