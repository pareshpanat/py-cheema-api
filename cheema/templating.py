"""Optional Jinja2 templates, in the style of ``Jinja2Templates`` in Starlette-based apps.

Install with ``pip install "py-cheema-api[templates]"``. The core package keeps working
without Jinja2; it is imported only when ``Jinja2Templates`` is created.
"""
from __future__ import annotations

import os
from typing import Any, Callable, Mapping, Optional, Sequence, Union

from .response import Background, HTMLResponse

ContextProcessor = Callable[[Any], Mapping[str, Any]]


def _import_jinja2():
    try:
        import jinja2
    except ImportError as exc:  # pragma: no cover - exercised only without the extra
        raise ImportError(
            'Jinja2Templates needs Jinja2. Install it with: pip install "py-cheema-api[templates]"'
        ) from exc
    return jinja2


class _TemplateResponse(HTMLResponse):
    """HTML response rendered from a template; keeps ``template`` and ``context`` for tests."""

    def __init__(self, template: Any, context: dict[str, Any], content: str, *, status: int = 200, headers: Any = None, media_type: Optional[str] = None, background: Optional[Background] = None):
        super().__init__(content, status=status, headers=headers, background=background)
        if media_type:
            hdrs = [(k, v) for k, v in list(self.headers or []) if k.lower() != b"content-type"]
            hdrs.append((b"content-type", _content_type(media_type)))
            self.headers = hdrs
        self.template = template
        self.context = context


def _content_type(media_type: str) -> bytes:
    if media_type.startswith("text/") and "charset" not in media_type:
        media_type = f"{media_type}; charset=utf-8"
    return media_type.encode("latin1")


# Templates whose text is not markup, where ``&amp;`` in place of ``&`` would be wrong.
_PLAIN_TEXT = (
    ".txt", ".text", ".prompt", ".md", ".rst", ".tex", ".csv", ".tsv", ".ics", ".vcf", ".json", ".js", ".css",
    ".yaml", ".yml", ".toml", ".ini", ".cfg", ".conf", ".env", ".sql", ".sh", ".py",
)


def _autoescape(name: Optional[str]) -> bool:
    """Escape values in every template but plain text ones: a reply is HTML whatever the file is called."""
    base = (name or "").lower()
    for ending in (".jinja2", ".jinja", ".j2"):
        base = base.removesuffix(ending)
    return not base.endswith(_PLAIN_TEXT)


class Jinja2Templates:
    """Render Jinja2 templates into HTML responses.

    ``url_for(name, **path_params)`` is available inside every template and resolves
    routes through the current request, so pass ``request`` to ``TemplateResponse``.

    Values are HTML-escaped, except in templates named as plain text (``.txt``, ``.md``,
    ``.csv``, ``.json``, ``.js``, ``.css`` and a few more, with or without ``.j2``). Pass
    ``autoescape=`` to decide that yourself; an ``env=`` of your own is left as it is.
    """

    def __init__(
        self,
        directory: Union[str, os.PathLike[str], Sequence[Union[str, os.PathLike[str]]], None] = None,
        *,
        env: Any = None,
        context_processors: Optional[list[ContextProcessor]] = None,
        **env_options: Any,
    ):
        jinja2 = _import_jinja2()
        if (directory is None) == (env is None):
            raise ValueError("pass exactly one of directory= or env=")
        if env is None:
            env_options.setdefault("autoescape", _autoescape)
            env = jinja2.Environment(loader=jinja2.FileSystemLoader(directory), **env_options)
        self.env = env
        self.context_processors = list(context_processors or [])
        self._install_globals(jinja2)

    def _install_globals(self, jinja2: Any):
        @jinja2.pass_context
        def url_for(context: Any, name: str, /, **path_params: Any) -> str:
            request = context.get("request")
            if request is None:
                raise RuntimeError("url_for() in a template needs request in the template context")
            return request.url_for(name, **path_params)

        @jinja2.pass_context
        def url_path_for(context: Any, name: str, /, **path_params: Any) -> str:
            request = context.get("request")
            if request is None:
                raise RuntimeError("url_path_for() in a template needs request in the template context")
            return request.url_path_for(name, **path_params)

        self.env.globals.setdefault("url_for", url_for)
        self.env.globals.setdefault("url_path_for", url_path_for)

    def get_template(self, name: str):
        return self.env.get_template(name)

    def render(self, name: str, context: Optional[Mapping[str, Any]] = None) -> str:
        return self.get_template(name).render(dict(context or {}))

    def TemplateResponse(
        self,
        request: Any,
        name: str,
        context: Optional[Mapping[str, Any]] = None,
        *,
        status_code: int = 200,
        headers: Any = None,
        media_type: Optional[str] = None,
        background: Optional[Background] = None,
    ) -> _TemplateResponse:
        merged: dict[str, Any] = {}
        for processor in self.context_processors:
            merged.update(processor(request))
        merged.update(context or {})
        merged.setdefault("request", request)
        template = self.get_template(name)
        if getattr(self.env, "is_async", False):
            raise RuntimeError("use await templates.TemplateResponseAsync(...) with an async Jinja2 environment")
        content = template.render(merged)
        return _TemplateResponse(template, merged, content, status=status_code, headers=headers, media_type=media_type, background=background)

    async def TemplateResponseAsync(
        self,
        request: Any,
        name: str,
        context: Optional[Mapping[str, Any]] = None,
        *,
        status_code: int = 200,
        headers: Any = None,
        media_type: Optional[str] = None,
        background: Optional[Background] = None,
    ) -> _TemplateResponse:
        merged: dict[str, Any] = {}
        for processor in self.context_processors:
            merged.update(processor(request))
        merged.update(context or {})
        merged.setdefault("request", request)
        template = self.get_template(name)
        if getattr(self.env, "is_async", False):
            content = await template.render_async(merged)
        else:
            content = template.render(merged)
        return _TemplateResponse(template, merged, content, status=status_code, headers=headers, media_type=media_type, background=background)
