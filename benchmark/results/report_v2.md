# maxx upgrades: benchmark v2

**Run:** 2026-11-29 on the owner's Mac. Same 5 tasks, simulated tools with 0.15 s latency each, 3 runs × 4 modes (60 runs), plus one batch run (5 tasks). Total API spend: about $0.43, almost all of it in the baseline mode. Every run returned the correct answer (65/65).

- `baseline`: the normal tool loop (Claude Sonnet 5.5)
- `codemode`: one script written by Sonnet 5.5 (the original code mode, v1)
- `maxx_cold`: maxx API mode with the script cache off, i.e. a brand-new task. Uses Haiku 5.5 first with escalation, a cached prompt prefix, parallel() by default and tool search.
- `maxx`: the same with the script cache on. Run 1 is cold, and runs 2 and 3 reuse the saved script.
- `maxx_batch`: maxx_cold sent through the Message Batches API

## Summary
| Mode | Accuracy | Median s | Mean s | LLM calls | Tokens | Cache-read tokens | $ / task | vs baseline cost |
|---|---|---|---|---|---|---|---|---|
| baseline | 100% | 9.3 | 9.1 | 3.4 | 7,848 | 0 | $0.02499 | 1× |
| codemode (v1) | 100% | 2.1 | 2.4 | 1.0 | 786 | 0 | $0.00356 | 7× cheaper |
| **maxx_cold** | 100% | 4.0 | 3.8 | 1.0 | 692 | 573 | $0.00034 | **73× cheaper** |
| **maxx** (warm cache) | 100% | **0.7** | 1.8 | 0.3 | 218 | 205 | **$0.00011** | **227× cheaper** |
| **maxx_batch** | 100% | (189 s turnaround) | n/a | 1.0 | 749 | 491 | $0.00019 | 130× cheaper |

## Per task (median wall seconds)
| Task | baseline | codemode | maxx_cold | maxx |
|---|---|---|---|---|
| price_gbp | 3.1 | 1.2 | 1.9 | 0.3 |
| eu_revenue_usd | 9.4 | 2.1 | 4.1 | 0.7 |
| top_us_customer | 9.5 | 2.9 | 4.0 | 0.7 |
| apac_distinct_products | 6.3 | 1.4 | 2.4 | 0.4 |
| electronics_revenue_eur | 14.8 | 4.2 | 6.6 | 1.4 |

## What each optimization did
1. **Script cache:** 10 of 15 `maxx` runs hit the cache, i.e. every repeat. A hit makes 0 model calls, costs $0, and takes 0.3 to 1.4 s, all of it tool time. This is the biggest win for weekly or repeat jobs.
2. **Model routing:** Haiku 5.5 wrote the winning script in 20 of 20 cold runs, so no task ever escalated. That accounts for most of the 10× cost drop from codemode to maxx_cold.
3. **Prompt caching:** worked. About 570 of the roughly 690 tokens per cold call were cache reads, so most of the prompt was billed at the cache-read rate.
4. **Parallel by default** and 5. **tool search:** both active. Tool search sends everything here, because the store has only 4 tools; it only starts filtering at 15 or more.
6. **Batch:** 40% cheaper per task than maxx_cold, with a 189 s turnaround for the whole batch. Use it for jobs that can wait.

## The tradeoff
**maxx_cold is slower than codemode v1 on new tasks: a median of 4.0 s against 2.1 s.** Haiku 5.5 runs adaptive thinking at its default effort, which takes longer here than Sonnet writing the script directly. It is still 2.3× faster than baseline and 10× cheaper than codemode. If speed matters more than cost on new tasks, use `maxx ask --models claude-sonnet-5-5,claude-opus-5-5` to skip Haiku. Repeat tasks are the fastest of all modes either way.

## vs v1 (benchmark/results/report.md)
v1 code mode was 4.5× faster and 7× cheaper than baseline. maxx is 13× faster (median) and 227× cheaper on repeat tasks. On new tasks it is 2.3× faster and 73× cheaper.
