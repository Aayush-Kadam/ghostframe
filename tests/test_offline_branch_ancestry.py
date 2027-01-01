"""Synthetic offline evidence cross-reference tests; no host actions or external systems."""

import copy

import pytest

from ghostframe.evidence import verify_bundle
from ghostframe.fixtures import flagship
from ghostframe.models import GFError, digest
from ghostframe.runtime import Engine
from ghostframe.store import ANCHOR, Store


def rehash(export):
    previous = ANCHOR
    for seq, event in enumerate(export["bundle"]["events"]):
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
def capture(tmp_path):
    store = Store(tmp_path / "synthetic.db")
    engine = Engine(store)
    rid = engine.run(flagship())
    source = next(
        e for e in store.events(rid) if e["kind"] == "TOOL_CALL_COMPLETED" and e["tool"] == "read_ticket"
    )
    branch_id = engine.fork(rid, source["event_id"], source["payload"])["branch_id"]
    replay_id = engine.replay(rid)["run_id"]
    return store.export(branch_id), store.export(replay_id), store.export(rid)


def test_completed_ordinary_replay_and_branch_valid(capture):
    for export in capture:
        before = copy.deepcopy(export)
        result = verify_bundle(export)
        assert result["valid"] and result["complete"]
        assert export == before


@pytest.mark.parametrize(
    "mutation",
    [
        "missing_parent_id",
        "missing_source_event",
        "unknown_source_event",
        "wrong_source_event",
        "missing_source_checkpoint",
        "unknown_source_checkpoint",
        "other_owned_checkpoint",
        "wrong_fork_step",
        "bool_fork_step",
        "wrong_shared_prefix",
        "negative_shared_prefix",
        "branch_marker_conflict",
        "intervention_conflict",
        "missing_branch_marker",
        "missing_intervention",
        "duplicate_branch_marker",
        "duplicate_intervention",
    ],
)
def test_branch_ancestry_consistency_rejects_rehashed_contradictions(capture, mutation):
    export, _, _ = copy.deepcopy(capture)
    b = export["bundle"]
    meta, events, parent = b["metadata"], b["events"], b["parent_evidence"]["bundle"]
    marker = next(e for e in events if e["kind"] == "BRANCH_CREATED")
    intervention = next(e for e in events if e["kind"] == "INTERVENTION_APPLIED")
    if mutation == "missing_parent_id":
        del meta["parent_id"]
    elif mutation == "missing_source_event":
        del meta["source_event"]
    elif mutation == "unknown_source_event":
        meta["source_event"] = "f" * 32
    elif mutation == "wrong_source_event":
        meta["source_event"] = parent["events"][0]["event_id"]
        marker["payload"]["source_event"] = meta["source_event"]
        intervention["payload"]["source_event"] = meta["source_event"]
    elif mutation == "missing_source_checkpoint":
        del meta["source_checkpoint"]
    elif mutation == "unknown_source_checkpoint":
        meta["source_checkpoint"] = "f" * 32
    elif mutation == "other_owned_checkpoint":
        meta["source_checkpoint"] = next(
            cp["id"] for cp in parent["checkpoints"] if cp["id"] != meta["source_checkpoint"]
        )
        marker["payload"]["source_checkpoint"] = meta["source_checkpoint"]
    elif mutation == "wrong_fork_step":
        meta["fork_step"] += 1
        marker["payload"]["fork_step"] = meta["fork_step"]
    elif mutation == "bool_fork_step":
        meta["fork_step"] = bool(meta["fork_step"])
        marker["payload"]["fork_step"] = meta["fork_step"]
    elif mutation == "wrong_shared_prefix":
        meta["shared_prefix_end"] += 1
        marker["payload"]["shared_prefix_end"] = meta["shared_prefix_end"]
    elif mutation == "negative_shared_prefix":
        meta["shared_prefix_end"] = -1
        marker["payload"]["shared_prefix_end"] = -1
    elif mutation == "branch_marker_conflict":
        marker["payload"]["source_event"] = "f" * 32
    elif mutation == "intervention_conflict":
        intervention["payload"]["source_event"] = "f" * 32
    elif mutation == "missing_branch_marker":
        events.remove(marker)
    elif mutation == "missing_intervention":
        events.remove(intervention)
    else:
        original = marker if mutation == "duplicate_branch_marker" else intervention
        duplicate = copy.deepcopy(original)
        duplicate["event_id"] = "f" * 32
        events.insert(events.index(original) + 1, duplicate)
    with pytest.raises(GFError, match="ancestry|branch|intervention"):
        verify_bundle(rehash(export))


def test_partial_branch_without_optional_future_marker_remains_incomplete(capture):
    export, _, _ = copy.deepcopy(capture)
    export["bundle"]["events"] = export["bundle"]["events"][:1]
    actual = verify_bundle(rehash(export))
    assert actual["valid"] and not actual["complete"]


