# aimm-webui

The web UI of [AI Marketplace Monitor](https://github.com/BoPeng/aimm-core)
(aimm). It adds one command to aimm:

```bash
pip install aimm-webui            # and aimm-configure for the chat, aimm-mcp for /mcp
aimm webui [--config FILE] [--host 127.0.0.1] [--port 8467] [--no-mcp]
```

`aimm webui` runs the monitor exactly as `aimm run` does (the same files, database and log),
and serves a web page beside it, at http://127.0.0.1:8467 by default. On the page you can:

- edit the configuration in an editor or in forms; a file is saved only if aimm can use it,
  and the monitor uses it at once;
- chat with the configuration assistant (needs `aimm-configure`), which edits the file shown;
- follow the log as it is written;
- see every listing aimm evaluated and what it decided, filter them, and download them as CSV;
- pause and resume the monitor, and search now;
- open the pages plugins add, such as aimm-browser's browser view.

## Documentation

Setup and options: **[aimm-webui on the AI Marketplace Monitor documentation](https://ai-marketplace-monitor.readthedocs.io/en/latest/modular/aimm-webui/index.html)**.

## For plugin authors

A provider's `web_pages()` returns pages: objects with a `path` and a `title`. The page is
linked in the header and served at `/pages/<path>`; give it a `router` (a FastAPI `APIRouter`)
to serve it yourself. A provider's `form_schema()` (and a marketplace's `item_form_schema()`)
gives the fields of the form of its sections.

## Development

```bash
uv venv .venv
uv pip install -p .venv/bin/python --no-sources -e ../aimm-core -e . pytest pytest-asyncio mypy httpx
.venv/bin/python -m pytest
```

License: AGPL-3.0-or-later.
