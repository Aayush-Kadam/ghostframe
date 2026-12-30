"""Adversarial structural checks for offline evidence; digest is not a signature."""

import copy

import pytest

from ghostframe.evidence import verify_bundle
from ghostframe.fixtures import flagship
from ghostframe.models import GFError, digest
from ghostframe.runtime import Engine
from ghostframe.store import ANCHOR, Store


def rehash(export):
    """A valid outer digest cannot turn malformed ledger structure into evidence."""
    events = export["bundle"]["events"]
    previous = ANCHOR
    for seq, event in enumerate(events):
        event["seq"] = seq
        event["previous_digest"] = previous
        event["payload_hash"] = digest(event["payload"], "ghostframe.payload.v1")
        event["event_digest"] = digest(
            {k: v for k, v in event.items() if k != "event_digest"}, "ghostframe.event.v1"
        )
        previous = event["event_digest"]
    export["digest"] = digest(export["bundle"], "ghostframe.bundle.v1")
    return export


@pytest.fixture
def bundle(tmp_path):
    store = Store(tmp_path / "evidence.db")
    rid = Engine(store).run(flagship())
    return store.export(rid)


def test_offline_completeness_agrees_with_store_for_unanswered_request(tmp_path):
    store = Store(tmp_path / "incomplete.db")
    rid = store.create({"name": "interrupted operation"})
    store.append(rid, "RUN_STARTED")
    store.append(rid, "TOOL_CALL_REQUESTED", {}, tool="synthetic_read")
    store.append(rid, "RUN_FAILED")
    expected = store.verify(rid)
    assert expected["valid"] and not expected["complete"]
    actual = verify_bundle(store.export(rid))
    assert actual["valid"] and not actual["complete"]
    assert actual["events"] == expected["events"] and actual["head"] == expected["head"]


def test_offline_rejects_duplicate_checkpoint_identity(bundle):
    cp = copy.deepcopy(bundle["bundle"]["checkpoints"][0])
    bundle["bundle"]["checkpoints"].append(cp)
    with pytest.raises(GFError, match="checkpoint"):
        verify_bundle(rehash(bundle))


def test_offline_rejects_duplicate_event_identity(bundle):
    events = bundle["bundle"]["events"]
    # Terminal event identity is otherwise unreferenced, so replacing it exposes silent deduplication.
    events[-1]["event_id"] = events[0]["event_id"]
    with pytest.raises(GFError) as exc:
        verify_bundle(rehash(bundle))
    assert exc.value.code == "INTEGRITY_VIOLATION"


@pytest.mark.parametrize("mutation", ["wrong_tool", "wrong_parent_kind", "missing_parent", "duplicate_completion"])
def test_offline_rejects_invalid_tool_completion(bundle, mutation):
    events = bundle["bundle"]["events"]
    completion_index = next(i for i, ev in enumerate(events) if ev["kind"] == "TOOL_CALL_COMPLETED")
    completion = events[completion_index]
    if mutation == "wrong_tool":
        completion["tool"] = "unrelated_tool"
    elif mutation == "wrong_parent_kind":
        completion["parent"] = events[0]["event_id"]
    elif mutation == "missing_parent":
        completion["parent"] = None
    else:
        duplicate = copy.deepcopy(completion)
        duplicate["event_id"] = "f" * 32
        events.insert(completion_index + 1, duplicate)
    with pytest.raises(GFError) as exc:
        verify_bundle(rehash(bundle))
    assert exc.value.code == "INTEGRITY_VIOLATION"


def test_offline_rejects_event_after_finalization(bundle):
    events = bundle["bundle"]["events"]
    after = copy.deepcopy(events[-1])
    after["event_id"] = "f" * 32
    events.append(after)
    with pytest.raises(GFError) as exc:
        verify_bundle(rehash(bundle))
    assert exc.value.code == "INTEGRITY_VIOLATION"


@pytest.mark.parametrize("mutation,code", [
    ("schema", "BUNDLE_CORRUPT"), ("checkpoint_body", "CHECKPOINT_CORRUPT"),
    ("missing_parent", "INTEGRITY_VIOLATION"), ("missing_checkpoint", "CHECKPOINT_MISSING"),
    ("missing_run_start", "MISSING_CAPTURE"), ("malformed", "BUNDLE_CORRUPT"),
])
def test_existing_offline_integrity_guards(bundle, mutation, code):
    b = bundle["bundle"]
    if mutation == "schema":
        b["schema_version"] = 2
    elif mutation == "checkpoint_body":
        b["checkpoints"][0]["body"]["run_id"] = "unrelated"
    elif mutation == "missing_parent":
        b["events"][1]["parent"] = "missing"
    elif mutation == "missing_checkpoint":
        b["events"][1]["checkpoint"] = "missing"
    elif mutation == "missing_run_start":
        # Empty events cover the documented missing-capture error, not an unrelated model error.
        b["events"] = []
    elif mutation == "malformed":
        del b["metadata"]
    with pytest.raises(GFError) as exc:
        verify_bundle(rehash(bundle))
    assert exc.value.code == code


def test_offline_rejects_wrong_valid_branch_parent(tmp_path):
    store = Store(tmp_path / "branch.db")
    engine = Engine(store)
    rid = engine.run(flagship())
    target = next(x for x in store.events(rid) if x["tool"] == "read_ticket" and x["kind"] == "TOOL_CALL_COMPLETED")
    branch_id = engine.fork(rid, target["event_id"], target["payload"])["branch_id"]
    export = store.export(branch_id)
    assert verify_bundle(export)["valid"]
    other = engine.run(flagship())
    export["bundle"]["parent_evidence"] = store.export(other)
    with pytest.raises(GFError) as exc:
        verify_bundle(rehash(export))
    assert exc.value.code == "INTEGRITY_VIOLATION"
