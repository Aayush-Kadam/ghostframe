"""Offline bundle verification independent of the producing SQLite database."""

from typing import NoReturn

from .models import Event, GFError, digest
from .store import ANCHOR

_SCRIPTED_DRIVERS = {"document-agent.v1", "document-agent.v2"}
_ANCESTRY_FIELDS = ("parent_id", "source_event", "source_checkpoint", "fork_step", "shared_prefix_end")


def _branch_error(message: str) -> NoReturn:
    raise GFError("INTEGRITY_VIOLATION", "Scripted branch ancestry: " + message)


def _verify_scripted_ancestry(bundle: dict, parent_result: dict | None) -> None:
    """Check cross-references, not signatures or a computational replay."""
    metadata = bundle["metadata"]
    driver = metadata.get("driver_version")
    events = bundle["events"]
    markers = [e for e in events if e["kind"] == "BRANCH_CREATED"]
    interventions = [e for e in events if e["kind"] == "INTERVENTION_APPLIED"]
    if metadata.get("provenance") != "REEXECUTED_SCRIPTED":
        if driver in _SCRIPTED_DRIVERS and (markers or interventions):
            _branch_error("marker without scripted branch provenance")
        return
    if driver not in _SCRIPTED_DRIVERS or not metadata.get("parent_id") or parent_result is None:
        _branch_error("missing supported parent or driver")
    parent = bundle["parent_evidence"]["bundle"]
    source = next((e for e in parent["events"] if e["event_id"] == metadata.get("source_event")), None)
    if (
        not parent_result.get("complete")
        or parent["events"][-1]["kind"] != "RUN_COMPLETED"
        or parent["metadata"].get("driver_version") != driver
        or parent["metadata"].get("provenance") == "REEXECUTED_SCRIPTED"
        or not all(e["capture_complete"] for e in parent["events"])
    ):
        _branch_error("parent is not a complete supported source capture")
    if not source or source["kind"] != "TOOL_CALL_COMPLETED" or source["tool"] != "read_ticket":
        _branch_error("source event is not a successful parent read_ticket response")
    checkpoint = metadata.get("source_checkpoint")
    if (
        not checkpoint
        or checkpoint != source["checkpoint"]
        or not any(cp["id"] == checkpoint for cp in parent["checkpoints"])
    ):
        _branch_error("source checkpoint does not match the parent response")
    if (
        type(metadata.get("fork_step")) is not int
        or type(metadata.get("shared_prefix_end")) is not int
        or metadata["fork_step"] != source["step"]
        or metadata["fork_step"] < 0
        or metadata["shared_prefix_end"] != source["seq"] - 1
        or metadata["shared_prefix_end"] < 0
    ):
        _branch_error("fork step or shared prefix does not match the parent response")
    source_request = next((e for e in parent["events"] if e["event_id"] == source["parent"]), None)
    source_state = next(cp["body"]["state"] for cp in parent["checkpoints"] if cp["id"] == checkpoint)
    if (
        not source_request
        or source_request["kind"] != "TOOL_CALL_REQUESTED"
        or source_request["tool"] != "read_ticket"
        or source_request["checkpoint"] != checkpoint
        or source_request["step"] != metadata["fork_step"]
        or not isinstance(source_state, dict)
        or type(source_state.get("step")) is not int
        or source_state["step"] != metadata["fork_step"]
    ):
        _branch_error("parent request/response checkpoint or step is inconsistent")
    if len(markers) > 1 or len(interventions) > 1:
        _branch_error("duplicate branch or intervention marker")
    if markers:
        marker = markers[0]
        payload = marker["payload"]
        if marker["seq"] != 1:
            _branch_error("branch-created marker is not immediately after run start")
        if marker["capture_complete"] and not isinstance(payload, dict):
            _branch_error("captured branch-created marker is missing its payload")
        if isinstance(payload, dict):
            for key in _ANCESTRY_FIELDS:
                if key not in payload and not marker["capture_complete"]:
                    continue
                value = payload.get(key)
                if value == "[REDACTED]" and not marker["capture_complete"]:
                    continue
                if type(value) is not type(metadata[key]) or value != metadata[key]:
                    _branch_error("branch-created marker contradicts metadata")
    result = None
    if interventions:
        intervention = interventions[0]
        payload = intervention["payload"]
        request = next((e for e in events if e["event_id"] == intervention["parent"]), None)
        if (
            not markers
            or intervention["tool"] != "read_ticket"
            or intervention["step"] != metadata["fork_step"]
            or not request
            or request["kind"] != "TOOL_CALL_REQUESTED"
            or request["tool"] != "read_ticket"
            or request["step"] != metadata["fork_step"]
            or not request["checkpoint"]
        ):
            _branch_error("intervention does not identify the parent response and child request")
        if intervention["capture_complete"] and not isinstance(payload, dict):
            _branch_error("captured intervention is missing its payload")
        if isinstance(payload, dict):
            for key, expected in (
                ("type", "REPLACE_TOOL_RESULT"),
                ("source_event", metadata["source_event"]),
            ):
                if key not in payload and not intervention["capture_complete"]:
                    continue
                value = payload.get(key)
                if value == "[REDACTED]" and not intervention["capture_complete"]:
                    continue
                if value != expected:
                    _branch_error("intervention marker contradicts parent response")
        child_checkpoint = next(
            (cp for cp in bundle["checkpoints"] if cp["id"] == request["checkpoint"]), None
        )
        child_state = child_checkpoint["body"]["state"] if child_checkpoint else None
        if (
            not isinstance(child_state, dict)
            or type(child_state.get("step")) is not int
            or child_state["step"] != metadata["fork_step"]
            or digest(child_state) != digest(source_state)
        ):
            _branch_error("child request checkpoint is not the parent pre-call state")
        result = next(
            (
                e
                for e in events
                if e["parent"] == request["event_id"]
                and e["kind"] in {"TOOL_CALL_COMPLETED", "TOOL_CALL_FAILED"}
            ),
            None,
        )
        if result:
            if (
                result["kind"] != "TOOL_CALL_COMPLETED"
                or result["seq"] <= intervention["seq"]
                or result["checkpoint"] != request["checkpoint"]
                or result["step"] != request["step"]
            ):
                _branch_error("child result must follow intervention and match request checkpoint/step")
            if (
                intervention["capture_complete"]
                and result["capture_complete"]
                and (
                    not isinstance(payload, dict)
                    or "replacement" not in payload
                    or digest(payload["replacement"]) != digest(result["payload"])
                )
            ):
                _branch_error("captured intervention replacement contradicts child result")
    if events[-1]["kind"] == "RUN_COMPLETED" and (not markers or not interventions or not result):
        _branch_error("completed branch has missing intervention or result evidence")


