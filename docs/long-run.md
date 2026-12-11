# Long-running, low-cost autonomous execution

## Step budget

| Variable | Default | Range | Meaning |
| --- | --- | --- | --- |
| `KARRY_MAX_TOOL_STEPS` | 100 | 1–200 | Upper bound of the ReAct loop. Always bounded. |
| `KARRY_COMPACT_EVERY` | 4 | 0–200 | Tool steps between state compactions (`0` disables). |
| `KARRY_LOOP_MAX_STEPS` | 100 | 1–200 | Per-task step cap of the Plan→Execute→Verify→Fix loop (the effective cap is the smaller of this and `KARRY_MAX_TOOL_STEPS`). |
| `KARRY_LOOP_MAX_FAILURES` | 2 | 1–10 | Stop after this many consecutive failed steps or the same error repeating. |
| `KARRY_LOOP_TIMEOUT_SECONDS` | 300 | 10–3600 | Wall-clock budget for one task. |

## Plan → Execute → Verify → Fix (`agent_loop.py`)

- **Plan**: for multi-step tasks the model first calls the built-in `update_plan` tool with the goal (completion
  condition) and steps, and marks steps `done` as it goes. Simple questions skip it.
- **Verify**: every tool result is checked (`status=error`, non-zero exit code, truncated HTML, Python syntax
  errors, invalid JSON in written files) and so are code blocks in the final answer. A final answer with plan steps
  still open is sent back once.
- **Fix**: problems are returned to the model with the observation (`[自動検証] …`) so it fixes and retries instead of
  answering the user.
- **Stops**: step cap, consecutive failures, timeout. The answer then lists what finished, where it stopped and what
  to do next (`status=limit_reached`).
- **Progress**: each step emits a `progress` SSE event while the task runs (not in secret mode) and is logged.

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

## Main LLM provider

`LLM_PROVIDER` (`karry_agent.llm_client.llm_settings`) picks the model behind `AgentCore`:

```
LLM_PROVIDER=groq     # GROQ_API_KEY; model LLM_MODEL > GROQ_MODEL
LLM_PROVIDER=gemini   # GEMINI_API_KEY; model GEMINI_MODEL
LLM_PROVIDER=ollama   # OLLAMA_BASE_URL (default http://localhost:11434/v1), OLLAMA_MODEL > LLM_MODEL > llama3.1
LLM_PROVIDER=         # auto: GROQ_API_KEY / OPENAI_API_KEY -> OPENAI_BASE_URL, else Gemini
```

Groq and Ollama share `OpenAICompatibleClient`. On 429 / 413 or a connection error it switches to
Gemini when `GEMINI_API_KEY` is set (`LLM_FALLBACK=off` disables this). Ollama requests use
`OLLAMA_TIMEOUT_MS` (default 300 s) as their minimum timeout because CPU inference is slow.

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
