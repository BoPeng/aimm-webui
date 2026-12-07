"""The config files the web UI edits: the base config, and each tenant's file.

The files are those of the engine's ``FileSource``: the base config (id ``base``) and the
tenants' files (id ``tenant:<name>``). Without tenants' files the base config is the file of
the one tenant, ``default``.

Secrets are masked on the way to the browser (``MASK``) and put back on the way in, so a page
never shows them and saving keeps them. A value that is one ``${VAR}`` reference is shown as it
is: the secret is in the environment.

A file is saved only if the configuration it makes is valid, as the engine would build it: the
base's ``[monitor]`` section, and each tenant's file laid over the base and checked against the
base's limits. The engine's watcher reads a saved file again (the web UI also asks it to,
``Engine.sync``, so the change shows at once).
"""

from __future__ import annotations

import os
import re
import sys
import tempfile
from dataclasses import dataclass
from logging import Logger
from pathlib import Path
from typing import Any, Dict, List, Mapping, Tuple

from aimm_core.config import Config
from aimm_core.engine import (
    DEFAULT_TENANT,
    FileSource,
    TenantData,
    check_tenant_sections,
    monitor_settings,
    tenant_config_data,
)
from aimm_core.utils import is_sensitive_key

from .logs import plain

if sys.version_info >= (3, 11):
    import tomllib
else:
    import tomli as tomllib

# the id of the user's own file over the base
LAYER = "config"
BASE = "base"
TENANT_PREFIX = "tenant:"
# what the browser sees in place of a secret
MASK = "<REDACTED>"

_ENV_REFERENCE = re.compile(r"^\$\{[A-Za-z_][A-Za-z0-9_]*\}$")
_SECTION_RE = re.compile(r"^\s*\[([^\]\n]+)\]\s*$")
# a one-line `key = "value"` (or 'value') assignment
_ASSIGN_RE = re.compile(
    r"^(?P<indent>\s*)(?P<key>[A-Za-z0-9_\-]+)(?P<eq>\s*=\s*)"
    r"(?P<quote>[\"'])(?P<value>[^\"'\n]*)(?P=quote)(?P<tail>.*)$"
)

# the secrets of a file, by (section, key)
SecretMap = Dict[Tuple[str, str], str]


def _replace_values(content: str, replace: Any) -> str:
    """``content`` with each one-line string assignment's value replaced by ``replace``.

    ``replace(section, key, value)`` returns the new value, or None to keep it.
    """
    out: List[str] = []
    section = ""
    for line in content.splitlines(keepends=True):
        text = line.rstrip("\r\n")
        header = _SECTION_RE.match(text)
        if header:
            section = header.group(1).strip()
        else:
            match = _ASSIGN_RE.match(text)
            new = replace(section, match["key"], match["value"]) if match else None
            if match and new is not None:
                quote = match["quote"]
                line = (
                    f"{match['indent']}{match['key']}{match['eq']}{quote}{new}{quote}"
                    f"{match['tail']}{line[len(text) :]}"
                )
        out.append(line)
    return "".join(out)


def redact(content: str) -> Tuple[str, SecretMap]:
    """The content with its secrets masked, and the secrets."""
    found: SecretMap = {}

    def mask(section: str, key: str, value: str) -> str | None:
        if not is_sensitive_key(key) or not value or value == MASK or _ENV_REFERENCE.match(value):
            return None
        found[(section, key)] = value
        return MASK

    return _replace_values(content, mask), found


def restore(content: str, found: SecretMap) -> str:
    """The content with the masks put back to the secrets they hide."""
    return _replace_values(
        content, lambda section, key, value: found.get((section, key)) if value == MASK else None
    )


@dataclass
class ConfigFile:
    id: str
    path: Path
    # the tenant whose file it is (the base: "default" when there are no tenants' files)
    tenant: str | None
    # the config under the user's own file is only read
    under_layer: bool = False

    @property
    def read_only(self: "ConfigFile") -> bool:
        """Whether the page may not change the file.

        It is the config under the user's own file (``--config``), or it exists and is not
        writable.
        """
        return self.under_layer or (self.path.is_file() and not os.access(self.path, os.W_OK))

    def info(self: "ConfigFile") -> Dict[str, Any]:
        exists = self.path.is_file()
        stat = self.path.stat() if exists else None
        return {
            "id": self.id,
            "path": str(self.path),
            "name": self.path.name,
            "kind": "base" if self.id == BASE else "layer" if self.id == LAYER else "tenant",
            "tenant": self.tenant,
            "exists": exists,
            "read_only": self.read_only,
            "mtime": stat.st_mtime if stat else None,
            "size": stat.st_size if stat else 0,
        }


def _parse(content: str) -> Dict[str, Any]:
    """TOML text as data; raises ValueError naming the error."""
    try:
        return tomllib.loads(content)
    except tomllib.TOMLDecodeError as e:
        raise ValueError(f"TOML syntax error: {e}") from e


def _read(path: Path) -> Dict[str, Any]:
    return _parse(path.read_text("utf-8")) if path.is_file() else {}


def _read_or_empty(path: Path) -> Dict[str, Any]:
    try:
        return _read(path) if path.is_file() else {}
    except Exception:  # a config that cannot be read is shown, and fixed, on the page
        return {}


