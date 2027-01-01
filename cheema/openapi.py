from __future__ import annotations

import hashlib
import inspect
import json
import types
from collections import abc
from dataclasses import MISSING
from typing import Annotated, Any, Dict, Set, Union, get_args, get_origin
from uuid import UUID

from .coerce import is_model_type, model_params, strip_type
from .deps import Param, ParamSpec, callable_plan
from .models import (
    _COMPONENT_NAMES,
    FieldInfo,
    Model,
    _model_fields,
    component_name,
    is_optional,
    model_to_json_schema,
    type_to_schema,
)
from .pydantic_compat import is_pydantic_model_class, pydantic_model_json_schema
from .request import UploadFile
from .response_filter import wraps_model
from .routing import _segment_params, _segment_parts

# Shapes around a model that get their own schema (generic classes such as Page[Out] don't).
_WRAPPERS = (Annotated, Union, types.UnionType, list, tuple, set, frozenset, dict, abc.Sequence, abc.Iterable, abc.Collection, abc.Mapping, abc.MutableMapping)


def build_openapi(app, *, title="py-cheema-api", version="0.1.0") -> Dict[str, Any]:
    token = _COMPONENT_NAMES.set({})
    try:
        return _build_openapi(app, title=title, version=version)
    finally:
        _COMPONENT_NAMES.reset(token)


