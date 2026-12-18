"""``hubzoid api list`` and ``hubzoid api METHOD PATH --schema``: an agent finds
the published routes and their shapes from the deployment's own reference."""
from __future__ import annotations

import json

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from typer.testing import CliRunner

from hubzoid.cli import app as cli_app
from hubzoid.control import remote

SERVER = "http://localhost:3998"

REFERENCE = {
    "openapi": "3.1.0",
    "paths": {
        "/api/hubs/{hub_id}/status": {"get": {"summary": "Status", "x-hubzoid-stability": "beta",
                                              "x-hubzoid-key-operations": ["read", "manage"],
                                              "parameters": [{"name": "hub_id", "in": "path", "required": True,
                                                              "schema": {"type": "string"}}],
                                              "responses": {"200": {"content": {"application/json": {
                                                  "schema": {"$ref": "#/components/schemas/HubStatus"}}}}}}},
        "/api/hubs/{hub_id}/evals/runs": {"post": {"summary": "Start Evals", "x-hubzoid-stability": "beta",
                                                   "x-hubzoid-key-operations": ["manage"],
                                                   "requestBody": {"content": {"application/json": {
                                                       "schema": {"$ref": "#/components/schemas/EvalRunStart"}}}},
                                                   "responses": {"202": {"description": "Accepted"}}}},
        "/v1/models": {"get": {"summary": "Models", "x-hubzoid-stability": "stable",
                               "x-hubzoid-key-operations": ["chat", "read", "manage"]}},
    },
    "components": {"schemas": {
        "HubStatus": {"type": "object", "properties": {"state": {"type": "string"}}},
        "EvalRunStart": {"type": "object", "properties": {"cases": {"type": "array"}}},
    }},
}


@pytest.fixture
def server(tmp_path, monkeypatch):
    app = FastAPI()
    seen = []

    @app.get("/api/openapi.json")
    def reference():
        seen.append("reference")
        return REFERENCE

    test = TestClient(app, base_url=SERVER)
    original = remote.Client.__init__

    def init(self, server, **kw):
        original(self, server, **kw)
        self.http = test

    monkeypatch.setattr(remote.Client, "__init__", init)
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "config"))
    monkeypatch.setenv("HUBZOID_SERVER", SERVER)
    monkeypatch.setenv("HUBZOID_API_KEY", "hzp_" + "x" * 40)
    return seen


def run(*args):
    return CliRunner().invoke(cli_app, list(args))


def test_list_prints_every_published_route_as_json(server):
    r = run("api", "list")
    assert r.exit_code == 0, r.output
    rows = json.loads(r.output)
    assert [(x["method"], x["path"]) for x in rows] == [
        ("POST", "/api/hubs/{hub_id}/evals/runs"), ("GET", "/api/hubs/{hub_id}/status"), ("GET", "/v1/models")]
    assert rows[1]["key_operations"] == ["read", "manage"] and rows[2]["stability"] == "stable"
    hubs = json.loads(run("api", "list", "hubs").output)
    assert {x["path"] for x in hubs} == {"/api/hubs/{hub_id}/evals/runs", "/api/hubs/{hub_id}/status"}


def test_schema_prints_one_routes_shapes_and_calls_nothing_else(server):
    r = run("api", "POST", "/api/hubs/desk/evals/runs", "--schema")
    assert r.exit_code == 0, r.output
    body = json.loads(r.output)
    assert body["path"] == "/api/hubs/{hub_id}/evals/runs" and body["key_operations"] == ["manage"]
    assert body["request"]["application/json"]["properties"] == {"cases": {"type": "array"}}
    status = json.loads(run("api", "GET", "/api/hubs/desk/status", "--schema").output)
    assert status["responses"]["200"]["application/json"]["properties"]["state"] == {"type": "string"}
    assert status["parameters"][0]["name"] == "hub_id"
    assert server == ["reference", "reference"]


def test_schema_of_an_unpublished_route_says_where_to_look(server):
    r = run("api", "DELETE", "/api/hubs/desk/status", "--schema")
    assert r.exit_code == 2 and "hubzoid api list" in r.output


def test_bad_method_and_path_are_usage_errors(server):
    assert run("api", "FETCH", "/api/agents").exit_code == 2
    assert run("api", "GET", "api/agents").exit_code == 2
    assert run("api", "list", "--schema").exit_code == 2
