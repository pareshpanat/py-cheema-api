from __future__ import annotations

import hashlib
import inspect
import json
import re
import types
from collections import abc
from dataclasses import MISSING
from typing import Annotated, Any, Callable, Dict, Set, Union, get_args, get_origin
from uuid import UUID

from .coerce import is_body_type, is_model_type, model_params, strip_type
from .deps import (
    _BODY_METHODS,
    Param,
    ParamSpec,
    _is_list_annotation,
    _without_annotated,
    callable_plan,
)
from .logs import log_event
from .models import (
    _COMPONENT_NAMES,
    _PYDANTIC_REF,
    FieldInfo,
    Model,
    _model_fields,
    component_name,
    container_schema,
    is_optional,
    model_to_json_schema,
    schema_name,
    type_to_schema,
)
from .pydantic_compat import is_pydantic_model_class, pydantic_model_json_schema
from .request import UploadFile
from .response_filter import wraps_model
from .routing import _segment_params, _segment_parts

# Shapes around a model that get their own schema (generic classes such as Page[Out] don't).
_WRAPPERS = (Annotated, Union, types.UnionType, list, tuple, set, frozenset, dict, abc.Sequence, abc.Iterable, abc.Collection, abc.Mapping, abc.MutableMapping)


_SCHEMA_REF = "#/components/schemas/"


class _PydanticSchemas:
    """Adds pydantic models to the document's schemas, with the models inside them."""

    def __init__(self, schemas: dict[str, Any], names: dict[Any, str]):
        self.schemas = schemas
        self.names = names  # shared with component_name(), so a Model can't take one of these names
        self.found: dict[tuple[type, bool], str] = {}

    def ref(self, cls: type, *, reply: bool = False) -> dict[str, Any]:
        """A reference to the model's schema. A ``reply`` is sent by field name, a body is read by alias."""
        name = self.found.get((cls, reply))
        if name is None:
            name = self.found[(cls, reply)] = self._add(cls, reply)
        return {"$ref": _SCHEMA_REF + name}

    def _add(self, cls: Any, reply: bool) -> str:
        try:
            top, parts = self._read(cls, by_alias=True)
            renamed: set[str] = set()
            if reply and not cls.model_config.get("serialize_by_alias"):
                by_alias = parts
                top, parts = self._read(cls, by_alias=False)
                renamed = {name for name, schema in parts.items() if by_alias.get(name) != schema}
                while more := {name for name, schema in parts.items() if name not in renamed and _refs(schema) & renamed}:
                    renamed |= more
        except Exception as exc:  # a field that has no JSON schema, such as a plain class
            log_event("openapi.no_schema", level=30, model=cls.__name__, error_message=str(exc))
            top, renamed = schema_name(cls.__name__), set()
            parts = {top: {"type": "object", "title": cls.__name__}}
        # Another model may already have the name. Which one a name is for shows in its schema, and that
        # holds names too, so look again until nothing changes.
        names = {name: schema_name(name) + ("_reply" if name in renamed else "") for name in parts}
        tries = dict.fromkeys(parts, 1)
        bases = dict(names)
        settled = False
        while not settled:
            settled = True
            for name, schema in parts.items():
                if not self._free(names[name], _renamed(schema, names)):
                    if tries[name] == 1 and name == top:
                        bases[name] = re.sub(r"[^A-Za-z0-9_.-]+", "_", f"{cls.__module__}.{cls.__qualname__}")
                        names[name] = bases[name] if bases[name] != names[name] else f"{names[name]}_2"
                    else:
                        names[name] = f"{bases[name]}_{tries[name] + 1}"
                    tries[name] += 1
                    settled = False
        for name, schema in parts.items():
            self.schemas[names[name]] = _renamed(schema, names)
            self.names[("pydantic", names[name])] = names[name]
        return names[top]

    def _read(self, cls: Any, *, by_alias: bool) -> tuple[str, dict[str, Any]]:
        """The name of the model's own schema, and that schema with those of the models inside it."""
        schema = dict(pydantic_model_json_schema(cls, by_alias=by_alias))
        parts = dict(schema.pop("$defs", {}))
        reference = schema.get("$ref")
        if isinstance(reference, str) and reference.removeprefix(_SCHEMA_REF) in parts:
            return reference.removeprefix(_SCHEMA_REF), parts  # a model that holds itself
        name = schema_name(cls.__name__)
        while name in parts:
            name += "_"
        return name, {name: schema, **parts}

    def _free(self, name: str, schema: dict[str, Any]) -> bool:
        if ("pydantic", name) in self.names:
            return self.schemas[name] == schema
        return name not in self.schemas and name not in self.names.values()


