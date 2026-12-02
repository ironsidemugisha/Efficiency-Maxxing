# Benchmark v4 (maxx 0.3.0)

- Date: 2026-12-01
- Model: claude-sonnet-5-5 (maxx routes to claude-haiku-5-5 first, escalates on failure)
- Runs: 3 per task x 5 tasks, no batch pass, tool latency 0.15s
- Machine: Intel Mac (Core i5-8210Y), macOS 14.8.9

Note: no API timeouts or errors this run. Every codemode/maxx_cold/maxx answer was correct. The only wrong
answer was baseline returning '2441.67 EUR' instead of '2441.67' on electronics_revenue_eur (run 1): right
number, rejected by the strict grader for the unit suffix. Total spend for the run: about $0.44.

```
Summary (claude-sonnet-5-5, 3 run(s), tool latency 0.15s)
mode       accuracy  median s  mean s LLM calls   tokens cache rd   cost $   $/task
-----------------------------------------------------------------------------------
baseline        93%       9.9     8.7       3.4     7882        0   0.3800  0.02533
codemode       100%       2.0     2.4       1.0      789        0   0.0539  0.00359
maxx_cold      100%       3.4     3.7       1.0      707      573   0.0052  0.00035
maxx           100%       0.8     1.7       0.3      236      205   0.0017  0.00011

Per task, median wall seconds:
  price_gbp                  baseline=2.0s  codemode=1.2s  maxx_cold=1.7s  maxx=0.3s
  eu_revenue_usd             baseline=9.9s  codemode=2.0s  maxx_cold=4.3s  maxx=0.8s
  top_us_customer            baseline=10.4s  codemode=3.3s  maxx_cold=3.4s  maxx=0.8s
  apac_distinct_products     baseline=5.9s  codemode=1.4s  maxx_cold=2.8s  maxx=0.4s
  electronics_revenue_eur    baseline=14.8s  codemode=4.2s  maxx_cold=6.8s  maxx=1.3s

maxx_cold: which model wrote the winning script: claude-haiku-5-5=15
maxx: script-cache hits 10/15
```

Raw rows: `benchmark/results_v4.csv`. Full log: `benchmark/results/bench_v4.txt`.
