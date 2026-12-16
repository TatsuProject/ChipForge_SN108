#!/usr/bin/env python3
# neurons/validator_utils/weight_plans.py
"""Varying weights: the challenge server's plan for each tempo of the subnet.

When the server has varying weights switched on, /validator/sync carries `weight_plans`: for the
current tempo and the next few, what every paid record gets (as a fraction of the miners' emission)
and how the burned part is split between the burn UID and a second neuron of the subnet owner.
The values differ from tempo to tempo and only the validators that get the record ladder receive
them, so a validator that copies weights from the chain (one tempo late, commit-reveal) sets other
weights and loses trust.

A tempo is identified by the chain's own counter (SubnetEpochIndex), which this validator reads
itself: the plan with that number is applied, nothing else. No plan for the current tempo (the
server has the feature off, could not be reached for longer than the plans it sent ahead, or
withholds the ladder) = the plain record ladder, exactly as without this module.

The plans are kept on disk so a restart inside a tempo sets the same weights again.
"""

import logging
import math
from typing import Dict, List, Optional

from .storage import atomic_write_json, data_path, load_json

logger = logging.getLogger(__name__)

KEEP_PAST = 2            # tempos kept behind the newest one received (for the log, never applied again)


def _valid_plan(plan: Dict) -> Dict:
    """The plan with only what is used, or ValueError."""
    epoch = int(plan["epoch"])
    if epoch < 0:
        raise ValueError("epoch below 0")
    split = float(plan.get("burn_split", 0.0))
    if not (math.isfinite(split) and 0.0 <= split <= 1.0):
        raise ValueError(f"burn_split {split} outside 0-1")
    entries, total = [], 0.0
    for e in plan.get("entries") or []:
        hotkey, share = e["hotkey"], float(e["share"])
        if not isinstance(hotkey, str) or not hotkey:
            raise ValueError("hotkey must be a non-empty string")
        if not (math.isfinite(share) and 0.0 <= share <= 1.0):
            raise ValueError(f"share {share} outside 0-1")
        total += share
        entries.append({"hotkey": hotkey, "share": share, "kind": str(e.get("kind") or "place"),
                        "submission_id": str(e.get("submission_id") or "")})
    if total > 1.0 + 1e-4:
        raise ValueError(f"shares add up to {total:g}, above 1")
    return {"epoch": epoch, "burn_split": split, "entries": entries}


class WeightPlans:
    """The plans received from the server, by tempo number."""

    def __init__(self, state_file: str = "weight_plans.json"):
        self.state_file = data_path(state_file)
        self.plans: Dict[int, Dict] = {}
        self.burn_hotkey_2: Optional[str] = None
        data = load_json(self.state_file)
        if isinstance(data, dict):
            try:
                self.plans = {p["epoch"]: p for p in (_valid_plan(x) for x in data.get("plans", []))}
                self.burn_hotkey_2 = data.get("burn_hotkey_2") or None
            except (KeyError, TypeError, ValueError) as e:
                logger.error(f"Ignoring stored weight plans ({e})")
                self.plans = {}
        if self.plans:
            logger.info(f"Weight plans loaded from disk: tempos {min(self.plans)}-{max(self.plans)}")

    @property
    def active(self) -> bool:
        return bool(self.plans)

    def update(self, payload: Optional[Dict]) -> bool:
        """Adopt the server's weight_plans. A plan sent again for a tempo replaces the stored one (the server
        draws a plan again when a record is voided). Returns True when something changed."""
        if not isinstance(payload, dict) or not isinstance(payload.get("plans"), list):
            return False
        try:
            received = {p["epoch"]: p for p in (_valid_plan(x) for x in payload["plans"])}
            burn_2 = payload.get("burn_hotkey_2") or None
            if burn_2 is not None and not isinstance(burn_2, str):
                raise ValueError("burn_hotkey_2 must be a string")
        except (KeyError, TypeError, ValueError) as e:
            logger.error(f"Ignoring malformed weight_plans from server (keeping the previous ones): {e}")
            return False
        if not received:
            return False
        merged = {**self.plans, **received}
        newest = max(received)
        merged = {e: p for e, p in merged.items() if e >= min(received) - KEEP_PAST and e <= newest}
        if merged == self.plans and burn_2 == self.burn_hotkey_2:
            return False
        if not self.plans:
            logger.info(f"Challenge server sends varying weights: plans for tempos {min(received)}-{newest}"
                        + (f", second burn hotkey {burn_2[:12]}..." if burn_2 else ", one burn UID"))
        self.plans, self.burn_hotkey_2 = merged, burn_2
        self._save()
        return True

    def clear(self) -> bool:
        """The server was reached and sends no plans: back to the plain ladder. True when there were plans."""
        had = bool(self.plans)
        self.plans, self.burn_hotkey_2 = {}, None
        try:
            self.state_file.unlink()
        except FileNotFoundError:
            pass
        if had:
            logger.info("Challenge server sends no varying weights any more: paying the plain record ladder")
        return had

    def current(self, epoch: Optional[int]) -> Optional[Dict]:
        """The plan of tempo `epoch` (the chain's SubnetEpochIndex), or None."""
        if epoch is None:
            return None
        return self.plans.get(int(epoch))

    def _save(self) -> None:
        atomic_write_json(self.state_file, {"burn_hotkey_2": self.burn_hotkey_2,
                                            "plans": [self.plans[e] for e in sorted(self.plans)]})


def read_epoch(subtensor, netuid: int) -> Optional[int]:
    """The subnet's tempo number on chain (SubnetEpochIndex), or None when it can't be read."""
    try:
        value = subtensor.query_subtensor("SubnetEpochIndex", params=[int(netuid)])
        value = getattr(value, "value", value)
        return int(value) if value is not None else None
    except Exception as e:
        logger.debug(f"Could not read the subnet's tempo number: {e}")
        return None
