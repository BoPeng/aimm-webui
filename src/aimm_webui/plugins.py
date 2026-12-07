"""Settings > Plugins: the aimm packages one can install, and installing or removing them.

The page lists the packages of a catalog (``catalog.json``: every known aimm plugin, published
on PyPI or not), each with its latest version on PyPI and the version installed, plus any other
installed aimm plugin. It installs a package from PyPI, or from a URL for one that is not
published (e.g. ``git+https://github.com/BoPeng/aimm-facebook``), and uninstalls one.

Installing runs code, so the page manages packages only where that is meant to happen: in the
Docker image (``AIMM_DOCKER=1``, as its ``aimm`` user, who owns the installation) or when
``AIMM_WEBUI_PLUGINS=1`` says so. Elsewhere it only lists them. A change takes effect when aimm
starts again: in the Docker image aimm exits and supervisord starts it again; elsewhere the page
says to restart it.
"""

from __future__ import annotations

import importlib.util
import json
import logging
import os
import re
import signal
import subprocess
import sys
import sysconfig
import threading
import time
from dataclasses import asdict, dataclass, field
from importlib.metadata import Distribution, distributions
from pathlib import Path
from typing import Any, Dict, List, Mapping, Tuple

import requests  # type: ignore

CATALOG = Path(__file__).parent / "catalog.json"
PYPI = "https://pypi.org/pypi/{name}/json"
# seconds an answer of PyPI is kept, and a request to it may take
PYPI_TTL = 60 * 60
PYPI_TIMEOUT = 5.0
# seconds an install or uninstall may take
INSTALL_TIMEOUT = 15 * 60
# the packages this page never removes: aimm, and the page itself
PROTECTED = ("ai-marketplace-monitor", "aimm-webui")
# the entry point groups of aimm's plugins
GROUPS = (
    "ai_marketplace_monitor.marketplaces",
    "ai_marketplace_monitor.ai",
    "ai_marketplace_monitor.notification",
    "ai_marketplace_monitor.store",
    "ai_marketplace_monitor.commands",
)
# a package name, as the catalog and the install-by-name request take it
_NAME = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,99}$")
# what an install from a URL may be: an archive or a git repository, over https
_URL = re.compile(r"^(git\+)?https://[^\s;\"'<>]+$")


def can_manage() -> Tuple[bool, str]:
    """Whether this aimm may install and remove packages, and why not if it may not."""
    if os.environ.get("AIMM_DOCKER") != "1" and os.environ.get("AIMM_WEBUI_PLUGINS") != "1":
        return False, (
            "Plugins are installed from this page in aimm's Docker image. Elsewhere, install "
            "them with pip (or set AIMM_WEBUI_PLUGINS=1)."
        )
    if not os.access(sysconfig.get_paths()["purelib"], os.W_OK):
        return False, "aimm runs as a user who cannot change its installation."
    return True, ""


def can_restart() -> bool:
    """Only the Docker image starts aimm again (with supervisord) after it exits."""
    return os.environ.get("AIMM_DOCKER") == "1"


def normalize(name: str) -> str:
    """A distribution name as PyPI compares them: ``aimm_ebay`` is ``aimm-ebay``."""
    return re.sub(r"[-_.]+", "-", name).lower()


def catalog(path: Path = CATALOG) -> List[Dict[str, Any]]:
    """The known aimm packages: name, kind, summary, and a source URL for an unpublished one."""
    return list(json.loads(path.read_text(encoding="utf-8")))


def _is_plugin(dist: Distribution) -> bool:
    if normalize(dist.metadata["Name"] or "").startswith("aimm-"):
        return True
    return any(entry.group in GROUPS for entry in dist.entry_points)


def installed() -> Dict[str, str]:
    """The installed aimm packages (aimm itself and its plugins): normalized name -> version."""
    found: Dict[str, str] = {}
    for dist in distributions():
        name = normalize(dist.metadata["Name"] or "")
        if name == "ai-marketplace-monitor" or _is_plugin(dist):
            found[name] = dist.version
    return found


class PyPI:
    """The latest version of packages on PyPI, each asked at most once an hour."""

    def __init__(self: "PyPI", ttl: float = PYPI_TTL) -> None:
        self.ttl = ttl
        self._answers: Dict[str, Tuple[float, str | None]] = {}
        self._lock = threading.Lock()

    def latest(self: "PyPI", name: str) -> str | None:
        """The latest version of ``name``; None if it is not on PyPI (or PyPI cannot be reached)."""
        with self._lock:
            cached = self._answers.get(name)
        if cached is not None and time.monotonic() - cached[0] < self.ttl:
            return cached[1]
        version: str | None = None
        try:
            response = requests.get(PYPI.format(name=name), timeout=PYPI_TIMEOUT)
            if response.ok:
                version = str(response.json()["info"]["version"])
        except (requests.RequestException, ValueError, KeyError):
            version = None
        with self._lock:
            self._answers[name] = (time.monotonic(), version)
        return version


@dataclass
class Task:
    """The install or uninstall being done, or the last one."""

    # idle, running, done (installed; aimm must start again), failed, or restarting
    state: str = "idle"
    action: str = ""
    target: str = ""
    error: str = ""
    output: List[str] = field(default_factory=list)


