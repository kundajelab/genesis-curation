# Deployment

Each installation has its own runtime, credentials and optional models. No shared demo account
ships with the app. By default the app listens only on loopback (127.0.0.1).

## Docker on Linux

You need Docker with Compose. The image builds the Node 24 assets and the locked Python
application. Choose an absolute runtime directory outside the checkout:

```sh
export GENESIS_RUNTIME="$HOME/projects/genesis/runtime/development"
deploy/web/manage.sh build
deploy/web/manage.sh init --username curator
deploy/web/manage.sh start
deploy/web/manage.sh doctor
```

Open http://127.0.0.1:18765, or use an SSH tunnel from your computer.

| Command or variable | Effect |
| --- | --- |
| `manage.sh stop` | Stops this installation's server and worker |
| `manage.sh cli ARGS` | Runs `genesis ARGS` inside the image |
| `GENESIS_PORT` | Changes the loopback port |
| `GENESIS_PROJECT` | Separates several Compose installations on one host |
| `GENESIS_IMAGE` | Selects the built image |

The supplied configuration is for loopback use. For public access, put your own TLS reverse
proxy in front and configure the app's exact HTTPS origin. Keep provider endpoints and keys
private.

For a native setup, see the [development guide](../development-handoff.md).

## Your API provider

Genesis supports two models, Claude Sonnet 5.5 (`claude-sonnet-5-5`, the default) and Claude
Opus 5.5 (`claude-opus-5-5`), through the Anthropic API or an OpenAI-compatible API.
Other hosted models and locally hosted models are not supported, for performance reasons;
the app refuses a live provider configured with anything else. To test, use the API.

After `init`, configure the provider. These commands ask for the prices per million tokens,
then prompt privately for the key:

```sh
read -r -p "Input USD per million tokens: " GENESIS_INPUT_PRICE
read -r -p "Output USD per million tokens: " GENESIS_OUTPUT_PRICE
deploy/web/manage.sh cli workspace --root "$GENESIS_RUNTIME" provider api --default \
  --input-price "$GENESIS_INPUT_PRICE" --output-price "$GENESIS_OUTPUT_PRICE"
deploy/web/manage.sh cli workspace --root "$GENESIS_RUNTIME" budget --limit-usd 5
```

`--model claude-opus-5-5` chooses Opus 5.5; `--model` also accepts a dated snapshot of either
model. For an OpenAI-compatible service that serves one of them, add `--protocol openai-chat` (or `openai-responses`) and `--endpoint YOUR_BASE_URL`; the
endpoint is the API base (usually ending in `/v1`), not `/chat/completions`.

Keys are stored under the runtime's `config/secrets/` with private permissions. Do not put
them in command arguments, tracked files or the browser. Setting up a provider does not send a
request to it.

The budget reserves a conservative estimate before each request, including retries. It is not
a billing report, and prices must match your account. Your provider's account limit is the
final spending control. Prompt-cache writes are counted at 1.25 times the input price, and
cache reads at the input price unless you set `--cache-read-price` to your account's
discounted rate. Records imported as local-only are never sent to a model.

`manage.sh doctor` checks the installation, and `manage.sh cli curation skills` lists the
built-in skills. Neither makes a model request. After changing the provider configuration,
restart with `manage.sh stop` and then `manage.sh start`.

## Optional web search

Archive and literature search work without extra services. Web search needs a
[SearXNG](https://docs.searxng.org/) instance with JSON output on loopback port 18888:

1. Copy `deploy/web/search-settings.example.yml` to
   `$GENESIS_RUNTIME/config/search/settings.yml`.
2. Replace its secret placeholder with your own random value.
3. Start it with `deploy/web/search.yaml`, which uses the same `GENESIS_RUNTIME`.

Follow the SearXNG documentation for configuration and permissions; engine availability
varies. When web search is missing or fails, the app records partial coverage. Do not expose
the search endpoint publicly.
