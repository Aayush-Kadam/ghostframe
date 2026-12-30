"""Offline bundle verification independent of the producing SQLite database."""

from .models import Event, GFError, digest
from .store import ANCHOR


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
                raise GFError("INTEGRITY_VIOLATION", "Duplicate event or event after finalization", {"seq": seq})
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
        if bundle["metadata"].get("parent_id"):
            parent = bundle["parent_evidence"]
            verify_bundle(parent)
            if parent["bundle"]["metadata"]["id"] != bundle["metadata"]["parent_id"]:
                raise GFError("INTEGRITY_VIOLATION", "Branch parent mismatch")
        return {
            "valid": True,
            "run_id": rid,
            "events": len(seen),
            "head": previous,
            "complete": terminal and requests == completed,
            "limitation": "Checks integrity, not independent signatures or computational replay",
        }
    except GFError:
        raise
    except (ValueError, KeyError, TypeError):
        raise GFError("BUNDLE_CORRUPT", "Evidence does not match the supported bundle schema") from None
