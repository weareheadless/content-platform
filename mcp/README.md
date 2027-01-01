# MCP catalog

Read [agent instructions](AGENTS.md), [field vocabulary](NORMALIZATION.md)
and [script safety](scripts/README.md). Code lives in `mcp_server/`, the
Operations UI in `web/`, and isolated regressions in `tests/`.

From this directory, with dependencies installed, use a disposable environment
with no live credentials, production mounts or network access:

```sh
MCP_DATA_DIR="$(mktemp -d)" PYTHONPATH="$PWD:$PWD/tests" python3 -m unittest discover -s tests
```
