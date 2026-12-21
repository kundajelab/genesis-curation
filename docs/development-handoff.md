# Development guide

Use a private workspace on your own server, and keep the checkout and the runtime separate.
Never commit credentials, databases, downloaded evidence or model weights.

## Native setup

You need Git, uv, Python 3.14 and Node 24 (with the npm version bundled with it). Install
missing system tools through your server's normal process.

```sh
mkdir -p "$HOME/projects/genesis/tmp"
cd "$HOME/projects/genesis"
export TMPDIR="$PWD/tmp"
git clone https://github.com/kundajelab/genesis-curation.git
cd genesis-curation
export GENESIS_RUNTIME="$(dirname "$PWD")/runtime/development"
uv python install 3.14.5
uv sync --frozen --extra web
uv run genesis workspace --root "$GENESIS_RUNTIME" init --username curator
uv run genesis workspace --root "$GENESIS_RUNTIME" doctor
```

`init` asks for a password and creates an empty runtime. Add a model provider (below), then
run `scripts/dev.sh`. It builds the GUI and starts the server and the worker; stopping the
script stops both. Open http://127.0.0.1:18765, or forward that port with SSH from another
computer.

`genesis sheets` needs only `uv sync`; it does not use the runtime or a provider. See
[sample sheets](usage/sample-sheets.md).

## Model provider and budget

```sh
uv run genesis workspace --root "$GENESIS_RUNTIME" provider claude --default \
  --input-price YOUR_INPUT_PRICE --output-price YOUR_OUTPUT_PRICE
uv run genesis workspace --root "$GENESIS_RUNTIME" budget --limit-usd 5
```

`provider` prompts for your API key and stores it with mode 0600 under `config/secrets/` in the
runtime. Never put a key in a tracked file. Prices are USD per million tokens for your account.
The supported models are Claude Sonnet 5.5 (`claude-sonnet-5-5`, the default) and Claude Opus
5.5 (`claude-opus-5-5`), through the Anthropic API
or an OpenAI-compatible API (`--protocol openai-chat` or `openai-responses` with `--endpoint`).
Other hosted models and locally hosted models are not supported, for performance reasons.

The budget is optional. Before each request, including retries, the app reserves a
conservative cost estimate against the limit. It is not a billing report and does not refund
failed calls. Without a budget, the app sets no spending cap, and your provider account's
limits are the only control.

## Runtime layout

| Directory | Contents |
| --- | --- |
| `config/` | Provider configuration and secrets |
| `state/` | Database and job ledger |
| `evidence/`, `exports/`, `skills/` | Durable artifacts, exports and custom skills |
| `cache/`, `tmp/`, `logs/` | Local working files |

Back up the whole runtime with the services stopped. Never publish it as a Git repository.

```sh
uv run genesis workspace --root "$GENESIS_RUNTIME" clean          # preview
uv run genesis workspace --root "$GENESIS_RUNTIME" clean --apply  # remove
```

Cleanup removes only cache and temporary files; it keeps evidence, state and keys.
It refuses to run while a worker holds the runtime lock.

## Checks

Run `scripts/check.sh` before committing. It runs ruff (lint and format), ty type checks and
every `tests/verify_*.py` program offline. These are software checks; they do not establish
biological accuracy.

See also [the CLI guide](usage/cli.md), [deployment](usage/deployment.md) and
[RNA curation](usage/rna-curation.md).