class PluginManager:
    """Lists the packages, and installs or removes one at a time in the background."""

    def __init__(
        self: "PluginManager",
        logger: logging.Logger | None = None,
        pypi: PyPI | None = None,
        catalog_path: Path = CATALOG,
    ) -> None:
        self.logger = logger
        self.pypi = pypi or PyPI()
        self.catalog_path = catalog_path
        self.task = Task()
        self._lock = threading.Lock()

    # --- the list ---------------------------------------------------------------------------

    def listing(self: "PluginManager") -> Dict[str, Any]:
        """Every catalog package and every other installed plugin, with what is installed."""
        manage, why = can_manage()
        here = installed()
        rows: List[Dict[str, Any]] = []
        for entry in catalog(self.catalog_path):
            name = normalize(entry["name"])
            rows.append(self._row(entry, here.pop(name, None)))
        for name, version in sorted(here.items()):
            rows.append(self._row({"name": name, "kind": "plugin", "summary": ""}, version))
        return {
            "manage": manage,
            "reason": why,
            "restart": can_restart(),
            "task": asdict(self.task),
            "plugins": rows,
        }

    def _row(
        self: "PluginManager", entry: Mapping[str, Any], version: str | None
    ) -> Dict[str, Any]:
        name = normalize(entry["name"])
        source = entry.get("source")
        latest = None if source else self.pypi.latest(name)
        return {
            "name": name,
            "kind": entry.get("kind", "plugin"),
            "summary": entry.get("summary", ""),
            "homepage": entry.get("homepage", ""),
            "installed": version,
            "latest": latest,
            "on_pypi": latest is not None,
            # where an unpublished package installs from
            "source": source or "",
            "protected": name in PROTECTED,
        }

    # --- changes ----------------------------------------------------------------------------

    def install(self: "PluginManager", name: str | None = None, url: str | None = None) -> str:
        """Install a package of PyPI by name, or one from a URL; returns what is installed.

        Raises ValueError for a bad request, RuntimeError when nothing can be installed now.
        """
        if (name is None) == (url is None):
            raise ValueError("Give a package name or a URL.")
        if name is not None:
            if not _NAME.fullmatch(name):
                raise ValueError(f"{name!r} is not a package name.")
            target = normalize(name)
        else:
            assert url is not None
            target = url.strip()
            if not _URL.fullmatch(target):
                raise ValueError(
                    "Install from an https:// URL: a package archive, or git+https:// for a "
                    "git repository, e.g. git+https://github.com/BoPeng/aimm-facebook."
                )
        self._start("install", target)
        return target

    def uninstall(self: "PluginManager", name: str) -> str:
        target = normalize(name)
        if target in PROTECTED:
            raise ValueError(f"{target} is part of aimm's web UI and cannot be removed here.")
        if target not in installed():
            raise ValueError(f"{target} is not installed.")
        self._start("uninstall", target)
        return target

    def _start(self: "PluginManager", action: str, target: str) -> None:
        manage, why = can_manage()
        if not manage:
            raise RuntimeError(why)
        with self._lock:
            if self.task.state in ("running", "restarting"):
                raise RuntimeError("Another install or uninstall is in progress.")
            self.task = Task("running", action, target)
        threading.Thread(
            target=self._work, args=(action, target), daemon=True, name="aimm-plugins"
        ).start()

    def _work(self: "PluginManager", action: str, target: str) -> None:
        pip = pip_command()
        try:
            if action == "install":
                self._run([*pip, "install", target])
                if importlib.util.find_spec("playwright") is not None:
                    # a browser marketplace needs Chromium for the Playwright it brought
                    self._run([sys.executable, "-m", "playwright", "install", "chromium"])
            else:
                self._run([*pip, "uninstall", "-y", target])
        except Exception as e:
            self.task.state, self.task.error = "failed", str(e)
            self._log(logging.ERROR, f"Could not {action} {target}: {e}")
            return
        self._log(logging.INFO, f"{action.capitalize()}ed {target}.")
        if can_restart():
            self.task.state = "restarting"
            restart_later(self.logger)
        else:
            self.task.state = "done"

    def _run(self: "PluginManager", command: List[str]) -> None:
        """Run a command, keeping its last lines; raise with them when it fails."""
        process = subprocess.run(
            command,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            timeout=INSTALL_TIMEOUT,
            check=False,
        )
        lines = process.stdout.splitlines()
        self.task.output = (self.task.output + lines)[-40:]
        if process.returncode != 0:
            tail = "\n".join(lines[-5:])
            raise RuntimeError(
                f"`{' '.join(command[2:])}` exited with {process.returncode}:\n{tail}"
            )

    def _log(self: "PluginManager", level: int, message: str) -> None:
        if self.logger:
            self.logger.log(level, f"[Plugins] {message}")


def pip_command() -> List[str]:
    """Pip for aimm's Python: its own pip, else uv's (a uv environment has no pip)."""
    if importlib.util.find_spec("pip") is not None:
        return [sys.executable, "-m", "pip"]
    return ["uv", "pip", "--python", sys.executable]


def restart_later(logger: logging.Logger | None, delay: float = 2.0) -> None:
    """Stop aimm after ``delay`` seconds, as Ctrl-C does: supervisord starts it again."""
    if logger:
        logger.info("[Plugins] Restarting aimm...")
    timer = threading.Timer(delay, lambda: os.kill(os.getpid(), signal.SIGTERM))
    timer.daemon = True
    timer.start()
