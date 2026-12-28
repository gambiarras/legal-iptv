"""Restrict individual published identities to existing operator-owned routes."""

import hashlib
import json
import re
from pathlib import Path

from legal_iptv.models import Channel
from legal_iptv.services.aggregation_phases import DecisionLedger


# Persist separately from the source snapshot replaced by the scheduler.
POLICY_FILE = Path(__file__).resolve().parents[2] / ".local" / "official-transports.json"


def load_transport_pins() -> dict[str, str]:
    try:
        pins = json.loads(POLICY_FILE.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return {}
    if not isinstance(pins, dict) or any(
        not key.strip() or not isinstance(value, str)
        or not re.fullmatch(r"[a-f0-9]{64}", value)
        for key, value in pins.items()
    ):
        raise ValueError("Invalid private transport policy")
    return pins


def restrict_transports(
    channels: list[Channel], pins: dict[str, str], ledger: DecisionLedger,
) -> list[Channel]:
    if not pins:
        return channels
    allowed = []
    for channel in channels:
        expected = pins.get(channel.tvg_id or "")
        if expected is not None and not (
            channel.source == "extra"
            and channel.id == channel.tvg_id
            and not channel.epg_id_ambiguous
            and not channel.request_headers
            and hashlib.sha256(channel.stream_url.encode("utf-8")).hexdigest() == expected
        ):
            ledger.record(channel, "transport_policy", "eligibility")
            continue
        allowed.append(channel)
    return allowed
