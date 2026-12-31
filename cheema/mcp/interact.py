"""What a tool can tell the agent while it runs: progress, and questions for the agent's user.

A route (or ``@mcp.tool()`` function) takes them as dependencies::

    from cheema.mcp import Elicit, Progress, mcp_elicit, mcp_progress

    @mcp.expose()
    @app.delete("/orders/{order_id:int}")
    def cancel_order(order_id: int, ask: Elicit = Depends(mcp_elicit)):
        if not ask.confirm(f"Cancel order {order_id}?"):
            return {"cancelled": False}
        ...

The same route keeps working over plain HTTP: progress is dropped and ``confirm()`` says yes,
because there is no agent to tell or ask.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import math
import secrets
import time
from typing import Any, Callable, Optional

from ..request import Request

SCOPE_KEY = "cheema.mcp_call"
MAX_QUESTIONS = 10
MAX_QUEUED_PROGRESS = 1000
_FORM_KEYS = ("type", "title", "description", "minimum", "maximum", "minLength", "maxLength", "format", "enum", "default")
_PRIMITIVES = {"string", "number", "integer", "boolean"}
_FORMATS = {"email", "uri", "date", "date-time"}


class InputNeeded(BaseException):
    """Stops a route that asked a question the agent's user hasn't answered yet.

    It is a ``BaseException`` on purpose: an ``except Exception:`` in the route must not catch
    it and carry on as if the answer were yes.
    """


class CallState:
    """One tool call's progress token, questions and answers."""

    def __init__(self, *, progress_token: Any = None, can_ask: bool = False, answers: Optional[dict[str, Any]] = None, asked: Optional[dict[str, str]] = None, responses: Optional[dict[str, Any]] = None):
        self.progress_token = progress_token
        self.can_ask = can_ask
        self.answers: dict[str, Any] = dict(answers or {})  # key -> {"d": digest, "a": action, "c": content}
        self.asked: dict[str, str] = dict(asked or {})  # key -> digest of the question waiting for an answer
        self.responses: dict[str, Any] = dict(responses or {})
        self.emit: Optional[Callable[[dict[str, Any]], None]] = None  # set while the reply can be streamed
        self.queued: Callable[[], int] = lambda: 0
        self.last_progress: Optional[float] = None
        self.pending: Optional[tuple[str, str, dict[str, Any]]] = None  # key, digest, elicitation params
        self.refused: Optional[str] = None  # why a question couldn't be asked or answered
        self._count = 0

    def start_run(self) -> None:
        """Forget what the last run of the route asked; its answers stay."""
        self.pending = None
        self.refused = None
        self._count = 0

    @property
    def stopped(self) -> bool:
        return self.pending is not None or self.refused is not None

    # -- progress ---------------------------------------------------------------------------
    def report(self, progress: float, total: Optional[float] = None, message: Optional[str] = None) -> None:
        emit = self.emit
        if emit is None or self.progress_token is None:
            return
        value = _number(progress, "progress")
        if self.last_progress is not None and value <= self.last_progress:
            return  # the protocol needs each value to be larger than the last
        if self.queued() >= MAX_QUEUED_PROGRESS:
            return  # the client isn't keeping up; a later report carries the newer value
        self.last_progress = value
        params: dict[str, Any] = {"progressToken": self.progress_token, "progress": value}
        if total is not None:
            params["total"] = _number(total, "total")
        if message is not None:
            params["message"] = str(message)
        emit({"jsonrpc": "2.0", "method": "notifications/progress", "params": params})

    # -- questions --------------------------------------------------------------------------
    def ask(self, message: str, schema: dict[str, Any]) -> tuple[str, Optional[dict[str, Any]]]:
        """The answer's action and content, or stop the route until there is one."""
        if not self.can_ask:
            self.refused = "This action needs an answer from the user, and this MCP client can't ask for it."
            raise InputNeeded()
        self._count += 1
        if self._count > MAX_QUESTIONS:
            self.refused = f"This tool asked more than {MAX_QUESTIONS} questions, so it was stopped."
            raise InputNeeded()
        key = f"q{self._count}"
        params = {"message": str(message), "requestedSchema": schema}
        digest = _digest(params)
        answer = self.answers.get(key)
        if answer is not None and answer.get("d") == digest:
            return str(answer.get("a")), answer.get("c")
        # A reply only counts for the very question that was put: same key, text and fields.
        response = self.responses.pop(key, None)
        if response is not None and self.asked.get(key) == digest and self.answer(key, digest, response):
            return str(self.answers[key]["a"]), self.answers[key]["c"]
        self.pending = (key, digest, params)
        raise InputNeeded()

    def answer(self, key: str, digest: str, response: Any) -> bool:
        """Keep a client's reply to a question; ``False`` when it isn't a reply at all."""
        if not isinstance(response, dict) or response.get("action") not in ("accept", "decline", "cancel"):
            return False
        content = response.get("content")
        content = content if response["action"] == "accept" and isinstance(content, dict) else None
        self.answers[key] = {"d": digest, "a": response["action"], "c": content}
        return True