def _build_openapi(app, *, title: str, version: str) -> Dict[str, Any]:
    reuse_params = bool(getattr(app, "_openapi_reuse_parameters", False))
    problem_details = bool(getattr(app, "_problem_details", False))
    components = {"schemas": {}, "securitySchemes": {}, "parameters": {}}
    http_methods = {"GET", "POST", "PUT", "DELETE", "PATCH", "OPTIONS", "HEAD"}
    ws_docs: list[dict[str, Any]] = []
    seen: set[type] = set()
    webhooks: dict[str, Any] = {}

    def model_ref(m: type[Model]):
        seen.add(m)
        return {"$ref": f"#/components/schemas/{component_name(m)}"}

    def model_ref_any(m: type):
        if isinstance(m, type) and issubclass(m, Model):
            seen.add(m)
            return {"$ref": f"#/components/schemas/{component_name(m)}"}
        if is_pydantic_model_class(m):
            name = component_name(m)
            if name not in components["schemas"]:
                components["schemas"][name] = pydantic_model_json_schema(m)
            return {"$ref": f"#/components/schemas/{name}"}
        return _schema_for_param(m, components, seen)

    def body_schema(tp: Any) -> dict[str, Any]:
        """The schema of a body parameter. A bare ``dict`` or ``list`` is an object or an array, not a string."""
        bare = strip_type(tp)
        if bare is dict:
            return {"type": "object"}
        if bare is list:
            return {"type": "array", "items": {}}
        return model_ref_any(tp)

    def wrapped_schema(tp: Any) -> dict[str, Any]:
        """The schema of a ``response_model`` such as ``list[Out]`` or ``Out | None``."""
        while get_origin(tp) is Annotated:
            tp = get_args(tp)[0]
        origin, args = get_origin(tp), get_args(tp)
        if origin in (Union, types.UnionType):
            members = [wrapped_schema(a) for a in args if a is not type(None)]
            schema = members[0] if len(members) == 1 else {"oneOf": members}
            return {"nullable": True, "allOf": [schema]} if type(None) in args else schema
        if tp is Any:
            return {}
        if origin in (list, tuple, set, frozenset, abc.Sequence, abc.Iterable, abc.Collection):
            inner = [a for a in args if a is not Ellipsis]
            return {"type": "array", "items": wrapped_schema(inner[0]) if len(set(inner)) == 1 else {}}
        if origin in (dict, abc.Mapping, abc.MutableMapping) and len(args) == 2:
            return {"type": "object", "additionalProperties": wrapped_schema(args[1])}
        if is_pydantic_model_class(tp):
            # Nested models come back under $defs; the references point at components.
            schema = dict(pydantic_model_json_schema(tp))
            for name, nested in schema.pop("$defs", {}).items():
                components["schemas"].setdefault(name, nested)
            components["schemas"][component_name(tp)] = schema
            return {"$ref": f"#/components/schemas/{component_name(tp)}"}
        if isinstance(origin, type):
            return {"type": "object"}  # a generic class, or a container not listed above
        return _schema_for_param(tp, components, seen)

    def ensure():
        queue = list(seen)
        done = set()
        while queue:
            model = queue.pop()
            if model in done:
                continue
            done.add(model)
            if isinstance(model, type) and issubclass(model, Model):
                components["schemas"][component_name(model)] = model_to_json_schema(model)
                for _, tp in _model_fields(model).items():
                    for nested in _find_models(tp):
                        if nested not in done:
                            seen.add(nested)
                            queue.append(nested)
            elif is_pydantic_model_class(model):
                components["schemas"][component_name(model)] = pydantic_model_json_schema(model)

    paths = {}
    used_operation_ids: set[str] = set()
    for route in app._routes:
        if route.internal or not getattr(route, "include_in_schema", True):
            continue

        method_upper = route.method.upper()
        if method_upper not in http_methods:
            if method_upper == "WS":
                if route.security_schemes:
                    for name, scheme in route.security_schemes.items():
                        components["securitySchemes"][name] = scheme
                ws_docs.append(_build_ws_doc(route))
            continue

        path_item = paths.setdefault(_openapi_path(route.path), {})
        op_id = _unique_operation_id((route.operation_id or route.name), used_operation_ids)
        operation: dict[str, Any] = {"operationId": op_id, "responses": {}}

        if route.tags:
            operation["tags"] = route.tags
        if route.summary:
            operation["summary"] = route.summary
        if route.description:
            operation["description"] = route.description
        if route.security:
            operation["security"] = route.security
        if route.deprecated:
            operation["deprecated"] = True
        if route.callbacks:
            operation["callbacks"] = route.callbacks
        if route.security_schemes:
            for name, scheme in route.security_schemes.items():
                components["securitySchemes"][name] = scheme

        params = []
        form_props: dict[str, Any] = {}
        form_required: list[str] = []
        body_props: dict[str, Any] = {}
        body_required: list[str] = []
        body_media_types: set[str] = set()
        has_files = False
        request_media_type: str | None = None
        body_description: str | None = None
        body_example: Any = None
        body_examples: dict[str, Any] | None = None

        converters = _path_converters(route.path)
        documented: set[tuple[str, str]] = set()
        for p in _expand_model_params(_documented_param_specs(route), route):
            if p.kind == "param" and p.param is not None:
                explicit: Param = p.param
                kind = explicit.source
                param_name = explicit.alias or p.name
            else:
                kind = "path" if p.name in route.path_param_names else "query"
                param_name = p.name
            # The same parameter read by the handler and by a dependency is listed once.
            doc_key = ("header" if kind == "host" else kind, "host" if kind == "host" else (param_name.lower() if kind == "header" else param_name))
            if doc_key in documented:
                continue
            documented.add(doc_key)

            if p.annotation is inspect._empty or p.annotation is None:
                ann = _CONVERTER_TYPES.get(converters.get(param_name, "str"), str) if kind == "path" else str
            else:
                ann = p.annotation
            if kind in ("form", "file"):
                schema = _schema_for_param(ann, components, seen)
                if p.kind == "param" and p.param is not None and p.param.schema:
                    schema = dict(p.param.schema)
                elif p.kind == "param" and p.param is not None:
                    schema = _apply_param_constraints(schema, p.param)
                if kind == "file":
                    has_files = True
                form_props[param_name] = schema
                if _spec_required(p):
                    form_required.append(param_name)
                continue
            if kind == "body":
                schema = body_schema(ann)
                if p.kind == "param" and p.param is not None and p.param.schema:
                    schema = dict(p.param.schema)
                if p.kind == "param" and p.param is not None:
                    if p.param.description:
                        body_description = p.param.description
                    if p.param.example is not None:
                        body_example = p.param.example
                    if p.param.examples:
                        body_examples = p.param.examples
                body_props[param_name] = schema
                mt = (p.param.media_type if p.param is not None and p.param.media_type else "application/json")
                body_media_types.add(mt)
                if _spec_required(p):
                    body_required.append(param_name)
                continue
            schema = model_ref_any(ann)
            if p.kind == "param" and p.param is not None and p.param.schema:
                schema = dict(p.param.schema)
            elif p.kind == "param" and p.param is not None:
                schema = _apply_param_constraints(schema, p.param)
            in_kind = "header" if kind == "host" else kind
            pname = "host" if kind == "host" else param_name
            required = (kind == "path") or _spec_required(p)
            param_obj = {"name": pname, "in": in_kind, "required": required, "schema": schema}
            if p.kind == "param" and p.param is not None:
                if p.param.description:
                    param_obj["description"] = p.param.description
                if p.param.example is not None:
                    param_obj["example"] = p.param.example
                if p.param.examples:
                    param_obj["examples"] = p.param.examples
                if p.param.deprecated:
                    param_obj["deprecated"] = True
            params.append(_parameter_ref_or_inline(param_obj, components, reuse=reuse_params))

        if params:
            operation["parameters"] = params

        if form_props:
            request_media_type = "multipart/form-data" if has_files else "application/x-www-form-urlencoded"
            schema = {"type": "object", "properties": form_props}
            if form_required:
                schema["required"] = form_required
            operation["requestBody"] = {"required": bool(form_required), "content": {request_media_type: {"schema": schema}}}
        elif body_props:
            if len(body_props) == 1:
                only_name = next(iter(body_props.keys()))
                schema = body_props[only_name]
                required = only_name in body_required
            else:
                schema = {"type": "object", "properties": body_props}
                if body_required:
                    schema["required"] = body_required
                required = bool(body_required)
            content: dict[str, Any] = {}
            mts = body_media_types or {"application/json"}
            for mt in mts:
                content[mt] = {"schema": schema}
            request_media_type = next(iter(mts))
            operation["requestBody"] = {"required": required, "content": content}
        elif route.request_body_model is not None:
            request_media_type = "application/json"
            operation["requestBody"] = {"required": True, "content": {request_media_type: {"schema": model_ref_any(route.request_body_model)}}}
        elif route.request_body_type is not None:
            request_media_type = "application/json"
            operation["requestBody"] = {"required": True, "content": {request_media_type: {"schema": body_schema(route.request_body_type)}}}

        if "requestBody" in operation:
            if body_description:
                operation["requestBody"]["description"] = body_description
            if body_example is not None:
                for _mt, item in operation["requestBody"].get("content", {}).items():
                    item.setdefault("example", body_example)
            if body_examples:
                for _mt, item in operation["requestBody"].get("content", {}).items():
                    item.setdefault("examples", body_examples)

        if route.responses:
            for code, payload in route.responses.items():
                code_key = str(code)
                if isinstance(payload, dict):
                    operation["responses"][code_key] = payload
                else:
                    operation["responses"][code_key] = {"description": str(payload)}

        default_desc = route.response_description or "OK"
        success_code = str(route.status_code if route.status_code is not None else 200)
        if route.response_model is not None and ((isinstance(route.response_model, type) and issubclass(route.response_model, Model)) or is_pydantic_model_class(route.response_model)):
            operation["responses"][success_code] = {"description": default_desc, "content": {"application/json": {"schema": model_ref_any(route.response_model)}}}
        elif success_code not in operation["responses"]:
            operation["responses"][success_code] = {"description": default_desc}
            if route.response_model is not None and get_origin(route.response_model) in _WRAPPERS and wraps_model(route.response_model):
                schema = wrapped_schema(route.response_model)
                operation["responses"][success_code]["content"] = {"application/json": {"schema": schema}}

        if route.stream_item is not None:
            # A handler that yields: the schema is that of one line or event.
            events = route.response_class is not None and route.response_class.__name__ == "EventSourceResponse"
            media = "text/event-stream" if events else "application/x-ndjson"
            operation["responses"][success_code] = {"description": default_desc, "content": {media: {"schema": wrapped_schema(route.stream_item)}}}

        _apply_route_examples(operation, route.examples, request_media_type)

        if route.openapi_extra:
            for key, value in route.openapi_extra.items():
                operation[key] = value

        _attach_default_error_responses(operation, problem_details=problem_details)

        path_item[route.method.lower()] = operation

        if route.webhooks:
            for key, value in route.webhooks.items():
                webhooks[key] = value

    ensure()
    _install_error_schemas(components, problem_details=problem_details)
    if not components["parameters"]:
        components.pop("parameters", None)
    if not components["securitySchemes"]:
        components.pop("securitySchemes", None)

    doc: dict[str, Any] = {"openapi": "3.0.3", "info": {"title": title, "version": version}, "paths": paths, "components": components}
    if webhooks:
        doc["webhooks"] = webhooks
    if getattr(app, "openapi_version", "3.0.3") == "3.1.0":
        doc = _as_openapi_31(doc)
    if ws_docs:
        doc["x-cheema-websockets"] = ws_docs
        doc["x-cheema-websocket-conventions"] = {
            "summary": "py-cheema-api WebSocket conventions",
            "subprotocolNegotiation": "Use WebSocket.select_subprotocol() or accept_subprotocol().",
            "heartbeat": {
                "defaultPing": "cheema:ping",
                "defaultPong": "cheema:pong",
                "helpers": ["WebSocket.start_heartbeat()", "WebSocket.receive_with_idle_timeout()"],
            },
            "closeCodes": {
                "1000": "Normal Closure",
                "1001": "Going Away",
                "1008": "Policy Violation",
                "1011": "Internal Error",
                "3000-4999": "Application Defined",
            },
        }
    return doc