def test_partial_branch_existing_marker_must_agree(capture):
    export, _, _ = copy.deepcopy(capture)
    export["bundle"]["events"] = export["bundle"]["events"][:2]
    export["bundle"]["events"][1]["payload"]["source_checkpoint"] = "f" * 32
    with pytest.raises(GFError, match="ancestry|branch"):
        verify_bundle(rehash(export))


@pytest.mark.parametrize(
    "mutation",
    [
        "parent_request_checkpoint",
        "parent_request_step",
        "child_result_checkpoint",
        "child_result_step",
        "replacement_mismatch",
        "parent_checkpoint_state_step",
    ],
)
def test_selected_request_result_and_intervention_cross_references(capture, mutation):
    export, _, _ = copy.deepcopy(capture)
    b = export["bundle"]
    parent_export = b["parent_evidence"]
    parent = parent_export["bundle"]
    meta = b["metadata"]
    source = next(e for e in parent["events"] if e["event_id"] == meta["source_event"])
    source_request = next(e for e in parent["events"] if e["event_id"] == source["parent"])
    intervention = next(e for e in b["events"] if e["kind"] == "INTERVENTION_APPLIED")
    child_request = next(e for e in b["events"] if e["event_id"] == intervention["parent"])
    child_result = next(
        e
        for e in b["events"]
        if e["parent"] == child_request["event_id"] and e["kind"] == "TOOL_CALL_COMPLETED"
    )
    if mutation == "parent_request_checkpoint":
        source_request["checkpoint"] = next(
            c["id"] for c in parent["checkpoints"] if c["id"] != source["checkpoint"]
        )
    elif mutation == "parent_request_step":
        source_request["step"] += 1
    elif mutation == "child_result_checkpoint":
        child_result["checkpoint"] = next(
            c["id"] for c in b["checkpoints"] if c["id"] != child_request["checkpoint"]
        )
    elif mutation == "child_result_step":
        child_result["step"] += 1
    elif mutation == "replacement_mismatch":
        intervention["payload"]["replacement"]["note"] = "different synthetic annotation"
    else:
        cp = next(c for c in parent["checkpoints"] if c["id"] == meta["source_checkpoint"])
        cp["body"]["state"]["step"] += 1
        cp["digest"] = digest(cp["body"])
    rehash(parent_export)
    with pytest.raises(GFError, match="ancestry|branch|intervention"):
        verify_bundle(rehash(export))


def test_terminal_scripted_branch_with_uncaptured_content_is_not_complete(capture):
    export, _, _ = copy.deepcopy(capture)
    export["bundle"]["events"][-1]["capture_complete"] = False
    actual = verify_bundle(rehash(export))
    assert (
        actual["valid"]
        and actual["ledger_complete"]
        and not actual["content_complete"]
        and not actual["complete"]
    )


@pytest.mark.parametrize("kind", ["BRANCH_CREATED", "INTERVENTION_APPLIED", "TOOL_CALL_COMPLETED"])
def test_uncaptured_marker_content_is_not_assumed_or_compared(capture, kind):
    export, _, _ = copy.deepcopy(capture)
    events = export["bundle"]["events"]
    if kind == "TOOL_CALL_COMPLETED":
        intervention = next(e for e in events if e["kind"] == "INTERVENTION_APPLIED")
        event = next(e for e in events if e["kind"] == kind and e["parent"] == intervention["parent"])
    else:
        event = next(e for e in events if e["kind"] == kind)
    event["capture_complete"] = False
    event["payload"] = {"capture": "OVERSIZED"}
    actual = verify_bundle(rehash(export))
    assert (
        actual["valid"]
        and actual["ledger_complete"]
        and not actual["complete"]
        and not actual["content_complete"]
    )


def test_terminal_sdk_keeps_legacy_ledger_semantics_and_reports_missing_content(tmp_path):
    store = Store(tmp_path / "sdk.db")
    rid = store.create({"name": "metadata-only test"})
    store.append(rid, "RUN_STARTED", {"synthetic": True})
    store.append(rid, "RUN_COMPLETED", {"synthetic": True})
    actual = verify_bundle(store.export(rid))
    assert (
        actual["valid"]
        and actual["complete"]
        and actual["ledger_complete"]
        and not actual["content_complete"]
    )


def test_interrupted_branch_after_intervention_without_completion(capture):
    export, _, _ = copy.deepcopy(capture)
    events = export["bundle"]["events"]
    idx = next(i for i, e in enumerate(events) if e["kind"] == "INTERVENTION_APPLIED")
    export["bundle"]["events"] = events[: idx + 1]
    actual = verify_bundle(rehash(export))
    assert (
        actual["valid"]
        and not actual["ledger_complete"]
        and not actual["content_complete"]
        and not actual["complete"]
    )