def _refs(schema: Any) -> set[str]:
    """The names of the schemas that ``schema`` refers to."""
    if isinstance(schema, list):
        return set().union(*map(_refs, schema)) if schema else set()
    if not isinstance(schema, dict):
        return set()
    found = {value.removeprefix(_SCHEMA_REF) for key, value in schema.items() if key == "$ref" and isinstance(value, str)}
    return found.union(*map(_refs, schema.values()))


def _renamed(schema: Any, names: dict[str, str]) -> Any:
    """``schema`` with its references, and a discriminator's mapping, pointing at the new names."""
    def new(value: Any) -> Any:
        if isinstance(value, str) and value.startswith(_SCHEMA_REF):
            return _SCHEMA_REF + names.get(value.removeprefix(_SCHEMA_REF), value.removeprefix(_SCHEMA_REF))
        return _renamed(value, names)

    if isinstance(schema, list):
        return [_renamed(item, names) for item in schema]
    if not isinstance(schema, dict):
        return schema
    return {
        key: new(value) if key == "$ref" else {k: new(v) for k, v in value.items()} if key == "mapping" and isinstance(value, dict) else _renamed(value, names)
        for key, value in schema.items()
    }


def build_openapi(app, *, title="py-cheema-api", version="0.1.0") -> Dict[str, Any]:
    names: dict[Any, str] = {}
    schemas: dict[str, Any] = {}
    pydantic = _PydanticSchemas(schemas, names)
    token = _COMPONENT_NAMES.set(names)
    pydantic_token = _PYDANTIC_REF.set(pydantic.ref)
    try:
        return _build_openapi(app, title=title, version=version, schemas=schemas, names=names, pydantic=pydantic)
    finally:
        _PYDANTIC_REF.reset(pydantic_token)
        _COMPONENT_NAMES.reset(token)


