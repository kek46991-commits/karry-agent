# Long-running, low-cost autonomous execution

## Step budget

| Variable | Default | Range | Meaning |
| --- | --- | --- | --- |
| `KARRY_MAX_TOOL_STEPS` | 100 | 1–200 | Upper bound of the ReAct loop. Always bounded. |
| `KARRY_COMPACT_EVERY` | 4 | 0–200 | Tool steps between state compactions (`0` disables). |
| `KARRY_LOOP_MAX_STEPS` | 100 | 1–200 | Per-task step cap of the Plan→Execute→Verify→Fix loop (the effective cap is the smaller of this and `KARRY_MAX_TOOL_STEPS`). |
| `KARRY_LOOP_MAX_FAILURES` | 5 | 1–10 | Stop after this many consecutive failed steps (any successful step resets the count). |
| `KARRY_LOOP_MAX_REPEATS` | 3 | 1–10 | Stop when the exact same error repeats this many times in a row (loop detection). |
| `KARRY_LOOP_TIMEOUT_SECONDS` | 300 | 10–3600 | Wall-clock budget for one task. |

## Plan → Execute → Verify → Fix (`agent_loop.py`)

- **Plan**: for multi-step tasks the model first calls the built-in `update_plan` tool with the goal (completion
  condition) and steps, and marks steps `done` as it goes. Simple questions skip it.
- **Verify**: every tool result is checked (`status=error`, non-zero exit code, truncated HTML, Python syntax
  errors, invalid JSON in written files) and so are code blocks in the final answer. A final answer with plan steps
  still open is sent back once.
- **Fix**: problems are returned to the model with the observation (`[自動検証] …`) so it fixes and retries instead of
  answering the user. A refused command or failed tool does not stop the task: the error (and the tool's `hint`) is
  logged and recorded, and the model switches to an allowed alternative or marks the step `skipped` and moves on.
  Safety refusals (overwrite confirmation, outside the workspace, secret files) are never forced another way; the
  answer lists skipped steps and recorded problems.
- **Stops**: step cap, consecutive failures, the same error repeating, timeout. The answer then lists what finished, where it stopped and what
  to do next (`status=limit_reached`).
- **Progress**: each step emits a `progress` SSE event while the task runs (not in secret mode) and is logged.

## Command policy (`tools.run_command`)

One command per call, `shell=False`, cwd = `KARRY_WORKSPACE`, environment reduced to `PATH`/`LANG`/`HOME`, output capped
at 20,000 chars, timeout up to `KARRY_COMMAND_MAX_TIMEOUT` (default 120 s, max 600; also applies to `run_local_script`).

- Allowed: read/inspect (`ls`, `find`, `grep`, `rg`, `cat`, `head`, `tail`, `wc`, `diff`, `stat`, `jq`, …), file work inside
  the workspace (`mkdir`, `touch`, `cp`, `mv`, `rm`, `rmdir`, `tar`, `zip`, `unzip`, `gzip`), development (`git`, `python`,
  `pytest`, `ruff`, `node`, `npm`, `pip list/show/freeze/check`).
- Refused with a reason, `error_type=command_not_allowed` and a `hint` naming alternatives: shell operators, shells,
  `sudo`, network clients (`curl`, `wget`, `ssh`), `/proc` `/sys` `/dev` and secret files, file changes outside the workspace
  or deleting the workspace itself, `find -exec/-delete`, `git push/clean/config`, `git reset --hard`, `git -c`, `pip install`.
- This is accident prevention, not an OS sandbox (Python can run arbitrary code); isolate the container for untrusted use.

## State compaction

`AgentCore._run` keeps the Gemini `contents` small:

1. Every `KARRY_COMPACT_EVERY` steps, all model/function-response pairs except the latest
   `KEEP_RECENT_STEPS` (2) are replaced by one user message: the original prompt (and images)
   plus `state_digest(trace)`.
2. `state_digest` is capped at `DIGEST_CHAR_BUDGET` (4000 chars). The newest steps keep the most
   detail (arguments ≤200 chars, observation ≤600 chars); older steps collapse to
   `tool×count` counters.
3. The full `trace` (execution monitor, SSE, audit) is never truncated — only the model prompt is.

With the defaults the prompt holds at most `1 + 2 × (2 + 4 − 1) = 11` content entries regardless of
how many steps run. `AgentMetrics.compactions` reports how often this happened.

## Low-cost providers for intermediate steps

```
KARRY_LIGHT_PROVIDER=groq        # or deepseek
GROQ_API_KEY=...                 # or DEEPSEEK_API_KEY
KARRY_LIGHT_MODEL=               # optional; defaults: llama-3.3-70b-versatile / deepseek-chat
```

Routing (`karry_agent.light_llm.LightProvider`, OpenAI-compatible `/chat/completions`):

- **Gemini**: the first step (planning, multimodal input) and the final answer.
- **Light provider**: after a tool step, decides the next tool call(s) from the user request and the
  compact digest. When it answers without a tool call, Gemini writes the final answer from the digest
  with tools disabled.
- Fails closed to Gemini on missing/placeholder keys, HTTP errors, timeouts (30 s), unknown tool
  names, malformed arguments, or an exact repeat of the previous step's calls.
- Never used in private mode, secret chat, or when images are attached.
- Only read-only tools are exposed to it; tools matching
  `write|append|deploy|command|script|generate|add_|delete|create|send|publish|evolution|clone`
  stay Gemini-only.
- The request text is passed through `mask_secrets` before leaving the server.

`AgentMetrics.light_api_calls` / `light_tokens` show how much work moved off Gemini.