def _as_openapi_31(doc: dict[str, Any]) -> dict[str, Any]:
    """3.1 uses JSON Schema, where ``null`` is a type rather than ``nullable: true``."""

    def convert(node: Any) -> Any:
        if isinstance(node, list):
            return [convert(item) for item in node]
        if not isinstance(node, dict):
            return node
        out = {key: convert(value) for key, value in node.items() if not (key == "nullable" and isinstance(value, bool))}
        if node.get("nullable") is True:
            if isinstance(out.get("type"), str):
                out["type"] = [out["type"], "null"]
            else:
                out = {"anyOf": [out, {"type": "null"}]}
        return out

    result = convert(doc)
    result["openapi"] = "3.1.0"
    return result


def _find_models(tp) -> Set[type]:
    out = set()
    if isinstance(tp, type) and issubclass(tp, Model):
        out.add(tp)
    if is_pydantic_model_class(tp):
        out.add(tp)
    for a in getattr(tp, "__args__", ()) or ():
        out |= _find_models(a)
    return out


def _schema_for_param_impl(tp: Any, components: dict[str, Any], seen: set[type]):
    if tp is UploadFile:
        return {"type": "string", "format": "binary"}
    origin = get_origin(tp)
    args = get_args(tp) or ()
    if isinstance(tp, type):
        if issubclass(tp, Model):
            seen.add(tp)
            return {"$ref": f"#/components/schemas/{component_name(tp)}"}
        if is_pydantic_model_class(tp):
            name = component_name(tp)
            if name not in components["schemas"]:
                components["schemas"][name] = pydantic_model_json_schema(tp)
            return {"$ref": f"#/components/schemas/{name}"}
        if _is_typed_dict_cls(tp) or _is_dataclass_cls(tp):
            name = component_name(tp)
            if name not in components["schemas"]:
                components["schemas"][name] = type_to_schema(tp, None)
            return {"$ref": f"#/components/schemas/{name}"}
    if origin is list and args and args[0] is UploadFile:
        return {"type": "array", "items": {"type": "string", "format": "binary"}}
    if origin in (list, tuple) and args:
        return {"type": "array", "items": _schema_for_param_impl(args[0], components, seen)}
    if origin is dict and len(args) == 2:
        return {"type": "object", "additionalProperties": _schema_for_param_impl(args[1], components, seen)}
    if origin in (Union, types.UnionType) and args:
        return {"oneOf": [_schema_for_param_impl(a, components, seen) for a in args if a is not type(None)]}
    return type_to_schema(tp, None)