@pytest.mark.parametrize("mutation", ["checkpoint", "step", "state_step"])
def test_runtime_refuses_inconsistent_selected_source_before_creating_child(tmp_path, mutation):
    from ghostframe.policies import CapturePolicy
    from ghostframe.runtime import VERSION, initial_state

    store = Store(tmp_path / "source-reference.db")
    engine = Engine(store)
    fixture = flagship()
    good = engine.run(fixture)
    outcome = store.summary(good)["outcome"]
    ticket = next(
        e["payload"]
        for e in store.events(good)
        if e["tool"] == "read_ticket" and e["kind"] == "TOOL_CALL_COMPLETED"
    )

    # A deliberately malformed but structurally hash-consistent synthetic ledger, never a real capture.
    rid = store.create(
        {
            "name": "synthetic reference contract",
            "fixture": fixture,
            "driver_version": VERSION,
            "provenance": "RECORDED",
        },
        policy=CapturePolicy(mode="synthetic_fixture"),
    )
    store.append(rid, "RUN_STARTED", {"driver": VERSION})
    state = initial_state(fixture)
    cp1 = store.checkpoint(rid, state)
    cp2 = store.checkpoint(rid, state)
    request_step = 1 if mutation == "state_step" else 0
    result_step = 1 if mutation in {"step", "state_step"} else 0
    request = store.append(
        rid,
        "TOOL_CALL_REQUESTED",
        {"ticket_id": "task-001"},
        tool="read_ticket",
        checkpoint=cp1,
        step=request_step,
    )
    result = store.append(
        rid,
        "TOOL_CALL_COMPLETED",
        ticket,
        parent=request["event_id"],
        tool="read_ticket",
        checkpoint=cp2 if mutation == "checkpoint" else cp1,
        step=result_step,
    )
    store.append(rid, "RUN_COMPLETED", outcome)
    original = store.export(rid)
    run_count = len(store.runs())
    with pytest.raises(GFError, match="checkpoint|step"):
        engine.fork(rid, result["event_id"], ticket)
    assert len(store.runs()) == run_count and store.export(rid) == original


def test_child_result_flag_false_is_not_complete_even_if_payload_present(capture):
    export, _, _ = copy.deepcopy(capture)
    events = export["bundle"]["events"]
    iv = next(e for e in events if e["kind"] == "INTERVENTION_APPLIED")
    child = next(e for e in events if e["parent"] == iv["parent"] and e["kind"] == "TOOL_CALL_COMPLETED")
    child["capture_complete"] = False
    actual = verify_bundle(rehash(export))
    assert (
        actual["valid"]
        and actual["ledger_complete"]
        and not actual["content_complete"]
        and not actual["complete"]
    )


@pytest.mark.parametrize("mutation", ["result_before_intervention", "successful_terminal_without_result"])
def test_child_result_must_follow_intervention_and_exist_for_success(capture, mutation):
    export, _, _ = copy.deepcopy(capture)
    events = export["bundle"]["events"]
    iv = next(e for e in events if e["kind"] == "INTERVENTION_APPLIED")
    child = next(e for e in events if e["parent"] == iv["parent"] and e["kind"] == "TOOL_CALL_COMPLETED")
    if mutation == "result_before_intervention":
        events.remove(child)
        events.insert(events.index(iv), child)
    else:
        events.remove(child)
    with pytest.raises(GFError, match="ancestry|branch|intervention"):
        verify_bundle(rehash(export))


def test_child_checkpoint_cannot_claim_other_starting_state(capture):
    export, _, _ = copy.deepcopy(capture)
    b = export["bundle"]
    iv = next(e for e in b["events"] if e["kind"] == "INTERVENTION_APPLIED")
    request = next(e for e in b["events"] if e["event_id"] == iv["parent"])
    cp = next(c for c in b["checkpoints"] if c["id"] == request["checkpoint"])
    cp["body"]["state"]["logical_clock"] += 1
    cp["digest"] = digest(cp["body"])
    with pytest.raises(GFError, match="ancestry|branch|intervention"):
        verify_bundle(rehash(export))


@pytest.mark.parametrize(
    ("approved", "contradictory"),
    [(False, 0), (True, 1), (False, 0.0), (False, "false")],
)
def test_captured_replacement_json_type_must_match_result(tmp_path, approved, contradictory):
    store = Store(tmp_path / "typed-capture.db")
    engine = Engine(store)
    rid = engine.run(flagship())
    source = next(
        e for e in store.events(rid) if e["kind"] == "TOOL_CALL_COMPLETED" and e["tool"] == "read_ticket"
    )
    replacement = {**source["payload"], "approved": approved}
    branch = engine.fork(rid, source["event_id"], replacement)["branch_id"]
    export = store.export(branch)
    assert verify_bundle(export)["valid"]
    marker = next(e for e in export["bundle"]["events"] if e["kind"] == "INTERVENTION_APPLIED")
    marker["payload"]["replacement"]["approved"] = contradictory
    with pytest.raises(GFError, match="replacement contradicts child result"):
        verify_bundle(rehash(export))