def verify_bundle(export: dict) -> dict:
    try:
        bundle = export["bundle"]
        if bundle["schema_version"] != 1 or digest(bundle, "ghostframe.bundle.v1") != export["digest"]:
            raise GFError("BUNDLE_CORRUPT", "Bundle digest or schema mismatch")
        rid = bundle["metadata"]["id"]
        checkpoints = {cp["id"]: cp for cp in bundle["checkpoints"]}
        if len(checkpoints) != len(bundle["checkpoints"]):
            raise GFError("CHECKPOINT_CORRUPT", "Duplicate exported checkpoint identity")
        for cp in checkpoints.values():
            if (
                cp["body"]["run_id"] != rid
                or cp["body"]["schema_version"] != 1
                or digest(cp["body"]) != cp["digest"]
            ):
                raise GFError("CHECKPOINT_CORRUPT", "Exported checkpoint mismatch")
        previous = ANCHOR
        seen: dict[str, dict] = {}
        requests: set[str] = set()
        completed: set[str] = set()
        terminal = False
        for seq, raw in enumerate(bundle["events"]):
            event = Event.model_validate(raw).model_dump()
            if terminal or event["event_id"] in seen:
                raise GFError(
                    "INTEGRITY_VIOLATION", "Duplicate event or event after finalization", {"seq": seq}
                )
            body = {k: v for k, v in event.items() if k != "event_digest"}
            if (
                event["seq"] != seq
                or event["run_id"] != rid
                or event["previous_digest"] != previous
                or digest(body, "ghostframe.event.v1") != event["event_digest"]
                or digest(event["payload"], "ghostframe.payload.v1") != event["payload_hash"]
            ):
                raise GFError("INTEGRITY_VIOLATION", "Exported ledger mismatch", {"seq": seq})
            if event["parent"] and event["parent"] not in seen:
                raise GFError("INTEGRITY_VIOLATION", "Exported parent is missing")
            if event["kind"] == "TOOL_CALL_REQUESTED":
                requests.add(event["event_id"])
            elif event["kind"] in {"TOOL_CALL_COMPLETED", "TOOL_CALL_FAILED"}:
                parent = seen.get(event["parent"], {})
                if (
                    parent.get("kind") != "TOOL_CALL_REQUESTED"
                    or parent.get("tool") != event["tool"]
                    or event["parent"] in completed
                ):
                    raise GFError("INTEGRITY_VIOLATION", "Invalid exported tool completion", {"seq": seq})
                completed.add(event["parent"])
            if event["checkpoint"] and event["checkpoint"] not in checkpoints:
                raise GFError("CHECKPOINT_MISSING", "Exported checkpoint is missing")
            previous = event["event_digest"]
            seen[event["event_id"]] = event
            terminal = event["kind"] in {"RUN_COMPLETED", "RUN_FAILED"}
        if not seen or bundle["events"][0]["kind"] != "RUN_STARTED":
            raise GFError("MISSING_CAPTURE", "Bundle has no run start")
        parent_result = None
        if bundle["metadata"].get("parent_id"):
            parent = bundle["parent_evidence"]
            parent_result = verify_bundle(parent)
            if parent["bundle"]["metadata"]["id"] != bundle["metadata"]["parent_id"]:
                raise GFError("INTEGRITY_VIOLATION", "Branch parent mismatch")
        _verify_scripted_ancestry(bundle, parent_result)
        ledger_complete = terminal and requests == completed
        content_complete = ledger_complete and all(e["capture_complete"] for e in seen.values())
        scripted_branch = bundle["metadata"].get("provenance") == "REEXECUTED_SCRIPTED"
        return {
            "valid": True,
            "run_id": rid,
            "events": len(seen),
            "head": previous,
            # Preserve legacy ledger completeness for SDK/ordinary records, but
            # scripted intervention evidence cannot be called complete if content is missing.
            "complete": content_complete if scripted_branch else ledger_complete,
            "ledger_complete": ledger_complete,
            "content_complete": content_complete,
            "limitation": "Checks structural integrity and recorded capture flags, not independent signatures or computational replay",
        }
    except GFError:
        raise
    except (ValueError, KeyError, TypeError):
        raise GFError("BUNDLE_CORRUPT", "Evidence does not match the supported bundle schema") from None