def _schema_for_param(tp: Any, components: dict[str, Any], seen: set[type]):
    return _schema_for_param_impl(tp, components, seen)


_NUMBER_KEYS = (("gt", "exclusiveMinimum"), ("ge", "minimum"), ("lt", "exclusiveMaximum"), ("le", "maximum"))


def _apply_param_constraints(schema: dict[str, Any], param: Param) -> dict[str, Any]:
    """Show a marker's gt/ge/lt/le/min_length/max_length/pattern in the parameter schema.

    Bounds use the same keywords as model fields (``exclusiveMinimum: <value>``).
    For a list parameter the length applies to the list and the rest to each item.
    """
    if not param.has_constraints or "$ref" in schema:
        return schema
    if isinstance(schema.get("oneOf"), list):
        variants = [_apply_param_constraints(v, param) if isinstance(v, dict) else v for v in schema["oneOf"]]
        if len(variants) == 1:
            return variants[0]
        return {**schema, "oneOf": variants}
    out = dict(schema)
    target = out
    if out.get("type") == "array" and isinstance(out.get("items"), dict):
        target = dict(out["items"])
        out["items"] = target
        if param.min_length is not None:
            out["minItems"] = param.min_length
        if param.max_length is not None:
            out["maxItems"] = param.max_length
    else:
        if param.min_length is not None:
            out["minLength"] = param.min_length
        if param.max_length is not None:
            out["maxLength"] = param.max_length
    for attr, key in _NUMBER_KEYS:
        value = getattr(param, attr)
        if value is not None:
            target[key] = value
    if param.pattern is not None:
        target["pattern"] = param.pattern
    return out