def _build_openapi(app, *, title: str, version: str, schemas: dict[str, Any], names: dict[Any, str], pydantic: _PydanticSchemas) -> Dict[str, Any]:
    reuse_params = bool(getattr(app, "_openapi_reuse_parameters", False))
    problem_details = bool(getattr(app, "_problem_details", False))
    typed_params = bool(getattr(app, "typed_params", False))
    components: dict[str, Any] = {"schemas": schemas, "securitySchemes": {}, "parameters": {}}
    http_methods = {"GET", "POST", "PUT", "DELETE", "PATCH", "OPTIONS", "HEAD"}
    ws_docs: list[dict[str, Any]] = []
    seen: set[type] = set()
    webhooks: dict[str, Any] = {}

    def model_ref_any(m: type):
        return _schema_for_param(m, components, seen)

    def body_schema(tp: Any, param: Param | None) -> dict[str, Any]:
        """The schema of a body parameter."""
        if param is not None and param.schema:
            return dict(param.schema)
        schema = model_ref_any(tp)
        # Only these are checked against the marker's limits.
        if param is not None and schema.get("type") in ("string", "integer", "number", "array"):
            schema = _apply_param_constraints(schema, param)
        return schema

    def wrapped_schema(tp: Any) -> dict[str, Any]:
        """The schema of a ``response_model`` such as ``list[Out]`` or ``Out | None``."""
        while get_origin(tp) is Annotated:
            tp = get_args(tp)[0]
        origin, args = get_origin(tp), get_args(tp)
        if origin in (Union, types.UnionType):
            members = [wrapped_schema(a) for a in args if a is not type(None)]
            schema = members[0] if len(members) == 1 else {"anyOf": members}
            return {"nullable": True, "allOf": [schema]} if type(None) in args else schema
        if tp is Any:
            return {}
        if origin in (list, tuple, set, frozenset, abc.Sequence, abc.Iterable, abc.Collection):
            inner = [a for a in args if a is not Ellipsis]
            return {"type": "array", "items": wrapped_schema(inner[0]) if len(set(inner)) == 1 else {}}
        if origin in (dict, abc.Mapping, abc.MutableMapping) and len(args) == 2:
            return {"type": "object", "additionalProperties": wrapped_schema(args[1])}
        if is_pydantic_model_class(tp):
            return pydantic.ref(tp, reply=True)
        if isinstance(origin, type):
            return {"type": "object"}  # a generic class, or a container not listed above
        return _schema_for_param(tp, components, seen)

    def ensure():
        """Add the schema of every class that was referred to, and of the models inside those."""
        for model in list(seen):
            component_name(model)
        done: set[Any] = set()
        while waiting := [cls for cls in names if cls not in done]:
            for cls in waiting:
                done.add(cls)
                if not isinstance(cls, type):
                    continue
                name = names[cls]
                if issubclass(cls, Model):
                    schemas[name] = model_to_json_schema(cls)
                    for tp in _model_fields(cls).values():
                        for nested in _find_models(tp):
                            component_name(nested)
                elif name not in schemas:
                    schemas[name] = type_to_schema(cls, None)

    paths: dict[str, Any] = {}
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
        if route.method.lower() in path_item:
            # {id:int} and {id} are one path here, and a document has room for one of them.
            log_event("openapi.route_left_out", level=30, method=route.method, path=route.path, documented_as=_openapi_path(route.path))
            continue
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
        has_files = False
        request_media_type: str | None = None
        body_description: str | None = None
        body_example: Any = None
        body_examples: dict[str, Any] | None = None

        converters = _path_converters(route.path)
        documented: set[tuple[str, str]] = set()
        param_specs, bodies = _documented_specs(route)
        for p in _expand_model_params(param_specs, route):
            if p.kind == "param" and p.param is not None:
                explicit: Param = p.param
                kind = explicit.source
                param_name = explicit.alias or p.name
                if kind == "header":
                    param_name = param_name.replace("_", "-")  # the name that is read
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
                if kind == "form":
                    schema = _as_read(schema, ann, typed_params)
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
            schema = _as_read(model_ref_any(ann), ann, typed_params)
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
        elif bodies:
            schema, required, media_types = _body_content(bodies, body_schema)
            request_media_type = media_types[0]
            operation["requestBody"] = {"required": required, "content": {mt: {"schema": schema} for mt in media_types}}
            for p, _from_dependency in bodies:
                if p.kind == "param" and p.param is not None:
                    body_description = p.param.description or body_description
                    body_example = p.param.example if p.param.example is not None else body_example
                    body_examples = p.param.examples or body_examples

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
                    # A copy: schemas and examples are added below, and routes may share one dict.
                    operation["responses"][code_key] = _copied(payload)
                else:
                    operation["responses"][code_key] = {"description": str(payload)}

        success_code = str(route.status_code if route.status_code is not None else 200)
        success = operation["responses"].setdefault(success_code, {})
        success.setdefault("description", route.response_description or "OK")
        reply_schema: dict[str, Any] | None = None
        media = "application/json"
        if route.stream_item is not None:
            # A handler that yields: the schema is that of one line or event.
            events = route.response_class is not None and route.response_class.__name__ == "EventSourceResponse"
            media = "text/event-stream" if events else "application/x-ndjson"
            reply_schema = wrapped_schema(route.stream_item)
        elif is_pydantic_model_class(route.response_model):
            reply_schema = pydantic.ref(route.response_model, reply=True)
        elif isinstance(route.response_model, type) and issubclass(route.response_model, Model):
            reply_schema = model_ref_any(route.response_model)
        elif get_origin(route.response_model) in _WRAPPERS and wraps_model(route.response_model):
            reply_schema = wrapped_schema(route.response_model)
        if reply_schema is not None:
            # What ``responses=`` says about this status is kept, and the schema added to it.
            success.setdefault("content", {}).setdefault(media, {}).setdefault("schema", reply_schema)

        _apply_route_examples(operation, route.examples, request_media_type)

        if route.openapi_extra:
            for key, value in route.openapi_extra.items():
                operation[key] = _copied(value)

        _attach_default_error_responses(operation, problem_details=problem_details)

        path_item[route.method.lower()] = operation

        if route.webhooks:
            for key, value in route.webhooks.items():
                webhooks[key] = value

    ensure()
    _install_error_schemas(components, problem_details=problem_details)
    if getattr(app, "self_healing_errors", False):
        _document_retry_guidance(components["schemas"], problem_details=problem_details)
    if not components["parameters"]:
        components.pop("parameters", None)
    if not components["securitySchemes"]:
        components.pop("securitySchemes", None)

    newer = getattr(app, "openapi_version", "3.0.3") == "3.1.0"
    doc: dict[str, Any] = {"openapi": "3.1.0" if newer else "3.0.3", "info": {"title": title, "version": version}, "paths": paths, "components": components}
    if webhooks:
        doc["webhooks" if newer else "x-webhooks"] = webhooks  # 3.0 has no place of its own for them
    doc = _map_schemas(doc, _schema_31 if newer else _schema_30)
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


