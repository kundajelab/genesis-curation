# Web deployment

See [deployment instructions](../../docs/usage/deployment.md).

`manage.sh` builds and operates one Linux Compose installation. Set an absolute
`GENESIS_RUNTIME` outside Git first. The same image serves the GUI, worker and CLI.
No credentials or example records are embedded. The only supported model is Claude
Opus 5.5 through a hosted API; local model serving is not supported.