class ConfigFiles:
    """The config files of a ``FileSource``: list, read, check and save them."""

    def __init__(self: "ConfigFiles", source: FileSource, logger: Logger | None = None) -> None:
        if source.base_path is None:
            raise ValueError("The web UI needs a base config file.")
        self.base: Path = source.base_path
        # the user's own file over the base (--config), if one was given
        self.layer: Path | None = source.layer_path
        self.tenant_paths = list(source.tenant_paths)
        # for config.d: the users' files are theirs to edit, not this page's
        self.source = source
        self.logger = logger
        # the secrets of each file, from its last read
        self._secrets: Dict[str, SecretMap] = {}

    def files(self: "ConfigFiles") -> List[ConfigFile]:
        if self.layer is not None:
            return [
                ConfigFile(BASE, self.base, None, under_layer=True),
                ConfigFile(LAYER, self.layer, DEFAULT_TENANT),
            ]
        # with other users (config.d), config.toml is a user only if it has items of its own
        others = bool(self.tenant_paths) or (
            bool(self.source.user_files()) and not _read_or_empty(self.base).get("item")
        )
        found = [ConfigFile(BASE, self.base, None if others else DEFAULT_TENANT)]
        found += [ConfigFile(TENANT_PREFIX + p.stem, p, p.stem) for p in self.tenant_paths]
        return found

    def get(self: "ConfigFiles", file_id: str) -> ConfigFile:
        """The file of an id; raises KeyError for an unknown id."""
        for found in self.files():
            if found.id == file_id:
                return found
        raise KeyError(f"There is no config file {file_id}.")

    def file_of(self: "ConfigFiles", tenant: str) -> ConfigFile | None:
        """The file of a tenant."""
        return next((f for f in self.files() if f.tenant == tenant), None)

    def read(self: "ConfigFiles", file_id: str) -> Tuple[str, float | None]:
        """The file's content, its secrets masked, and its modification time."""
        found = self.get(file_id)
        if not found.path.is_file():
            self._secrets[file_id] = {}
            return "", None
        content, self._secrets[file_id] = redact(found.path.read_text("utf-8"))
        return content, found.path.stat().st_mtime

    def restore(self: "ConfigFiles", file_id: str, content: str) -> str:
        return restore(content, self._secrets.get(file_id, {}))

    def validate(self: "ConfigFiles", file_id: str, content: str) -> str | None:
        """Why the file's content (masks restored) makes a wrong configuration; None if it does not."""
        found = self.get(file_id)
        try:
            self._check(found, self.restore(file_id, content))
        except Exception as e:
            return plain(str(e)).strip() or type(e).__name__
        return None

    def _check(self: "ConfigFiles", found: ConfigFile, content: str) -> None:
        """Build the configuration with ``content`` as the file; raise if it is wrong."""
        data = _parse(content)
        if self.layer is not None:
            # one configuration of two files, with none of a tenant's limits
            base = data if found.id == BASE else _read(self.base)
            layer = data if found.id == LAYER else _read(self.layer)
            merged = tenant_config_data(base, TenantData(layer))
            Config.from_dict(merged, self.logger, partial=not merged.get("item"))
            return
        if found.id == BASE:
            base = data
            tenants = {p.stem: _read(p) for p in self.tenant_paths}
            if not self.tenant_paths and base.get("item"):
                tenants[DEFAULT_TENANT] = {}
        else:
            base = _read(self.base)
            tenants = {str(found.tenant): data}
        settings = monitor_settings(base)
        for name, values in tenants.items():
            check_tenant_sections(name, values, settings)
            Config.from_dict(tenant_config_data(base, TenantData(values)), self.logger)

    def write(
        self: "ConfigFiles", file_id: str, content: str, base_mtime: float | None = None
    ) -> Tuple[float | None, str | None]:
        """Check and save the file; its new modification time, and the error if not saved.

        ``base_mtime`` is the modification time the editor read: a file changed since is not
        overwritten.
        """
        found = self.get(file_id)
        current = found.path.stat().st_mtime if found.path.is_file() else None
        if found.read_only:
            return current, f"{found.path.name} is read-only."
        if base_mtime is not None and current is not None and abs(current - base_mtime) > 0.001:
            return current, "conflict: the file changed on disk"
        content = self.restore(file_id, content)
        error = self.validate(file_id, content)
        if error is not None:
            return current, error
        _write_atomic(found.path, content)
        _, self._secrets[file_id] = redact(content)
        return found.path.stat().st_mtime, None


def _write_atomic(path: Path, content: str) -> None:
    """Write a file through a temporary file in its directory, keeping its permissions."""
    path.parent.mkdir(parents=True, exist_ok=True)
    mode = path.stat().st_mode & 0o777 if path.exists() else 0o600
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.", suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(content)
            f.flush()
            os.fsync(f.fileno())
        os.chmod(tmp, mode)
        os.replace(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def sections(content: str) -> List[Dict[str, Any]]:
    """The ``[section]`` headers of a file, with their lines and (if it parses) values.

    A line scan, so it works on a file being edited. ``line_end`` is exclusive.
    """
    lines = content.splitlines()
    headers = [
        (i, m.group(1).strip()) for i, line in enumerate(lines) if (m := _SECTION_RE.match(line))
    ]
    try:
        data: Mapping[str, Any] = tomllib.loads(content)
    except tomllib.TOMLDecodeError:
        data = {}
    found = []
    for index, (start, name) in enumerate(headers):
        node: Any = data
        for part in name.split("."):
            node = node.get(part.strip().strip('"')) if isinstance(node, dict) else None
        prefix, _, suffix = name.partition(".")
        found.append(
            {
                "name": name,
                "prefix": prefix,
                "suffix": suffix,
                "line_start": start,
                "line_end": headers[index + 1][0] if index + 1 < len(headers) else len(lines),
                "fields": (
                    {k: v for k, v in node.items() if not isinstance(v, dict)}
                    if isinstance(node, dict)
                    else {}
                ),
            }
        )
    return found
