"""The startup banner printed once the app is ready.

``Cheema(banner=...)`` takes:

- ``None`` (the default): shown when the app is served by ``cheema run`` or ``cheema dev``
  (they set ``CHEEMA_BANNER=1``), unless logs are JSON. ``CHEEMA_BANNER=0`` turns it off, and
  ``CHEEMA_BANNER=always`` (what ``--banner`` sets) shows it with JSON logs too.
- ``False``: never. ``True``: always, with the built-in banner.
- a string: your own banner, or the path of a text file holding it.
- a function taking the app and returning the text.

Your text can use ``${app.title}``, ``${app.version}``, ``${cheema.version}``,
``${python.version}``, ``${profiles}``, ``${pid}`` and ``${startup.seconds}``.
"""

from __future__ import annotations

import os
import platform
import re
import string
from typing import Any

from .logs import LOG_FORMATS

__all__ = ["DEFAULT_BANNER", "render_banner", "should_show_banner"]

DEFAULT_BANNER = r"""
   ____ _
  / ___| |__   ___  ___ _ __ ___   __ _
 | |   | '_ \ / _ \/ _ \ '_ ` _ \ / _` |
 | |___| | | |  __/  __/ | | | | | (_| |
  \____|_| |_|\___|\___|_| |_| |_|\__,_|

 ${app.title} ${app.version} on py-cheema-api ${cheema.version}, Python ${python.version}
 profiles: ${profiles} | pid ${pid} | started in ${startup.seconds} s
"""

_TRUE = ("1", "true", "yes", "on")
_FALSE = ("0", "false", "no", "off")


class _Template(string.Template):
    idpattern = r"(?a:[a-z][a-z0-9_.]*)"
    flags = re.IGNORECASE


def should_show_banner(app: Any) -> bool:
    setting = getattr(app, "banner", None)
    if setting is False:
        return False
    if setting is not None:
        return True
    env = os.environ.get("CHEEMA_BANNER", "").strip().lower()
    if env == "always":
        return True
    return env in _TRUE and str(getattr(app, "log_format", None)).lower() not in LOG_FORMATS


def _values(app: Any) -> dict[str, str]:
    from . import __version__

    config = getattr(app, "_config", None)
    profiles = list(getattr(config, "profiles", ()) or ()) or [p for p in re.split(r"[,\s]+", os.environ.get("CHEEMA_PROFILE", "")) if p]
    info = app.startup_info if hasattr(app, "startup_info") else {}
    seconds = info.get("startup_seconds")
    return {
        "app.title": str(getattr(app, "_title", "")),
        "app.version": str(getattr(app, "_version", "")),
        "cheema.version": str(__version__),
        "python.version": platform.python_version(),
        "profiles": ", ".join(profiles) or "default",
        "pid": str(os.getpid()),
        "startup.seconds": f"{seconds:.3f}" if isinstance(seconds, (int, float)) else "?",
    }


def render_banner(app: Any) -> str:
    """The banner text for ``app``, with its placeholders filled in."""
    setting = getattr(app, "banner", None)
    if callable(setting):
        return str(setting(app) or "")
    if isinstance(setting, str):
        text = setting
        if "\n" not in setting and os.path.isfile(setting):
            with open(setting, encoding="utf-8") as fh:
                text = fh.read()
    else:
        text = DEFAULT_BANNER
    return _Template(text).safe_substitute(_values(app))