# Keys whose value maps names chosen by the app, so a header called "schema" isn't taken for one.
_NAMED = frozenset({"paths", "webhooks", "x-webhooks", "callbacks", "responses", "headers", "content", "parameters", "requestBodies"})
# Data, which may look like a schema and isn't one.
_DATA = frozenset({"example", "examples", "default", "value", "enum", "const"})
_SCHEMA_MAPS = frozenset({"properties", "patternProperties", "$defs", "definitions", "dependentSchemas"})
_SCHEMA_LISTS = frozenset({"allOf", "anyOf", "oneOf", "prefixItems"})
_SCHEMA_KEYS = frozenset({"items", "additionalProperties", "not", "contains", "propertyNames", "if", "then", "else", "unevaluatedItems", "unevaluatedProperties", "contentSchema"})


def _map_schemas(node: Any, fix: Callable[[dict[str, Any]], dict[str, Any]]) -> Any:
    """A copy of a document with ``fix`` applied to each schema in it."""
    if isinstance(node, list):
        return [_map_schemas(item, fix) for item in node]
    if not isinstance(node, dict):
        return node
    out: dict[str, Any] = {}
    for key, value in node.items():
        if key == "schema":
            out[key] = _map_schema(value, fix)
        elif key == "schemas" and isinstance(value, dict):
            out[key] = {name: _map_schema(schema, fix) for name, schema in value.items()}
        elif key in _NAMED and isinstance(value, dict):
            out[key] = {name: _map_schemas(item, fix) for name, item in value.items()}
        else:
            out[key] = value if key in _DATA else _map_schemas(value, fix)
    return out


def _map_schema(schema: Any, fix: Callable[[dict[str, Any]], dict[str, Any]]) -> Any:
    if not isinstance(schema, dict):
        return schema
    out: dict[str, Any] = {}
    for key, value in schema.items():
        if key in _SCHEMA_MAPS and isinstance(value, dict):
            out[key] = {name: _map_schema(item, fix) for name, item in value.items()}
        elif key in _SCHEMA_LISTS and isinstance(value, list):
            out[key] = [_map_schema(item, fix) for item in value]
        else:
            out[key] = _map_schema(value, fix) if key in _SCHEMA_KEYS else value
    return fix(out)


_EXCLUSIVE = (("exclusiveMinimum", "minimum", max), ("exclusiveMaximum", "maximum", min))


def _is_number(value: Any) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool)


def _schema_31(schema: dict[str, Any]) -> dict[str, Any]:
    """3.1 uses JSON Schema, where ``null`` is a type rather than ``nullable: true``."""
    nullable = schema.pop("nullable", None) is True
    number_bounds(schema)
    if nullable:
        if isinstance(schema.get("type"), str):
            schema["type"] = [schema["type"], "null"]
        elif not isinstance(schema.get("type"), list):
            return {"anyOf": [schema, {"type": "null"}]}
        elif "null" not in schema["type"]:
            schema["type"] = [*schema["type"], "null"]
    return schema