def _apply_route_examples(operation: dict[str, Any], examples: dict[str, Any] | None, request_media_type: str | None):
    if not examples:
        return

    request_examples = examples.get("request")
    if request_examples is not None and "requestBody" in operation:
        content = operation["requestBody"].setdefault("content", {})
        if isinstance(request_examples, dict) and any("/" in str(k) for k in request_examples.keys()):
            for media, data in request_examples.items():
                media_obj = content.setdefault(str(media), {})
                if isinstance(data, dict):
                    media_obj["examples"] = data
                else:
                    media_obj["example"] = data
        else:
            media = request_media_type or "application/json"
            media_obj = content.setdefault(media, {})
            if isinstance(request_examples, dict):
                media_obj["examples"] = request_examples
            else:
                media_obj["example"] = request_examples

    response_examples = examples.get("responses")
    if isinstance(response_examples, dict):
        for code, value in response_examples.items():
            code_key = str(code)
            response_obj = operation["responses"].setdefault(code_key, {"description": "Response"})
            content = response_obj.setdefault("content", {})
            if isinstance(value, dict) and any("/" in str(k) for k in value.keys()):
                for media, data in value.items():
                    media_obj = content.setdefault(str(media), {})
                    if isinstance(data, dict):
                        media_obj["examples"] = data
                    else:
                        media_obj["example"] = data
            else:
                media_obj = content.setdefault("application/json", {})
                if isinstance(value, dict):
                    media_obj["examples"] = value
                else:
                    media_obj["example"] = value

    extra = {k: v for k, v in examples.items() if k not in {"request", "responses"}}
    if extra:
        operation["x-cheema-examples"] = extra


def _build_ws_doc(route):
    op: dict[str, Any] = {"operationId": (route.operation_id or route.name), "path": _openapi_path(route.path)}
    if route.summary:
        op["summary"] = route.summary
    if route.description:
        op["description"] = route.description
    if route.tags:
        op["tags"] = route.tags
    if route.security:
        op["security"] = route.security
    if route.deprecated:
        op["deprecated"] = True
    if route.subprotocols:
        op["subprotocols"] = list(route.subprotocols)
    if route.examples:
        op["examples"] = route.examples
    if route.openapi_extra:
        for key, value in route.openapi_extra.items():
            op[key] = value

    params = []
    documented: set[tuple[str, str]] = set()
    for p in _documented_param_specs(route):
        if p.kind == "param" and p.param is not None:
            src = p.param.source
            pname = p.param.alias or p.name
            required = src == "path" or bool(p.param.required)
        else:
            src = "path" if p.name in route.path_param_names else "query"
            pname = p.name
            required = p.default is inspect._empty
        if src in ("form", "file"):
            continue
        in_kind = "header" if src == "host" else src
        pname = "host" if src == "host" else pname
        doc_key = (in_kind, pname.lower() if in_kind == "header" else pname)
        if doc_key in documented:
            continue
        documented.add(doc_key)
        ann = str if (p.annotation is inspect._empty or p.annotation is None) else p.annotation
        params.append({"name": pname, "in": in_kind, "required": required, "schema": _schema_for_param_impl(ann, {"schemas": {}}, set())})
    if params:
        op["parameters"] = params
    return op