class Progress:
    """Tells the agent how far a tool call has got. Get one with ``Depends(mcp_progress)``."""

    def __init__(self, state: Optional[CallState]):
        self._state = state

    @property
    def enabled(self) -> bool:
        """True when the agent asked to hear about progress on this call."""
        return self._state is not None and self._state.emit is not None and self._state.progress_token is not None

    def __call__(self, progress: float, total: Optional[float] = None, message: Optional[str] = None) -> None:
        """Report ``progress`` (out of ``total``, when known) with a short ``message``.

        It doesn't block and works in ``def`` and ``async def`` routes. In an ``async def`` route
        the report goes out at the next ``await``. A value no larger than the last one is dropped,
        and nothing happens over plain HTTP or when the client didn't ask for progress.
        """
        if self._state is not None:
            self._state.report(progress, total, message)

    report = __call__


class Elicit:
    """Asks the agent's user a question. Get one with ``Depends(mcp_elicit)``.

    The first time a question is asked, the route stops there and the client is asked. When
    the answer arrives, the route runs again from the start and the question returns it. So do
    nothing that can't be repeated before the last question.
    """

    def __init__(self, state: Optional[CallState], from_agent: bool):
        self._state = state
        self.from_agent = from_agent
        """True for a call an agent made through MCP, False for a plain HTTP request."""

    @property
    def supported(self) -> bool:
        """True when a question can reach the user of the agent that made this call."""
        return self._state is not None and self._state.can_ask

    def confirm(self, message: str) -> bool:
        """True when the user accepts ``message``, False when they decline or close it.

        Over plain HTTP it is True: the caller made the request themselves. For an agent whose
        client can't ask, the call stops with a tool error, so the action doesn't happen.
        """
        if not self.from_agent:
            return True
        action, _ = self._require_state().ask(message, {"type": "object", "properties": {}})
        return action == "accept"

    def form(self, message: str, model: Any) -> Any:
        """Ask for a few values and return a ``model`` instance, or None if the user declined.

        ``model`` is a ``Model`` (or Pydantic model) of text, number, boolean and choice fields.
        Never ask for passwords, keys or card numbers: the answer passes through the client.
        Over plain HTTP it returns None; check ``from_agent`` first.
        """
        if not self.from_agent:
            return None
        state = self._require_state()
        action, content = state.ask(message, form_schema(model))
        if action != "accept":
            return None
        try:
            return _build(model, content or {})
        except Exception as exc:  # the answer is the client's text; a bad one must not run the action
            detail = getattr(exc, "detail", None)
            state.refused = f"The answer didn't match the form: {detail if detail is not None else exc}"
            raise InputNeeded() from None

    def _require_state(self) -> CallState:
        assert self._state is not None  # every request an agent makes carries one
        return self._state


def mcp_progress(req: Request) -> Progress:
    """Dependency: a ``Progress`` for this request (it does nothing over plain HTTP)."""
    call = req.scope.get(SCOPE_KEY)
    return Progress(call.get("state") if isinstance(call, dict) else None)


def mcp_elicit(req: Request) -> Elicit:
    """Dependency: an ``Elicit`` for this request."""
    call = req.scope.get(SCOPE_KEY)
    if call is None:
        return Elicit(None, from_agent=False)
    return Elicit(call.get("state"), from_agent=True)