def number_bounds(schema: dict[str, Any]) -> None:
    """Turn 3.0's ``minimum: 0, exclusiveMinimum: true`` into JSON Schema's ``exclusiveMinimum: 0``."""
    for exclusive, bound, _tighter in _EXCLUSIVE:
        if isinstance(schema.get(exclusive), bool):
            if schema.pop(exclusive) and bound in schema:
                schema[exclusive] = schema.pop(bound)


# JSON Schema keywords that 3.0 doesn't have and that only add detail.
_NOT_IN_30 = (
    "propertyNames", "patternProperties", "contains", "minContains", "maxContains", "if", "then", "else", "unevaluatedItems",
    "unevaluatedProperties", "contentEncoding", "contentMediaType", "contentSchema", "dependentRequired", "dependentSchemas", "$comment", "$schema", "$id",
)


def _schema_30(schema: dict[str, Any]) -> dict[str, Any]:
    """3.0 has its own, older kind of schema: no ``null`` type, ``const`` or ``prefixItems``, and no
    other key beside ``$ref``."""
    if "const" in schema:
        schema["enum"] = [schema.pop("const")]
    kinds = schema.get("type")
    if isinstance(kinds, list) or kinds == "null":
        rest = [kind for kind in kinds if kind != "null"] if isinstance(kinds, list) else []
        del schema["type"]
        if not isinstance(kinds, list) or len(rest) < len(kinds):
            schema["nullable"] = True
        if len(rest) == 1:
            schema["type"] = rest[0]
        elif rest:
            schema.setdefault("anyOf", [{"type": kind} for kind in rest])
        else:
            schema["enum"] = [None]
    for key in ("anyOf", "oneOf"):
        choices = schema.get(key)
        if isinstance(choices, list):
            real = [choice for choice in choices if not (isinstance(choice, dict) and choice.get("enum") == [None])]
            if real and len(real) < len(choices):
                schema["nullable"] = True
                schema[key] = real
                if len(real) == 1 and isinstance(real[0], dict):
                    del schema[key]
                    if "$ref" in real[0] or set(real[0]) & set(schema) - {"nullable", "title", "description", "default"}:
                        schema["allOf"] = [*schema.get("allOf", []), real[0]]
                    else:
                        schema = {**real[0], **schema}
    if schema.get("nullable") is True and isinstance(schema.get("enum"), list) and None not in schema["enum"]:
        schema["enum"] = [*schema["enum"], None]
    for exclusive, bound, tighter in _EXCLUSIVE:
        if _is_number(schema.get(exclusive)):
            limit = schema.pop(exclusive)
            if not _is_number(schema.get(bound)) or tighter(limit, schema[bound]) == limit:
                schema[bound] = limit
                schema[exclusive] = True
    if "prefixItems" in schema:
        kinds = schema.pop("prefixItems")
        if isinstance(schema.get("items"), dict):
            kinds.append(schema["items"])
        kinds = [kind for i, kind in enumerate(kinds) if kind not in kinds[:i]]
        schema["items"] = kinds[0] if len(kinds) == 1 else {"anyOf": kinds} if kinds else {}
    if isinstance(schema.get("items"), bool) or (schema.get("type") == "array" and "items" not in schema):
        schema["items"] = {}
    if "patternProperties" in schema and schema.get("additionalProperties") is False:
        del schema["additionalProperties"]
    for key in _NOT_IN_30:
        schema.pop(key, None)
    if isinstance(schema.get("examples"), list):
        examples = schema.pop("examples")
        if examples:
            schema.setdefault("example", examples[0])
    if "$ref" in schema and len(schema) > 1:
        reference = {"$ref": schema.pop("$ref")}
        schema["allOf"] = [reference, *schema.get("allOf", [])]
    return schema


def _copied(value: Any) -> Any:
    """Dicts and lists copied all the way down, and the rest as it is."""
    if isinstance(value, dict):
        return {key: _copied(item) for key, item in value.items()}
    return [_copied(item) for item in value] if isinstance(value, list) else value


