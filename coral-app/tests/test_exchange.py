"""Contract checks for the named workflow CLI without third-party plugins."""

import json
from io import StringIO

import pytest
from coral_app.exchange import dispatch, exchange


def test_exchange_persists_named_run(tmp_path, monkeypatch):
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path))
    registry = dispatch({"version": 1, "operation": "describe"}, [])
    ports = {side: registry["int"][side] for side in ("inputs", "outputs")}
    assert "value" in ports["inputs"]
    assert "result" in ports["outputs"]
    start = {"kind": "registered", "type": "int", "value": "17"}
    network = {
        "version": 1,
        "registry": "test",
        "registries": {"test": {"int": ports}},
        "workflow": {
            "nodes": {"0": start, "1": dict(start, value="2")},
            "edges": {
                "0": {
                    "source": {"node": "0", "port": "result"},
                    "target": {"node": "1", "port": "value"},
                }
            },
        },
    }
    request = {
        "version": 1,
        "operation": "validate",
        "network": network,
        "registry_digest": registry["__backend"]["registry_digest"],
        "configuration_digest": "",
    }
    assert dispatch(request, [])["valid"]
    with pytest.raises(ValueError, match="Refresh"):
        dispatch(dict(request, registry_digest="stale"), [])
    state = dispatch(dict(request, operation="submit"), [])
    assert state["state"] == "succeeded"
    assert dispatch({"version": 1, "operation": "status", "run_id": state["run_id"]}, []) == state


def test_exchange_rejects_malformed_run_id(monkeypatch, capsys):
    monkeypatch.setattr(
        "sys.stdin", StringIO('{"version":1,"operation":"status","run_id":"../bad"}')
    )
    exchange([])
    assert json.loads(capsys.readouterr().out)["error"]["code"] == "invalid_request"