def form_schema(model: Any) -> dict[str, Any]:
    """A model as the flat JSON Schema that elicitation forms allow."""
    if hasattr(model, "model_json_schema"):
        raw = model.model_json_schema()
    elif hasattr(model, "schema"):
        raw = model.schema()
    else:
        raise TypeError("form() takes a Model or a Pydantic model class")
    definitions = raw.get("$defs", {})
    properties: dict[str, Any] = {}
    for name, prop in (raw.get("properties") or {}).items():
        prop = _flatten(prop, definitions)
        kind = prop.get("type")
        field: dict[str, Any]
        if kind == "array":
            items = _flatten(prop.get("items") or {}, definitions)
            if items.get("type") != "string" or not items.get("enum"):
                raise ValueError(f"form field {name!r}: a list field needs a fixed set of text choices")
            field = {k: prop[k] for k in ("title", "description", "default", "minItems", "maxItems") if k in prop}
            field.update(type="array", items={"type": "string", "enum": items["enum"]})
        elif kind in _PRIMITIVES:
            field = {k: prop[k] for k in _FORM_KEYS if k in prop}
            if field.get("format") not in _FORMATS:
                field.pop("format", None)
            if field.get("default", ...) is None:
                del field["default"]
        else:
            raise ValueError(f"form field {name!r}: only text, number, boolean and choice fields can be asked for")
        properties[name] = field
    if not properties:
        raise ValueError("form() needs a model with at least one field; use confirm() for a yes or no")
    schema: dict[str, Any] = {"type": "object", "properties": properties}
    required = [n for n in raw.get("required", []) if n in properties]
    if required:
        schema["required"] = required
    return schema


def _flatten(prop: dict[str, Any], definitions: dict[str, Any]) -> dict[str, Any]:
    ref = prop.get("$ref")
    if isinstance(ref, str) and ref.startswith("#/$defs/"):
        prop = {**definitions.get(ref.rsplit("/", 1)[1], {}), **{k: v for k, v in prop.items() if k != "$ref"}}
    options = prop.get("anyOf") or prop.get("oneOf")
    if options:
        real = [o for o in options if o.get("type") != "null"]
        if len(real) == 1:
            prop = {**{k: v for k, v in prop.items() if k not in ("anyOf", "oneOf")}, **_flatten(real[0], definitions)}
    if "enum" in prop and "type" not in prop and all(isinstance(v, str) for v in prop["enum"]):
        prop = {**prop, "type": "string"}
    return prop


def _build(model: Any, content: dict[str, Any]) -> Any:
    if hasattr(model, "model_validate"):
        return model.model_validate(content)
    from ..models import compile_model_validator

    return compile_model_validator(model)(content, loc_prefix=("answer",))


def _number(value: Any, name: str) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value):
        raise ValueError(f"{name} must be a number")
    return value


def _digest(value: Any) -> str:
    text = json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False, default=str)
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


# -- requestState: what the server remembers between two rounds, kept by the client ----------

def seal_state(key: bytes, data: dict[str, Any], *, ttl: float, now: Optional[float] = None) -> str:
    payload = dict(data, exp=int((now if now is not None else time.time()) + ttl), i=secrets.token_urlsafe(9))  # i: no two alike
    body = base64.urlsafe_b64encode(json.dumps(payload, separators=(",", ":"), ensure_ascii=False).encode("utf-8")).rstrip(b"=")
    mac = base64.urlsafe_b64encode(hmac.new(key, body, hashlib.sha256).digest()).rstrip(b"=")
    return f"{body.decode('ascii')}.{mac.decode('ascii')}"


def open_state(key: bytes, sealed: Any, *, now: Optional[float] = None) -> Optional[dict[str, Any]]:
    """The data in a sealed state, or ``None`` when it was changed, has expired or isn't one."""
    if not isinstance(sealed, str) or sealed.count(".") != 1 or not sealed.isascii():
        return None
    body, mac = sealed.encode("ascii").split(b".")
    good = base64.urlsafe_b64encode(hmac.new(key, body, hashlib.sha256).digest()).rstrip(b"=")
    if not hmac.compare_digest(mac, good):
        return None
    try:
        data = json.loads(base64.urlsafe_b64decode(body + b"=" * (-len(body) % 4)))
    except (ValueError, UnicodeDecodeError):
        return None
    if not isinstance(data, dict) or not isinstance(data.get("exp"), int) or data["exp"] < (now if now is not None else time.time()):
        return None
    return data
