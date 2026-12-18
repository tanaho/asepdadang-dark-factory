#!/usr/bin/env python3
"""Map a preserved full Band CLI transcript to the local checker contract."""
from __future__ import annotations

import json
import pathlib
import re


ROOT = pathlib.Path(__file__).resolve().parents[1]
SOURCE = ROOT / "room-cli-export.original.json"
DESTINATION = ROOT / "room.json"


def camel_case(key: str) -> str:
    return re.sub(r"_([a-z0-9])", lambda match: match.group(1).upper(), key)


def participants_from(messages: list[dict]) -> list[dict]:
    participants: dict[str, dict] = {}
    for message in messages:
        membership = message.get("membership") or {}
        for participant in (membership.get("actor"), membership.get("participant")):
            if not isinstance(participant, dict) or not participant.get("id"):
                continue
            participants.setdefault(participant["id"], {
                "id": participant["id"],
                "name": participant.get("name") or participant["id"],
                "participantType": participant.get("participant_type"),
            })

    for message in messages:
        participant_id = message.get("sender_id")
        if not participant_id:
            continue
        participants.setdefault(participant_id, {
            "id": participant_id,
            "name": message.get("sender_name") or participant_id,
            "participantType": message.get("sender_type"),
        })
    return list(participants.values())


def normalize(source: dict) -> dict:
    messages = source.get("messages")
    if not isinstance(messages, list) or not all(isinstance(item, dict) for item in messages):
        raise ValueError("Source must contain a list of message objects")
    room_id = source.get("room_id")
    if not room_id:
        raise ValueError("Source must contain room_id")

    normalized_messages = []
    for message in messages:
        normalized = {}
        for key, value in message.items():
            target_key = camel_case(key)
            if target_key in normalized:
                raise ValueError(f"Field mapping collision at {target_key!r}")
            normalized[target_key] = value
        normalized["threadId"] = message.get("thread_id")
        normalized_messages.append(normalized)

    return {
        "exportedAt": source.get("exported_at"),
        "filters": source.get("filters", {}),
        "messages": normalized_messages,
        "room": {
            "id": room_id,
            "participants": participants_from(messages),
        },
        "scope": source.get("scope", "full"),
        "normalization": {
            "sourceFile": SOURCE.name,
            "sourceFormat": "full paginated Band CLI transcript",
            "sourceExportedFrom": source.get("exported_from"),
            "method": "Snake-case message keys mapped to camelCase; message values and order preserved.",
            "derivedFields": {
                "exportedAt": "null because the CLI source does not include an export timestamp",
                "filters": "empty object because the source is the full unfiltered transcript",
                "room.participants": "derived from source membership events and sender records",
                "scope": "full because the source contains the complete paginated room transcript",
                "threadId": "null where absent because the CLI source does not include thread IDs",
            },
            "consoleExport": False,
        },
    }


def main() -> None:
    source = json.loads(SOURCE.read_text(encoding="utf-8"))
    normalized = normalize(source)
    DESTINATION.write_text(
        json.dumps(normalized, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )
    print(f"Normalized {len(normalized['messages'])} messages into {DESTINATION.name}")


if __name__ == "__main__":
    main()
