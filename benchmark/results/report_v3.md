# Benchmark v3 (maxx 0.3.0)

- Date: 2026-11-29
- Model: claude-sonnet-5-5 (maxx routes to claude-haiku-5-5 first, escalates on failure)
- Runs: 3 per task x 5 tasks, plus one Message Batches pass (`--batch`), tool latency 0.15s
- Machine: Intel Mac (Core i5-8210Y), macOS 14.8.9. The Mac was heavily loaded (load average 200-300) during the run.

Note: run 0 hit API timeouts/connection errors on 10 calls (network/load, not wrong answers), which pulls
accuracy below 100% for every live mode. Across runs 1-2, every codemode/maxx_cold/maxx answer was correct; the
only wrong answer was baseline returning '2441.67 EUR' instead of '2441.67' (runs 0 and 2).

```
Summary (claude-sonnet-5-5, 3 run(s), tool latency 0.15s)
mode       accuracy  median s  mean s LLM calls   tokens cache rd   cost $   $/task
-----------------------------------------------------------------------------------
baseline        67%      11.6    15.4       2.7     6588        0   0.3149  0.02099
codemode        87%       2.7     8.7       0.9      686        0   0.0470  0.00313
maxx_cold       80%       2.5     2.8       0.8      521      491   0.0038  0.00025
maxx            87%       0.8     2.1       0.3      236      164   0.0018  0.00012
maxx_batch     100%       0.0     0.0       1.0      594      491   0.0008  0.00015

Per task, median wall seconds:
  price_gbp                  baseline=5.0s  codemode=1.3s  maxx_cold=2.0s  maxx=0.3s  maxx_batch=0.0s
  eu_revenue_usd             baseline=9.8s  codemode=2.1s  maxx_cold=3.1s  maxx=0.8s  maxx_batch=0.0s
  top_us_customer            baseline=12.3s  codemode=2.7s  maxx_cold=3.3s  maxx=0.8s  maxx_batch=0.0s
  apac_distinct_products     baseline=6.4s  codemode=1.7s  maxx_cold=2.3s  maxx=0.4s  maxx_batch=0.0s
  electronics_revenue_eur    baseline=14.9s  codemode=5.5s  maxx_cold=6.1s  maxx=1.2s  maxx_batch=0.0s

maxx_cold: which model wrote the winning script: claude-haiku-5-5=12
maxx: script-cache hits 8/15
```

Raw rows: `benchmark/results_v3.csv`. Full log: `benchmark/results/bench_v3.txt`.
