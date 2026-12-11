"""Every gateway HTTP call goes through QuotaGovernor.reserve (AGENTS.md)."""

from __future__ import annotations

import ast
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
SRC = ROOT / "src" / "releve"
ALLOWED_HTTPX = {
    SRC / "gateway.py",
    SRC / "gateway_v2.py",
    SRC / "exporters" / "influxdb.py",
}
GATEWAY_CLIENTS = [("gateway.py", "GatewayClient"), ("gateway_v2.py", "GatewayV2Client")]


def _imports_httpx2(tree: ast.AST) -> bool:
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            if any(a.name == "httpx2" or a.name.startswith("httpx2.") for a in node.names):
                return True
        elif (
            isinstance(node, ast.ImportFrom)
            and node.module
            and (node.module == "httpx2" or node.module.startswith("httpx2."))
        ):
            return True
    return False


def test_only_gateway_and_influx_construct_http_clients() -> None:
    """httpx2 is for the meter gateway and the Influx exporter — nowhere else."""
    offenders = [
        str(path.relative_to(ROOT))
        for path in SRC.rglob("*.py")
        if path not in ALLOWED_HTTPX
        and _imports_httpx2(ast.parse(path.read_text(encoding="utf-8"), filename=str(path)))
    ]
    assert offenders == []


@pytest.mark.parametrize(("module", "client"), GATEWAY_CLIENTS)
def test_gateway_http_request_always_reserves_quota(module: str, client: str) -> None:
    """Each client's _request is its only place that talks HTTP, and it reserves first."""
    source = (SRC / module).read_text(encoding="utf-8")
    tree = ast.parse(source)

    class_def = next(
        node for node in tree.body if isinstance(node, ast.ClassDef) and node.name == client
    )
    request_methods = [
        node
        for node in class_def.body
        if isinstance(node, ast.FunctionDef) and node.name == "_request"
    ]
    assert len(request_methods) == 1
    request = request_methods[0]

    reserved_at: int | None = None
    http_at: int | None = None
    for node in ast.walk(request):
        if not isinstance(node, ast.Call):
            continue
        func = node.func
        if (
            isinstance(func, ast.Attribute)
            and func.attr == "reserve"
            and isinstance(func.value, ast.Attribute)
            and func.value.attr == "_governor"
        ):
            reserved_at = node.lineno
        if (
            isinstance(func, ast.Attribute)
            and func.attr == "request"
            and isinstance(func.value, ast.Attribute)
            and func.value.attr == "_http"
        ):
            http_at = node.lineno

    assert reserved_at is not None, "_request must call self._governor.reserve"
    assert http_at is not None, "_request must call self._http.request"
    assert reserved_at < http_at

    for node in class_def.body:
        if not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            continue
        if node.name == "_request":
            continue
        for child in ast.walk(node):
            if not isinstance(child, ast.Call):
                continue
            func = child.func
            if (
                isinstance(func, ast.Attribute)
                and func.attr == "request"
                and isinstance(func.value, ast.Attribute)
                and func.value.attr == "_http"
            ):
                raise AssertionError(
                    f"{client}.{node.name} calls self._http.request; "
                    "route it through _request so quota is reserved"
                )
