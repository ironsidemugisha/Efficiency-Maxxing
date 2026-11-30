# Code mode vs. the baseline tool loop: real benchmark

**Run:** 2026-11-29, Claude Sonnet 5.5, 5 tasks × 2 modes × 3 runs (30 runs), simulated tools with 0.15 s latency each. Total API spend: $0.43.

## Verdict
On every task, code mode was faster, cheaper and at least as accurate. The median run took 1.9 s against 8.6 s (4.5× faster). It cost 7.0× less and used 9.9× fewer tokens. The gap grows with the number of tool calls.

## Summary
| Metric | Baseline loop | Code mode | Ratio |
|---|---|---|---|
| Graded accuracy | 13/15 (87%) | 15/15 (100%) | — |
| Accuracy on the number itself | 15/15 | 15/15 | — |
| Median wall time | 8.6 s | 1.9 s | 4.5× |
| p90 wall time | 14.1 s | 3.9 s | 3.6× |
| Mean LLM round trips | 3.4 | 1.0 | 3.4× |
| Mean tokens per task | 7,858 | 791 | 9.9× |
| Total cost (15 runs) | $0.3763 | $0.0541 | 7.0× |

## Per task (median wall time)
| Task | Tool calls | Baseline | Code mode | Speedup |
|---|---|---|---|---|
| price_gbp | 2 | 2.7 s | 1.0 s | 2.7× |
| apac_distinct_products | 7 | 5.5 s | 1.3 s | 4.2× |
| eu_revenue_usd | 19 | 9.4 s | 1.9 s | 4.9× |
| top_us_customer | 19 | 8.8 s | 2.6 s | 3.4× |
| electronics_revenue_eur | 41 | 14.7 s | 4.0 s | 3.7× |

## Why
- **Round trips.** The baseline loop pays one model call per tool step, which came to 2 to 4 calls here. Code mode always used exactly 1 call, and none needed a retry.
- **Tokens.** In the baseline loop, every tool result goes back through the model as input, about 6,700 input tokens per task on average. In code mode, the results stay inside the sandbox and only the final answer comes back, about 540 input tokens.

## Caveats
- The 2 baseline "failures" were format errors, not wrong answers. Both runs on electronics_revenue_eur answered `2441.67 EUR` and the grader wants a bare number. A looser grader would score both modes at 100%.
- The tools are simulated, with a fixed 0.15 s latency and small JSON payloads. Real APIs that are slower or return more data would most likely widen the gap. That hasn't been tested.
- The sandbox is process-level and doesn't block network or filesystem access. Before using code mode with real tools, run it in Docker `--network none`, E2B, or Anthropic's code execution tool.
- 3 runs per cell is a small sample. The direction is the same in all 15 pairs, but the exact ratios have variance.

Raw data: `results.csv`, `bench_out.txt` (same folder).

---

# Follow-up runs (2026-11-29, on the user's Mac)
Code mode answered every question correctly in all three setups. Every baseline "miss" was the same `2441.67 EUR` format error described in the caveats above. Raw CSVs are on the Mac in `~/Projects/code-mode-harness/`: `results_lat05.csv`, `results_lat15.csv`, `results_opus.csv`.

| Setup | Baseline median | Code mode median | Speedup | Baseline cost | Code mode cost | Cost ratio |
|---|---|---|---|---|---|---|
| Sonnet 5.5, tools 0.15 s, 3 runs (original) | 8.6 s | 1.9 s | 4.5× | $0.376 | $0.054 | 7.0× |
| Sonnet 5.5, tools 0.5 s, 3 runs | 11.4 s | 3.3 s | 3.5× | $0.381 | $0.053 | 7.2× |
| Sonnet 5.5, tools 1.5 s, 2 runs | 14.8 s | 6.5 s | 2.3× | $0.254 | $0.036 | 7.1× |
| Opus 5.5, tools 0.15 s, 2 runs | 12.8 s | 2.7 s | 4.7× | $0.516 | $0.066 | 7.9× |

## What changed
- **Slower tools shrink the speed lead** (4.5× → 3.5× → 2.3×). Once the tools are the bottleneck, saving model round trips matters less. Code mode still wins every task.
- **Cost and token savings stay flat at about 7× and 10×.** They depend on tool results not going back through the model, so tool latency doesn't affect them.
- **The bigger model widens the lead** (4.7×), because each model round trip skipped on Opus saves more time.
- Next lever: make sure the scripts code mode writes call `parallel()` for independent tool calls. At 1.5 s per tool call, that's where the remaining time goes.
