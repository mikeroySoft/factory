# What each worker node can run

Research for #1298 (map #1297). Observed 2026-12-26 from `rocm-tank`, which is the Factory host `tank`
(`[repo."mikeroySoft/factory"] host_name = "tank"` in its host config). `ultron` was read over the
SSH alias the host config already names (`[hosts.ultron] ssh = "ultron"`). Only listing/health
endpoints were called; no generation, no cloud provider calls.

Every row below was observed directly unless marked **inferred**.

## Hosts

Two worker hosts are configured: `tank` (the machine holding the fleet config) and `ultron`
(`[hosts.ultron]`). No other `[hosts.*]` table exists in tank's `~/.config/factory/config.toml`.

| | tank | ultron |
|---|---|---|
| Hostname | `rocm-tank` | `ultron.lan` |
| OS | Linux (omarchy), x64 | macOS 27.2.1 |
| CPU / RAM | Intel i9-14900KF, 125 GiB | Apple M1 Ultra, 128 GiB unified |
| GPU memory | GPU0 34.2 GB VRAM (32.4 GB in use), GPU1 8.6 GB | shared with RAM |
| `omp` | 19.8.12 | 19.7.0 |
| `factory-prime-agent` on PATH | `~/.local/bin/factory-prime-agent` | not found |
| `~/.omp/agent/models.yml` | one provider, `rocm-local` | file absent |

## Local model endpoints

| Host | Endpoint | Server | Models served | Context size (as reported by the server) |
|---|---|---|---|---|
| tank | `http://127.0.0.1:11435/v1` | `loom-serve` (user unit `loom-serve-ornith.service`, "triage model … R9700 only", `--device=amdgpu://…`) | `ornith-ai/Ornith-1.5-35B-A3B-GGUF:Q4_K_M` (text+image in, reasoning levels none/high) | `context_length` 55296, `max_output_tokens` 55296 |
| ultron | `http://127.0.0.1:8000/v1` | `rapid-mlx serve … --enable-prefix-cache --pin-system-prompt` | `ornith-1.5-35b-a3b-mlx-8bit` (capabilities text, tools; tool parser hermes, reasoning parser qwen3) | `context_window` 262144, `max_model_len` 262144 |
| ultron | `http://127.0.0.1:8090/v1` | `mlx_lm.server` from `~/dev/mlx-router` | `mlx-community/Qwen3-4B-Instruct-2507-4bit` (launched model); also lists `ornith-ai/Ornith-1.5-35B-A3B-MLX-8bit` | not reported |
| ultron | `http://127.0.0.1:4000/v1` | `litellm` with `~/.gbrain/litellm-openrouter.yaml` | `gbrain-qwen` | not reported; by its config name this proxies OpenRouter, i.e. not a local model (**inferred**, config not read) |

Not listening:
- tank: 11434 (Ollama), 8080, 8000, 1234, 4000 all refused. The only model listener is 11435.
- ultron: 11434, 11435, 1234 refused. 8080 answers 404 on `/v1/models` and belongs to a `benito-se…`
  process, not a model server.

All model listeners on both hosts bind `127.0.0.1` only, so neither host can reach the other's
local model over the network as configured.

### Context-size mismatch on tank

Tank's `~/.omp/agent/models.yml` declares the `rocm-local` model
(`id: Ornith-1.5-35B-A3B-GGUF-Q4_K_M`, `supportsTools: true`, `reasoning: true`) with
`contextWindow: 262144`. The running server reports `context_length: 55296` for the same
endpoint. The model id also differs: models.yml uses `Ornith-1.5-35B-A3B-GGUF-Q4_K_M`, the server
lists `ornith-ai/Ornith-1.5-35B-A3B-GGUF:Q4_K_M`. Whether the server accepts the models.yml id was
not tested (it would need a generation call).

## What the host configuration sets today

Source: `~/.config/factory/config.toml` on each host (`host_config_path()` in `factory/config.py`:
`$XDG_CONFIG_HOME` or `~/.config`, then `factory/config.toml`). The role settings are the same on
both hosts except triage.

