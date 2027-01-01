"""Comparison must refer to a verified direct intervention, not unrelated captures."""

import json
import sys
from dataclasses import replace

import pytest
from fastapi.testclient import TestClient

from ghostframe.api import create_app
from ghostframe.cli import main
from ghostframe.fixtures import flagship
from ghostframe.models import GFError, canonical, digest
from ghostframe.policies import CapturePolicy
from ghostframe.runtime import Engine
from ghostframe.store import ANCHOR, Store


def fork(engine, store, rid, replacement=None):
    event = next(
        v for v in store.events(rid) if v["kind"] == "TOOL_CALL_COMPLETED" and v["tool"] == "read_ticket"
    )
    return engine.fork(rid, event["event_id"], replacement or event["payload"])["branch_id"]


@pytest.fixture
def captures(tmp_path):
    store = Store(tmp_path / "compare.db")
    engine = Engine(store)
    parent = engine.run(flagship())
    unrelated = engine.run(flagship())
    branch = fork(engine, store, parent, {"action": "delete", "target": "/documents/draft_report.txt"})
    replay = engine.replay(parent)["run_id"]
    return store, engine, parent, unrelated, branch, replay


@pytest.mark.parametrize(
    ("left", "right", "code"),
    [
        ("unrelated", "branch", "COMPARISON_PARENT_MISMATCH"),
        ("parent", "ordinary", "NOT_A_BRANCH"),
        ("parent", "replay", "NOT_A_BRANCH"),
        ("parent", "parent", "NOT_A_BRANCH"),
        ("branch", "branch", "COMPARISON_PARENT_MISMATCH"),
    ],
)
def test_refuse_unrelated_comparison(captures, left, right, code):
    _store, engine, parent, unrelated, branch, replay = captures
    ids = {
        "parent": parent,
        "unrelated": unrelated,
        "ordinary": unrelated,
        "branch": branch,
        "replay": replay,
    }
    with pytest.raises(GFError) as exc:
        engine.compare(ids[left], ids[right])
    assert exc.value.code == code


def test_genuine_direct_and_noop_comparison(captures):
    store, engine, parent, _, branch, _ = captures
    before = store.export(parent)
    result = engine.compare(parent, branch)
    assert result["original_id"] == parent and result["branch_id"] == branch
    assert result["continuation_changed"] and result["first_observed_divergence"] == result["source_event"]
    assert store.export(parent) == before
    noop = fork(engine, store, parent)
    result = engine.compare(parent, noop)
    assert not result["continuation_changed"] and result["first_observed_divergence"] is None


def fake_branch(store, parent, branch):
    # Full internally hashed ledger produced by public Store API, but no actual branch intervention.
    metadata = dict(store.metadata(branch))
    metadata.pop("id")
    rid = store.create(metadata, policy=CapturePolicy(mode="synthetic_fixture"))
    store.append(rid, "RUN_STARTED", {"driver": metadata["driver_version"]})
    store.append(rid, "RUN_COMPLETED", store.summary(parent)["outcome"])
    return rid


def test_forged_branch_ancestry_rejected(captures):
    store, engine, parent, _, branch, _ = captures
    forged = fake_branch(store, parent, branch)
    assert store.verify(forged)["complete"]
    with pytest.raises(GFError) as exc:
        engine.compare(parent, forged)
    assert exc.value.code == "INTEGRITY_VIOLATION"


def test_cli_wrong_parent_exits_with_typed_error(captures, monkeypatch, capsys):
    store, _, _, unrelated, branch, _ = captures
    monkeypatch.setattr(sys, "argv", ["ghostframe", "--db", str(store.path), "compare", unrelated, branch])
    with pytest.raises(SystemExit) as exc:
        main()
    assert exc.value.code == 1
    assert json.loads(capsys.readouterr().out)["error"]["code"] == "COMPARISON_PARENT_MISMATCH"


def test_api_forged_branch_rejects(captures):
    store, _, parent, _, branch, _ = captures
    forged = fake_branch(store, parent, branch)
    client = TestClient(create_app(str(store.path)))
    assert client.get(f"/api/branches/{branch}/comparison").status_code == 200
    response = client.get(f"/api/branches/{forged}/comparison")
    assert response.status_code == 409
    assert response.json()["error"]["code"] == "INTEGRITY_VIOLATION"


def test_incomplete_branch_not_causal_comparison(captures):
    store, engine, parent, _, branch, _ = captures
    # Synthetic internally rehashed capture with a missing-content flag, not a changed outcome.
    rows = store.events(branch)
    iv = next(e for e in rows if e["kind"] == "INTERVENTION_APPLIED")
    child = next(e for e in rows if e["parent"] == iv["parent"] and e["kind"] == "TOOL_CALL_COMPLETED")
    child["capture_complete"] = False
    previous = ANCHOR
    with store.connect() as db:
        db.execute("DROP TRIGGER events_no_update")
        for row in rows:
            row["previous_digest"] = previous
            row["event_digest"] = digest(
                {k: v for k, v in row.items() if k != "event_digest"}, "ghostframe.event.v1"
            )
            previous = row["event_digest"]
            db.execute("UPDATE events SET body=? WHERE id=?", (canonical(row), row["event_id"]))
    assert store.verify(branch)["complete"]
    with pytest.raises(GFError) as exc:
        engine.compare(parent, branch)
    assert exc.value.code == "INCOMPLETE_CAPTURE"


def test_comparison_honors_existing_export_budget(captures):
    store, engine, parent, _, branch, _ = captures
    before = store.export(branch)
    limits = store.limits
    store.limits = replace(limits, export_bytes=100)
    with pytest.raises(GFError) as exc:
        engine.compare(parent, branch)
    assert exc.value.code == "EXPORT_LIMIT_EXCEEDED"
    store.limits = limits
    assert store.export(branch) == before


