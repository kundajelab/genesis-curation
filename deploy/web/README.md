# Web deployment

See [deployment instructions](../../docs/usage/deployment.md).

`manage.sh` builds and operates one Linux Compose installation. Set an absolute
`GENESIS_RUNTIME` outside Git first. The same image serves the GUI, worker and CLI.
No credentials or example records are embedded. Models run through the Anthropic API
only (Claude Opus 5.5); local model serving is not supported.