def _find_models(tp) -> Set[type]:
    out = set()
    if isinstance(tp, type) and issubclass(tp, Model):
        out.add(tp)
    for a in getattr(tp, "__args__", ()) or ():
        out |= _find_models(a)
    return out


def _schema_for_param_impl(tp: Any, components: dict[str, Any], seen: set[type]):
    if tp is UploadFile:
        return {"type": "string", "format": "binary"}
    if get_origin(tp) is Annotated:
        return _schema_for_param_impl(get_args(tp)[0], components, seen)
    origin = get_origin(tp)
    args = get_args(tp) or ()
    if isinstance(tp, type):
        if issubclass(tp, Model):
            seen.add(tp)
            return {"$ref": f"#/components/schemas/{component_name(tp)}"}
        if _is_typed_dict_cls(tp) or _is_dataclass_cls(tp):
            name = component_name(tp)
            if name not in components["schemas"]:
                components["schemas"][name] = type_to_schema(tp, None)
            return {"$ref": f"#/components/schemas/{name}"}
    if origin in (Union, types.UnionType) and args:
        members = [_schema_for_param_impl(a, components, seen) for a in args if a is not type(None)]
        return members[0] if len(members) == 1 else {"anyOf": members}
    contained = container_schema(tp, lambda a: _schema_for_param_impl(a, components, seen)) if not is_pydantic_model_class(tp) else None
    return contained if contained is not None else type_to_schema(tp, None)

def _schema_for_param(tp: Any, components: dict[str, Any], seen: set[type]):
    return _schema_for_param_impl(tp, components, seen)


_NUMBER_KEYS = (("gt", "exclusiveMinimum"), ("ge", "minimum"), ("lt", "exclusiveMaximum"), ("le", "maximum"))


def _as_read(schema: dict[str, Any], ann: Any, typed: bool) -> dict[str, Any]:
    """The schema of a query, header, cookie or form parameter. Only ``list[...]`` takes several
    values; without ``typed_params`` a plain ``list``, a set or a tuple is handed the text of one."""
    if schema.get("type") != "array" or _is_list_annotation(_without_annotated(ann)):
        return schema
    tp = strip_type(ann)
    return schema if typed and (get_origin(tp) or tp) in (list, set, frozenset, tuple) else {"type": "string"}


