# Code-mode harness: baseline tool loop vs. code mode A/B

This harness tests the idea from the reel. A normal agent makes one model round trip per tool step. In code mode, the agent writes one script that calls every tool, and the script runs in a sandbox.

## Files
| File | What it is |
|---|---|
| `tools.py` | 4 simulated store tools (`list_customers`, `get_orders`, `get_product`, `get_exchange_rate`) with configurable latency and deterministic data |
| `tasks.py` | 5 benchmark tasks, from 2 tool calls up to about 50, with computed correct answers and a grader |
| `agents.py` | **Mode A** `run_baseline` is the standard Messages API tool loop, running parallel tool calls concurrently. **Mode B** `run_codemode` has the model write one Python script against typed stubs, run it in the sandbox, and retry with the traceback if it fails (3 tries max) |
| `sandbox.py` / `sandbox_child.py` | Runs the script in a separate Python process with an empty env, a temp dir, and CPU/memory/file/time limits. Tool calls go back to the host over JSON-RPC pipes, so secrets never enter the sandbox. `parallel()` runs independent calls concurrently |
| `bench.py` | The A/B runner. Interleaves modes, writes `results.csv`, and prints accuracy, latency, LLM calls, tokens and cost |
| `selftest.py` | Offline check with a scripted fake model and no API key |

## Run
```bash
pip install -r requirements.txt
python selftest.py                       # offline plumbing check
export ANTHROPIC_API_KEY=sk-ant-...      # or: ant auth login
python bench.py                          # Sonnet 5.5, 5 tasks x 2 modes x 3 runs (30 runs)
python bench.py --model claude-opus-5-5 --effort high --runs 5
python bench.py --tool-latency 0.5       # simulate slower APIs
```

## What it measures
For each mode it reports wall-clock time, model round trips, input and output tokens, cost, and accuracy against the known answers.

## Limits
- The sandbox is process-level only. **It does not block network or filesystem access.** That's fine for code the model writes against fake tools. For real tools or untrusted input, run `sandbox_child.py` inside E2B, Docker with `--network none`, gVisor or Firecracker. The host and pipe protocol stay the same.
- The tools are simulated. To test real tools, replace the function bodies in `tools.py`. The schemas and stubs are generated from `REGISTRY`.
- A managed alternative to Mode B is Anthropic's programmatic tool calling: `code_execution_20260120` plus `allowed_callers` on your tools. Anthropic then hosts the sandbox.