| Role | tank | ultron |
|---|---|---|
| Worker `default` | `omp -p --model anthropic/claude-opus-5-6 --cwd {cwd} @{prompt}` | same |
| Worker `chore` | same command as `default` | same |
| Review | `omp -p --no-session --model anthropic/claude-opus-5-5 {prompt}` | same |
| Manager | `omp -p --no-session --model openai-codex/gpt-6.2-sol --cwd {cwd} @{prompt}`, `rounds = 1`, `review = "escalated"` | same |
| Triage | model `ornith-ai/Ornith-1.5-35B-A3B-GGUF:Q4_K_M` at `http://127.0.0.1:11435/v1/chat/completions`, timeout 300 | model `ornith-1.5-35b-a3b-mlx-8bit` at `http://127.0.0.1:8000/v1/chat/completions`, timeout 300 |
| `claim_ttl` | `4h` | `4h` |
| Engine | `a0757c1d…` | `a0757c1d…` |

Per repository:

| Repo | tank | ultron |
|---|---|---|
| `mikeroySoft/factory` | `host_name = "tank"`, `triage_host = "tank"`, `release_host = "tank"`, `dispatch.max_active_cap = 1`, `gate.mutation_duration = 10800` | `host_name = "ultron"`, `triage_host = "tank"`, `release_host = "tank"`, `dispatch.max_active_cap = 1`, `gate.mutation_duration = 10800`, own `gate.lock`; `[defaults.gate] mutation_slots = 1` |
| `mikeroySoft/rocm-cli` | workers `default`/`chore` as above, plus a `prime` worker: `factory-prime-agent … --model openai-codex/gpt-5.6-sol`, `transcript = "omp-session"`, `version = "0.10.0"`, selected by label `harness-pilot` | not installed |
| `mikeroySoft/gpuflo`, `rocm-app`, `district` | defaults only | not installed |
| `mikeroySoft-org/benito-app` | `hosts = ["ultron"]` (not run on tank) | `host_name = "ultron"`, defaults only |

Repository `.factory.toml` files (`factory` and `factory-native` checkouts) set no `[workers]`,
`[triage]`, review or manager model: they hold gate checks, dashboard theme, `[dispatch]` and
`[manager] rounds`. `factory-native` adds `dispatch.max_active = 4`, `exit_grace = 3600`,
`budget_min = 300`, `idle_timeout = 90`, `gate.timeout = 3600`; its comments record the test
suite taking about 1750 s on ultron versus about 600 s on tank.

So: every worker, reviewer and manager on both hosts currently runs a cloud model through `omp`.
The local models are used only for triage. The `prime` worker on tank's `rocm-cli` is the one
existing example of a non-`omp` worker command with its own transcript type.

## Could not be determined from this machine

- Context sizes of the cloud models the workers use (`anthropic/claude-opus-5-6`,
  `anthropic/claude-opus-5-5`, `openai-codex/gpt-6.2-sol`, `openai-codex/gpt-5.6-sol`). They are not
  in `models.yml` (built into `omp`); reading them needs `omp`'s model registry or the provider.
- Which `omp` providers are signed in on each host, and whether those sign-ins are usable outside
  `omp`. Credentials were not inspected.
- Whether either local server actually does tool calls, how fast it generates, and how many
  parallel requests it holds. Ultron's server advertises `tools`; tank's listing does not state it
  (only tank's `models.yml` claims `supportsTools: true`). Needs generation calls.
- Why tank's server reports 55296 tokens while `models.yml` says 262144, and whether 55296 is a
  fixed limit of the deployment (GPU0 is at 32.4 of 34.2 GB) or a setting. `deployment.json` names
  only the model path; the model's own `model.json` was not read.
- Context sizes for ultron's `:8090` and `:4000` endpoints, and what `gbrain-qwen` routes to.
- Whether any other worker host exists outside tank's host config. The tailnet shows other
  machines (`rex`, two laptops) but no Factory configuration names them.
- Whether tank's second GPU (8.6 GB) is usable for a model; nothing serves from it now.