def test_fork_post_creation_comparison_error_exposes_existing_child(tmp_path):
    store = Store(tmp_path / "fork-budget.db")
    engine = Engine(store)
    parent = engine.run(flagship())
    original = store.export(parent)
    source = next(
        e for e in store.events(parent) if e["kind"] == "TOOL_CALL_COMPLETED" and e["tool"] == "read_ticket"
    )
    prior_ids = {r["id"] for r in store.runs()}
    limits = store.limits
    # The parent export fits exactly; the compound child+parent export cannot fit.
    store.limits = replace(limits, export_bytes=len(canonical(original).encode("utf-8")))
    assert store.export(parent) == original
    with pytest.raises(GFError) as exc:
        engine.fork(parent, source["event_id"], {"action": "delete", "target": "/documents/draft_report.txt"})
    assert exc.value.code == "EXPORT_LIMIT_EXCEEDED"
    after_ids = {r["id"] for r in store.runs()}
    added = after_ids - prior_ids
    assert len(added) == 1
    details = exc.value.details
    assert isinstance(details, dict)
    branch = details["branch_id"]
    assert added == {branch}
    assert details["original_id"] == parent and details["branch_created"] is True
    assert details["recovery"] == "INSPECT_OR_COMPARE_EXISTING_BRANCH_DO_NOT_REPEAT_FORK"
    assert store.summary(branch)["status"] == "RUN_COMPLETED"
    assert store.verify(branch)["complete"]
    assert store.export(parent) == original
    # Recover only after the caller actually resolves the configured budget. No second fork.
    store.limits = limits
    result = engine.compare(parent, branch)
    assert result["branch_id"] == branch and result["branch_outcome"]["task_correct"]
    assert {r["id"] for r in store.runs()} == after_ids
    assert store.export(parent) == original


def test_api_fork_recovery_returns_only_safe_child_identity(tmp_path):
    app = create_app(str(tmp_path / "api-fork-budget.db"))
    store, engine = app.state.store, app.state.engine
    parent = engine.run(flagship())
    original = store.export(parent)
    event = next(
        e for e in store.events(parent) if e["kind"] == "TOOL_CALL_COMPLETED" and e["tool"] == "read_ticket"
    )
    limits = store.limits
    store.limits = replace(limits, export_bytes=len(canonical(original).encode("utf-8")))
    prior_ids = {r["id"] for r in store.runs()}
    client = TestClient(app)
    response = client.post(
        f"/api/runs/{parent}/fork",
        json={
            "event_id": event["event_id"],
            "replacement": {"action": "delete", "target": "/documents/draft_report.txt"},
        },
    )
    assert response.status_code == 409
    err = response.json()["error"]
    assert err["code"] == "EXPORT_LIMIT_EXCEEDED"
    details = err["details"]
    branch = details["branch_id"]
    assert details == {
        "branch_id": branch,
        "original_id": parent,
        "branch_created": True,
        "recovery": "INSPECT_OR_COMPARE_EXISTING_BRANCH_DO_NOT_REPEAT_FORK",
    }
    assert branch in err["message"] and "do not repeat" in err["message"].lower()
    assert {r["id"] for r in store.runs()} - prior_ids == {branch}
    assert client.get(f"/api/branches/{branch}").json()["status"] == "RUN_COMPLETED"
    blocked = client.get(f"/api/branches/{branch}/comparison")
    assert blocked.status_code == 409
    assert "details" not in blocked.json()["error"]
    store.limits = limits
    result = client.get(f"/api/branches/{branch}/comparison")
    assert result.status_code == 200 and result.json()["branch_id"] == branch
    assert {r["id"] for r in store.runs()} == prior_ids | {branch}
    assert store.export(parent) == original


@pytest.mark.parametrize("bad_shape", ["valid_envelope", "invalid_branch", "wrong_parent", "not_created"])
def test_api_recovery_envelope_never_leaks_raw_error(tmp_path, monkeypatch, bad_shape):
    app = create_app(str(tmp_path / "redaction.db"))
    parent, branch = "a" * 32, "b" * 32
    canary = "PRIVATE-SYNTHETIC-ERROR-CANARY"
    details = {
        "branch_id": branch,
        "original_id": parent,
        "branch_created": True,
        "recovery": "INSPECT_OR_COMPARE_EXISTING_BRANCH_DO_NOT_REPEAT_FORK",
        "cause": canary,
        "extra": canary,
    }
    if bad_shape == "invalid_branch":
        details["branch_id"] = canary
    elif bad_shape == "wrong_parent":
        details["original_id"] = "c" * 32
    elif bad_shape == "not_created":
        details["branch_created"] = False

    def fake_fork(*args, **kwargs):
        raise GFError("EXPORT_LIMIT_EXCEEDED", canary, details)

    monkeypatch.setattr(app.state.engine, "fork", fake_fork)
    response = TestClient(app).post(
        f"/api/runs/{parent}/fork",
        json={
            "event_id": "d" * 32,
            "replacement": {"action": "noop", "target": "/documents/draft_report.txt"},
        },
    )
    assert response.status_code == 409 and canary not in response.text
    err = response.json()["error"]
    if bad_shape == "valid_envelope":
        assert err["details"]["branch_id"] == branch
        assert set(err["details"]) == {"branch_id", "original_id", "branch_created", "recovery"}
    else:
        assert set(err) == {"code", "message"}
        assert err["message"] == "Operation rejected; inspect local policy and capture eligibility"