_CONVERTER_TYPES: dict[str, Any] = {"int": int, "float": float, "uuid": UUID, "str": str, "path": str}


def _openapi_path(path: str) -> str:
    """The route path as OpenAPI writes it: ``/items/{item_id:int}`` becomes ``/items/{item_id}``."""
    if ":" not in path:
        return path
    out = []
    for seg in path.split("/"):
        out.append("".join(part if isinstance(part, str) else "{" + part[0] + "}" for part in _segment_parts(seg)))
    return "/".join(out)


def _path_converters(path: str) -> dict[str, str]:
    return {name: converter for seg in path.split("/") for name, converter in _segment_params(seg)}


def _expand_model_params(specs: list[ParamSpec], route) -> list[ParamSpec]:
    """A query, header, cookie or form model is documented as its fields."""
    out: list[ParamSpec] = []
    for spec in specs:
        model = strip_type(spec.annotation)
        if spec.kind != "param" or spec.param is None or spec.param.source not in ("query", "header", "cookie", "form") or not is_model_type(model):
            out.append(spec)
            continue
        for name, alias, ann in model_params(model):
            key = alias or name
            if spec.param.source == "header":
                key = key.replace("_", "-")
            param = Param(source=spec.param.source, alias=key, required=_field_required(model, name, ann))
            out.append(ParamSpec(name, "param", strip_type(ann), inspect._empty, param=param))
    return out


def _field_required(model: Any, name: str, ann: Any) -> bool:
    if is_pydantic_model_class(model):
        return model.model_fields[name].is_required()
    if _is_dataclass_cls(model):
        field = model.__dataclass_fields__[name]
        return field.default is MISSING and field.default_factory is MISSING
    if _is_typed_dict_cls(model):
        return name in model.__required_keys__
    default = getattr(model, name, inspect._empty)
    return (default is inspect._empty or isinstance(default, FieldInfo)) and not is_optional(ann)


def _documented_param_specs(route) -> list[ParamSpec]:
    """The parameters a route reads from the request, for the OpenAPI document.

    Besides the handler's own parameters this includes the query, path, header, cookie
    and form parameters of its dependencies (functions, ``Depends()`` classes, nested
    dependencies and ``dependencies=[...]``), in the order they are resolved. Injected
    values (``Request``, ``response: Response``, dependency results) and the request
    body model are left out; the body is documented as ``requestBody``.
    """
    out: list[ParamSpec] = []
    body_names = set(route.request_body_param_names or ())
    if route.request_body_param_name:
        body_names.add(route.request_body_param_name)
    visited: set[int] = set()

    def walk_dependency(call: Any, depth: int) -> None:
        if call is None or depth > 32 or id(call) in visited:
            return
        visited.add(id(call))
        try:
            plan = callable_plan(call)
        except Exception:  # not introspectable: nothing to document
            return
        for spec in plan:
            if spec.kind in ("request", "response"):
                continue
            if spec.kind == "dep":
                walk_dependency(spec.dep.call if spec.dep is not None else None, depth + 1)
                continue
            if spec.kind == "param" and spec.param is not None and spec.param.source == "body":
                continue
            if spec.kind == "auto" and _is_body_like(spec.annotation):
                continue
            out.append(spec)

    for spec in route.param_specs:
        if spec.kind in ("request", "response"):
            continue
        if spec.kind == "dep":
            walk_dependency(spec.dep.call if spec.dep is not None else None, 0)
            continue
        if spec.kind == "auto" and spec.name in body_names:
            continue
        out.append(spec)
    return out


def _spec_required(spec: ParamSpec) -> bool:
    """Whether the request must carry this parameter, the same rule the runtime applies."""
    if spec.kind == "param" and spec.param is not None:
        return bool(spec.param.required)
    return spec.default is inspect._empty


def _is_body_like(tp: Any) -> bool:
    if not isinstance(tp, type):
        return False
    return issubclass(tp, Model) or is_pydantic_model_class(tp) or _is_dataclass_cls(tp) or _is_typed_dict_cls(tp)


def _unique_operation_id(base: str, used: set[str]):
    candidate = base
    idx = 2
    while candidate in used:
        candidate = f"{base}_{idx}"
        idx += 1
    used.add(candidate)
    return candidate


