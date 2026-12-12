# Commands: aimm-webui

## Which file

- Without `--config`, the page edits `~/.aimm/config.toml`.
- With `--config FILE`, it edits `FILE`, your own file laid over `config.toml`, which it shows
  read-only. The chat edits `FILE` too.
- A file that is not writable is read-only.
- Each `--config` file is its own account, with its own database and log: the page shows
  only that account's listings and log.

## MCP

With [aimm-mcp](https://github.com/BoPeng/aimm-mcp) installed, `aimm webui` also serves
aimm's MCP server at `/mcp` (e.g. http://127.0.0.1:8467/mcp), over the same monitor and log, so
that Claude Code, Codex or another MCP client can configure aimm, read what it found, search
now or pause it. It needs aimm-mcp's own token, in `$AIMM_HOME/mcp-token` (generated the first
time, readable by you only), not the web UI's sign-in. aimm webui says where it is when it
starts, with the command to connect:

```bash
claude mcp add --transport http aimm http://127.0.0.1:8467/mcp \
  --header "Authorization: Bearer $(cat ~/.aimm/mcp-token)"
```

`--no-mcp` turns it off.

## Signing in

On 127.0.0.1 the page asks for no password: only this computer can reach it. With `--host`
set to another address (e.g. `0.0.0.0`), it asks for one:

- the username is `AIMM_WEBUI_USERNAME`, or `admin`;
- the password is `AIMM_WEBUI_PASSWORD`, or else the one in `webui-password` next to the base
  config, which aimm webui writes (readable by you only) the first time. It says where it is
  when it starts.

Behind a reverse proxy that signs users in, set `AIMM_WEBUI_AUTH` to `proxy`, `authelia`,
`authentik` or `cloudflare` (the last two need `pip install aimm-webui[jwt]`); see
`aimm_webui/proxy_auth.py` for the settings each needs.

## The browser view

aimm-browser's marketplaces use a Chromium window on the computer aimm runs on. To see it
in the web page, run aimm where a VNC server shows that window, with noVNC, and set
`AIMM_ENABLE_VNC=1` (`AIMM_NOVNC_DIR`, `AIMM_VNC_HOST` and `AIMM_VNC_PORT` say where they are).
Otherwise the Browser link says where to find the window.

## Plugins

Settings > Plugins lists aimm's packages: the known ones (`src/aimm_webui/catalog.json`), each
with its latest version on PyPI, and every installed aimm plugin, marked ☒. In aimm's Docker
image (`AIMM_DOCKER=1`) it installs a package from PyPI, upgrades or uninstalls one, or installs
one from a URL that is not on PyPI (an archive, or `git+https://` for a repository, e.g.
`git+https://github.com/BoPeng/aimm-facebook`); aimm then exits and supervisord starts it again,
with the change. Outside the image, it lists them only (install with pip), unless
`AIMM_WEBUI_PLUGINS=1` allows it there too; restart aimm after a change. aimm itself and the web
UI are never removed here.
