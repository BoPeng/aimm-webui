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

## What it provides

- [Command `aimm webui`](commands.md): which file it uses, the MCP endpoint, signing in, the browser view, and managing plugins