def _apply_param_constraints(schema: dict[str, Any], param: Param) -> dict[str, Any]:
    """Show a marker's gt/ge/lt/le/min_length/max_length/pattern in the parameter schema.

    Bounds use the same keywords as model fields (``exclusiveMinimum: <value>``).
    For a list parameter the length applies to the list and the rest to each item.
    """
    if not param.has_constraints or "$ref" in schema:
        return schema
    if isinstance(schema.get("anyOf"), list):
        return {**schema, "anyOf": [_apply_param_constraints(v, param) if isinstance(v, dict) else v for v in schema["anyOf"]]}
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
            if src == "header":
                pname = pname.replace("_", "-")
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
    values (``Request``, ``response: Response``, dependency results) and what comes from
    a JSON body are left out; the body is documented as ``requestBody``.
    """
    return _documented_specs(route)[0]


def _documented_specs(route) -> tuple[list[ParamSpec], list[tuple[ParamSpec, bool]]]:
    """The parameters as above, and those read from the body, each with whether a dependency reads it."""
    out: list[ParamSpec] = []
    bodies: list[tuple[ParamSpec, bool]] = []
    body_names = set(route.request_body_param_names or ())
    if route.request_body_param_name:
        body_names.add(route.request_body_param_name)
    visited: set[int] = set()
    takes_body = route.method.upper() in _BODY_METHODS

    def walk_dependency(call: Any, depth: int) -> None:
        if call is None or depth > 32 or id(call) in visited:
            return
        visited.add(id(call))
        try:
            plan = callable_plan(call)
        except Exception:  # not introspectable: nothing to document
            return
        for spec in plan:
            if spec.kind in ("request", "response", "background"):
                continue
            if spec.kind == "dep":
                walk_dependency(spec.dep.call if spec.dep is not None else None, depth + 1)
                continue
            if spec.kind == "param" and spec.param is not None and spec.param.source == "body":
                # Raw bytes, such as a signed webhook's, are the concern of whoever reads them.
                if (spec.param.media_type or "application/json") == "application/json":
                    bodies.append((spec, True))
                continue
            if spec.kind == "auto" and takes_body and spec.default is inspect._empty and spec.name not in route.path_param_names and is_body_type(spec.annotation):
                bodies.append((spec, True))
                continue
            if spec.kind == "auto" and _is_body_like(spec.annotation):
                continue
            out.append(spec)

    for spec in route.param_specs:
        if spec.kind in ("request", "response", "background"):
            continue
        if spec.kind == "dep":
            walk_dependency(spec.dep.call if spec.dep is not None else None, 0)
            continue
        if spec.name in body_names or (spec.kind == "param" and spec.param is not None and spec.param.source == "body"):
            bodies.append((spec, False))
            continue
        out.append(spec)
    return out, bodies


def _body_content(bodies: list[tuple[ParamSpec, bool]], schema_of: Callable[[Any, Param | None], dict[str, Any]]) -> tuple[dict[str, Any], bool, list[str]]:
    """The body's schema, whether it has to be sent, and its media types.

    A handler with one body parameter reads the whole body into it. With several, or with
    ``Body(embed=True)``, each is a key of an object.
    """
    several = sum(not from_dependency for _, from_dependency in bodies) > 1
    props: dict[str, Any] = {}
    needed: list[str] = []
    whole: list[dict[str, Any]] = []
    required = False
    media_types: dict[str, None] = {}

    def embedded(spec: ParamSpec, from_dependency: bool) -> bool:
        embed = spec.param.embed if spec.kind == "param" and spec.param is not None else None
        if embed is not None:
            return embed
        if not from_dependency:
            return several
        # A dependency takes its own key out of an object that has it, or else the whole body.
        return bool(props) or (len(bodies) > 1 and not is_body_type(spec.annotation))

    for spec, from_dependency in sorted(bodies, key=lambda entry: entry[1]):  # the handler decides the shape
        param = spec.param if spec.kind == "param" else None
        media_type = (param.media_type if param is not None else None) or "application/json"
        media_types[media_type] = None
        annotation = spec.annotation
        if annotation is inspect._empty or annotation is None:
            annotation = Any if media_type == "application/json" else str
        schema = schema_of(annotation, param)
        must = _spec_required(spec)
        required = required or must
        if embedded(spec, from_dependency):
            key = (param.alias if param is not None else None) or spec.name
            if key not in props:
                props[key] = schema
                if must:
                    needed.append(key)
        elif schema not in whole:
            whole.append(schema)
    if props:
        together: dict[str, Any] = {"type": "object", "properties": props}
        if needed:
            together["required"] = needed
        whole.append(together)
    return whole[0] if len(whole) == 1 else {"allOf": whole}, required, list(media_types)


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

def _document_retry_guidance(schemas: dict[str, Any], *, problem_details: bool) -> None:
    """``Cheema(self_healing_errors=True)``: what a validation error carries beside its errors."""
    item = {
        "type": "object",
        "properties": {
            "location": {"type": "array", "items": {"oneOf": [{"type": "string"}, {"type": "integer"}]}},
            "action": {"type": "string"},
            "hint": {"type": "string"},
            "constraint": {"type": "object"},
        },
        "required": ["location", "action", "hint"],
    }
    name = "RetryGuidance"
    if schemas.setdefault(name, item) != item:  # the app has a model of that name
        name = "CheemaRetryGuidance"
        schemas.setdefault(name, item)
    listed = {"type": "array", "items": {"$ref": f"#/components/schemas/{name}"}}
    try:
        if problem_details:
            target = schemas["HTTPValidationProblem"]["allOf"][1]["properties"]
        else:
            target = schemas["HTTPValidationError"]["properties"]["detail"]["properties"]
    except (KeyError, IndexError, TypeError):  # the app has a model of that name: leave it alone
        return
    target["retry_guidance"] = listed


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