def _parameter_ref_or_inline(param_obj: dict[str, Any], components: dict[str, Any], *, reuse: bool):
    if not reuse:
        return param_obj
    key_payload = json.dumps(param_obj, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    digest = hashlib.sha1(key_payload.encode("utf-8")).hexdigest()[:12]
    name = f"param_{digest}"
    params = components.setdefault("parameters", {})
    if name not in params:
        params[name] = param_obj
    return {"$ref": f"#/components/parameters/{name}"}

def _install_error_schemas(components: dict[str, Any], *, problem_details: bool = False):
    schemas = components.setdefault("schemas", {})
    if problem_details:
        _install_problem_schemas(schemas)
        return
    schemas.setdefault(
        "ErrorResponse",
        {
            "type": "object",
            "properties": {
                "error": {"type": "string"},
                "detail": {"type": "object"},
            },
            "required": ["error"],
        },
    )
    schemas.setdefault(
        "ValidationErrorItem",
        {
            "type": "object",
            "properties": {
                "loc": {"type": "array", "items": {"oneOf": [{"type": "string"}, {"type": "integer"}]}},
                "msg": {"type": "string"},
                "type": {"type": "string"},
                "ctx": {"type": "object"},
            },
            "required": ["loc", "msg", "type"],
        },
    )
    schemas.setdefault(
        "HTTPValidationError",
        {
            "type": "object",
            "properties": {
                "error": {"type": "string", "example": "Validation Error"},
                "detail": {
                    "type": "object",
                    "properties": {
                        "errors": {"type": "array", "items": {"$ref": "#/components/schemas/ValidationErrorItem"}}
                    },
                },
            },
            "required": ["error", "detail"],
        },
    )

def _install_problem_schemas(schemas: dict[str, Any]):
    schemas.setdefault(
        "ProblemDetails",
        {
            "type": "object",
            "description": "RFC 9457 problem details",
            "properties": {
                "type": {"type": "string", "format": "uri-reference", "default": "about:blank"},
                "title": {"type": "string"},
                "status": {"type": "integer"},
                "detail": {"type": "string"},
                "instance": {"type": "string", "format": "uri-reference"},
            },
            "required": ["type", "title", "status"],
            "additionalProperties": True,
        },
    )
    schemas.setdefault(
        "ValidationErrorItem",
        {
            "type": "object",
            "properties": {
                "loc": {"type": "array", "items": {"oneOf": [{"type": "string"}, {"type": "integer"}]}},
                "msg": {"type": "string"},
                "type": {"type": "string"},
                "ctx": {"type": "object"},
            },
            "required": ["loc", "msg", "type"],
        },
    )
    schemas.setdefault(
        "HTTPValidationProblem",
        {
            "allOf": [
                {"$ref": "#/components/schemas/ProblemDetails"},
                {
                    "type": "object",
                    "properties": {"errors": {"type": "array", "items": {"$ref": "#/components/schemas/ValidationErrorItem"}}},
                },
            ]
        },
    )

def _attach_default_error_responses(operation: dict[str, Any], *, problem_details: bool = False):
    responses = operation.setdefault("responses", {})
    if problem_details:
        responses.setdefault(
            "422",
            {
                "description": "Validation Error",
                "content": {"application/problem+json": {"schema": {"$ref": "#/components/schemas/HTTPValidationProblem"}}},
            },
        )
        responses.setdefault(
            "500",
            {
                "description": "Internal Server Error",
                "content": {"application/problem+json": {"schema": {"$ref": "#/components/schemas/ProblemDetails"}}},
            },
        )
        return
    responses.setdefault(
        "422",
        {
            "description": "Validation Error",
            "content": {"application/json": {"schema": {"$ref": "#/components/schemas/HTTPValidationError"}}},
        },
    )
    responses.setdefault(
        "500",
        {
            "description": "Internal Server Error",
            "content": {"application/json": {"schema": {"$ref": "#/components/schemas/ErrorResponse"}}},
        },
    )

def _is_typed_dict_cls(tp: Any):
    return isinstance(tp, type) and issubclass(tp, dict) and hasattr(tp, "__annotations__") and (hasattr(tp, "__required_keys__") or hasattr(tp, "__optional_keys__"))

def _is_dataclass_cls(tp: Any):
    return isinstance(tp, type) and hasattr(tp, "__dataclass_fields__")
