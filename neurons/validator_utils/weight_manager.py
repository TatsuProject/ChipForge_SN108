#!/usr/bin/env python3
"""
Weight Manager for ChipForge Validator

Every weight decision goes through two steps:

  1. The validator picks a *target*: burn, reward winner X, or pay the record ladder's places
     (WeightTarget).
  2. apply() turns the target into chain weights with ONE policy (build()):
       - the miners get `miner_emission_percentage` (a single winner all of it; ladder places their
         share of it), the rest goes to the burn UID
       - a winner / place whose hotkey is unregistered, the burn UID or has a banned coldkey gets
         nothing: a ladder shares that part among the remaining places, and burns it when none is left
       - burn everything when emissions are banned
     and submits them only when they changed, or when a periodic refresh is due
     (so the validator stays active on chain), and only when the chain's weights
     rate limit allows it. A changed target that is rate limited stays pending and
     is submitted as soon as the window reopens.

The chain call runs in a worker thread so it never blocks the validator's event loop,
and success is read from ExtrinsicResponse.success (the response object itself is
always truthy).
"""

import asyncio
import logging
import time
from dataclasses import dataclass
from typing import Dict, List, Optional, Set, Tuple

logger = logging.getLogger(__name__)

BURN_UID = 0


@dataclass(frozen=True)
class WeightTarget:
    """What the validator wants to reward right now."""
    winner_hotkey: Optional[str] = None   # None = burn (unless `places` is set)
    reason: str = ""
    # Record ladder: ((hotkey, share), ...) with shares summing to 1; overrides winner_hotkey.
    # A hotkey can appear more than once (repeat_hotkeys): it is paid the sum of its places.
    places: Tuple[Tuple[str, float], ...] = ()
    # Indexes into `places` of the places the server marked banned (coldkey banned permanently or
    # for that record's quest): never paid, whatever quest is current. Per place, not per hotkey:
    # the same hotkey's record of another quest is still paid.
    banned: Tuple[int, ...] = ()
    # Varying weights (weight_plans.py): the server's plan for this tempo. ((hotkey, share), ...) with shares
    # of the miners' emission that need not add up to 1 (the rest is burned); overrides `places`.
    plan_epoch: Optional[int] = None
    plan: Tuple[Tuple[str, float], ...] = ()
    # ((hotkey, share), ...): parts of the burned weight that go to other burn neurons of the subnet owner;
    # what is left goes to the burn UID
    burn_shares: Tuple[Tuple[str, float], ...] = ()

    @classmethod
    def burn(cls, reason: str = "") -> "WeightTarget":
        return cls(None, reason)

    @classmethod
    def planned(cls, plan: Dict, reason: str = "") -> "WeightTarget":
        """From weight_plans.current(): the server's weights for one tempo."""
        entries = tuple((e["hotkey"], round(float(e["share"]), 9)) for e in plan.get("entries", []))
        burn = tuple((b["hotkey"], round(float(b["share"]), 9)) for b in plan.get("burn_shares") or [])
        return cls(None, reason, plan_epoch=int(plan["epoch"]), plan=entries, burn_shares=burn)

    @classmethod
    def winner(cls, hotkey: str, reason: str = "") -> "WeightTarget":
        return cls(hotkey, reason)

    @classmethod
    def ladder(cls, places: List[Dict], reason: str = "") -> "WeightTarget":
        """From reward_ladder.places(): no place = burn."""
        held = tuple((p["hotkey"], round(float(p["share"]), 9)) for p in places)
        banned = tuple(i for i, p in enumerate(places) if p.get("banned"))
        return cls(None, reason, held, banned) if held else cls.burn(reason)

    def describe(self) -> str:
        if self.plan_epoch is not None:
            paid = ", ".join(f"{hk[:8]}... {s * 100:.1f}%" for hk, s in self.plan) or "nobody paid"
            return f"tempo {self.plan_epoch} plan: {paid}"
        if self.places:
            return "ladder " + ", ".join(f"{hk[:8]}... {s * 100:.1f}%" for hk, s in self.places)
        return f"winner {self.winner_hotkey[:12]}..." if self.winner_hotkey else "burn"


def weights_vector(uids: List[int], weights: List[float]) -> str:
    """The exact vector sent to set_weights, e.g. "[UID 0: 0.9, UID 4: 0.086207, UID 2: 0.013793] (sum 1)"."""
    pairs = ", ".join(f"UID {u}: {w:g}" for u, w in zip(uids, weights))
    return f"[{pairs}] (sum {round(sum(weights), 6):g})"


def response_succeeded(response) -> bool:
    """bittensor>=10 returns ExtrinsicResponse, which is always truthy (it defines
    __len__ == 2). Read .success; accept plain bools / (success, msg) tuples too."""
    if response is None:
        return False
    if hasattr(response, "success"):
        return bool(response.success)
    if isinstance(response, tuple) and response:
        return bool(response[0])
    return bool(response)


class WeightManager:
    """Builds and submits weights on the blockchain"""

    def __init__(self, wallet, subtensor, metagraph, config,
                 miner_emission_percentage: float = 100.0, refresh_seconds: int = 1200):
        self.wallet = wallet
        self.subtensor = subtensor
        self.metagraph = metagraph
        self.config = config
        self.miner_emission_percentage = max(0.0, min(100.0, float(miner_emission_percentage)))
        self.refresh_seconds = refresh_seconds

        self._last_applied: Optional[Tuple[Tuple[int, ...], Tuple[float, ...]]] = None
        self._last_applied_at: float = 0.0
        self._last_description: Optional[str] = None
        self._last_applied_wall: Optional[float] = None
        self._pending_logged: Optional[Tuple] = None
        # Backoff after a failed submission (unregistered hotkey, RPC down, ...): the same
        # weights are retried after 30s, 60s, ... up to 10 min instead of every loop.
        self._failed_key: Optional[Tuple] = None
        self._failures = 0
        self._retry_at = 0.0

    # ------------------------------------------------------------------
    # Metagraph lookups
    # ------------------------------------------------------------------

    def _get_coldkey_for_uid(self, uid: int) -> Optional[str]:
        """Resolve coldkey for a UID from the metagraph, if available."""
        try:
            coldkeys = getattr(self.metagraph, 'coldkeys', None)
            if coldkeys is not None and 0 <= uid < len(coldkeys):
                return coldkeys[uid]
        except Exception as e:
            logger.error(f"Error resolving coldkey for UID {uid}: {e}")
        return None

    def get_hotkey_uid(self, hotkey: str) -> Optional[int]:
        """Get UID for hotkey on current subnet"""
        try:
            hotkeys = list(getattr(self.metagraph, 'hotkeys', []) or [])
            if hotkey in hotkeys:
                return hotkeys.index(hotkey)
            return None
        except Exception as e:
            logger.error(f"Error getting UID for hotkey: {e}")
            return None

    # ------------------------------------------------------------------
    # Policy
    # ------------------------------------------------------------------

    def build(self, target: WeightTarget, banned_coldkeys: Optional[Set[str]] = None,
              ban_emissions: bool = False) -> Tuple[List[int], List[float], str]:
        """Turn a target into (uids, weights, description). Pure: no chain calls."""
        burn = ([BURN_UID], [1.0])

        if target.plan_epoch is not None:
            return self._build_plan(target, banned_coldkeys, ban_emissions)
        if ban_emissions:
            return (*burn, f"burn (emissions banned by challenge server; {target.reason})")
        if target.places:
            return self._build_ladder(target, banned_coldkeys)
        if not target.winner_hotkey:
            return (*burn, f"burn ({target.reason})")

        hotkey = target.winner_hotkey
        uid = self.get_hotkey_uid(hotkey)
        if uid is None:
            return (*burn, f"burn (winner {hotkey[:12]}... not registered on subnet)")
        if uid == BURN_UID:
            return (*burn, f"burn (winner {hotkey[:12]}... is the burn UID)")
        coldkey = self._get_coldkey_for_uid(uid)
        if banned_coldkeys and coldkey and coldkey in banned_coldkeys:
            return (*burn, f"burn (winner UID {uid} coldkey {coldkey[:12]}... is banned)")

        miner_fraction = self.miner_emission_percentage / 100.0
        if miner_fraction >= 1.0:
            return [uid], [1.0], f"winner UID {uid} ({hotkey[:12]}...) 100% ({target.reason})"
        if miner_fraction <= 0.0:
            return (*burn, f"burn (miner emission percentage is 0; winner UID {uid})")
        return (
            [BURN_UID, uid],
            [round(1.0 - miner_fraction, 6), round(miner_fraction, 6)],
            f"winner UID {uid} ({hotkey[:12]}...) {self.miner_emission_percentage:g}%, "
            f"burn {100 - self.miner_emission_percentage:g}% ({target.reason})",
        )

    def payability(self, hotkey: str, banned_coldkeys: Optional[Set[str]] = None) -> Tuple[Optional[int], Optional[str]]:
        """(uid or None, why it cannot be paid or None), for logs."""
        _, why = self._unpayable(hotkey, banned_coldkeys)
        return self.get_hotkey_uid(hotkey), why

    def _unpayable(self, hotkey: str, banned_coldkeys: Optional[Set[str]]) -> Tuple[Optional[int], Optional[str]]:
        """(uid, None) when hotkey can be paid, else (None, why not)."""
        uid = self.get_hotkey_uid(hotkey)
        if uid is None:
            return None, "not registered"
        if uid == BURN_UID:
            return None, "is the burn UID"
        coldkey = self._get_coldkey_for_uid(uid)
        if banned_coldkeys and coldkey and coldkey in banned_coldkeys:
            return None, f"coldkey {coldkey[:12]}... banned"
        return uid, None

    def _build_ladder(self, target: WeightTarget,
                      banned_coldkeys: Optional[Set[str]]) -> Tuple[List[int], List[float], str]:
        paid, skipped = [], []
        for i, (hotkey, share) in enumerate(target.places):
            uid, why = (None, "coldkey banned for its quest") if i in target.banned \
                else self._unpayable(hotkey, banned_coldkeys)
            if uid is None:
                skipped.append(f"{hotkey[:8]}... {why}")
            else:
                paid.append((uid, hotkey, share))
        note = f"; skipped: {', '.join(skipped)}" if skipped else ""
        if not paid:
            return [BURN_UID], [1.0], f"burn (no payable ladder place{note}; {target.reason})"
        miner_fraction = self.miner_emission_percentage / 100.0
        if miner_fraction <= 0.0:
            return [BURN_UID], [1.0], f"burn (miner emission percentage is 0; ladder {len(paid)} place(s))"
        total = sum(s for _, _, s in paid)                  # skipped places' share goes to the others
        merged: Dict[int, List] = {}                        # one entry per UID: a hotkey's places add up
        for uid, hotkey, share in paid:
            if uid in merged:
                merged[uid][1] += share
                merged[uid][2] += 1
            else:
                merged[uid] = [hotkey, share, 1]
        paid = [(uid, hk, s) for uid, (hk, s, _) in merged.items()]
        counts = {uid: n for uid, (_, _, n) in merged.items()}
        uids, weights = [], []
        if miner_fraction < 1.0:
            uids.append(BURN_UID)
            weights.append(round(1.0 - miner_fraction, 6))
        for uid, _, share in paid:
            uids.append(uid)
            weights.append(round(miner_fraction * share / total, 6))
        places = ", ".join(f"UID {uid} ({hk[:8]}...) {miner_fraction * s / total * 100:.2f}%"
                           + (f" ({counts[uid]} places)" if counts[uid] > 1 else "") for uid, hk, s in paid)
        burn = f", burn {100 - self.miner_emission_percentage:g}%" if miner_fraction < 1.0 else ""
        return uids, weights, f"ladder: {places}{burn}{note} ({target.reason})"

    def burn_uid(self, hotkey: Optional[str]) -> Tuple[Optional[int], Optional[str]]:
        """(uid, None) when `hotkey` can take part of the burn, else (None, why not). It must be a neuron of the
        subnet owner like the burn UID (same coldkey): the chain burns what such a neuron earns. Checked here
        so that nothing the server sends can turn the burned part into somebody's income."""
        if not hotkey:
            return None, "no burn hotkey"
        uid = self.get_hotkey_uid(hotkey)
        if uid is None:
            return None, f"burn hotkey {hotkey[:12]}... is not registered"
        if uid == BURN_UID:
            return None, "burn hotkey is the burn UID"
        owner, coldkey = self._get_coldkey_for_uid(BURN_UID), self._get_coldkey_for_uid(uid)
        if not owner or not coldkey or owner != coldkey:
            return None, f"burn hotkey UID {uid} is not the burn UID's coldkey"
        return uid, None

    def _build_plan(self, target: WeightTarget, banned_coldkeys: Optional[Set[str]],
                    ban_emissions: bool) -> Tuple[List[int], List[float], str]:
        """The server's plan for this tempo: every entry gets its share of the miners' emission, what is left
        is burned: to the plan's burn neurons their part of it, the rest to the burn UID. An entry that can't be paid here
        (unregistered, banned coldkey) is burned, not shared out: the other entries keep the planned weights."""
        miner_fraction = 0.0 if ban_emissions else self.miner_emission_percentage / 100.0
        merged: Dict[int, List] = {}
        skipped = []
        burn_uids: Dict[int, float] = {}                    # other burn neurons that may take the burn: uid -> share
        burn_refused = []
        for hotkey, share in target.burn_shares:
            uid, why = self.burn_uid(hotkey)
            if uid is None or uid in burn_uids:
                burn_refused.append(why or f"burn hotkey UID {uid} twice")
            else:
                burn_uids[uid] = share
        for hotkey, share in target.plan:
            uid, why = self._unpayable(hotkey, banned_coldkeys)
            if uid is not None and uid in burn_uids:        # never twice in one weight set: the chain refuses it
                uid, why = None, "is a burn neuron"
            if uid is None:
                skipped.append(f"{hotkey[:8]}... {why}")
                continue
            weight = miner_fraction * share
            if weight <= 0.0:
                continue
            if uid in merged:
                merged[uid][1] += weight
            else:
                merged[uid] = [hotkey, weight]
        paid = [(uid, hk, round(w, 6)) for uid, (hk, w) in merged.items() if round(w, 6) > 0]
        burned = max(0.0, round(1.0 - sum(w for _, _, w in paid), 6))
        left, burns = burned, []                            # (uid, weight) of the other burn neurons
        for uid, share in burn_uids.items():
            weight = min(round(burned * share, 6), left)
            if weight > 0:
                burns.append((uid, weight))
                left = round(left - weight, 6)
        uids, weights = [], []
        for uid, weight in [(BURN_UID, left)] + burns:
            if weight > 0:
                uids.append(uid)
                weights.append(weight)
        for uid, _, weight in paid:
            uids.append(uid)
            weights.append(weight)
        if not uids:                                        # nothing above the rounding: burn
            uids, weights = [BURN_UID], [1.0]
        places = ", ".join(f"UID {uid} ({hk[:8]}...) {w * 100:.2f}%" for uid, hk, w in paid) or "nobody paid"
        burn = ""
        if burned > 0:
            burn = f", burn {burned * 100:.2f}%"
            if burns:
                parts = ([f"UID {BURN_UID} {left * 100:.2f}%"] if left > 0 else []) + [f"UID {u} {w * 100:.2f}%" for u, w in burns]
                burn += f" ({' + '.join(parts)})"
            if burn_refused:
                burn += f" (to UID {BURN_UID} instead: {'; '.join(burn_refused)})"
        note = f"; burned instead: {', '.join(skipped)}" if skipped else ""
        banned = "; emissions banned by challenge server" if ban_emissions else ""
        return uids, weights, f"tempo {target.plan_epoch} plan: {places}{burn}{note}{banned} ({target.reason})"

    # ------------------------------------------------------------------
    # Chain
    # ------------------------------------------------------------------

    def _own_uid(self) -> Optional[int]:
        return self.get_hotkey_uid(self.wallet.hotkey.ss58_address)

    def _rate_limit_allows(self) -> bool:
        """True when the chain's weights rate limit allows a new set_weights call.
        If it can't be determined, allow the attempt (the chain enforces it anyway)."""
        try:
            own_uid = self._own_uid()
            if own_uid is None:
                return True
            since = self.subtensor.blocks_since_last_update(netuid=self.config.netuid, uid=own_uid)
            limit = self.subtensor.weights_rate_limit(netuid=self.config.netuid)
            if since is None or limit is None:
                return True
            # Two blocks of margin: on testnet (2026-10-15) every set_weights sent as soon as
            # since reached the limit was refused, and the retry 2-3 blocks later went through
            return int(since) >= int(limit) + 2
        except Exception as e:
            logger.debug(f"Could not read weights rate limit: {e}")
            return True

    def _submit(self, uids: List[int], weights: List[float]):
        return self.subtensor.set_weights(
            wallet=self.wallet,
            netuid=self.config.netuid,
            uids=uids,
            weights=weights,
            wait_for_inclusion=True,
            wait_for_finalization=False,
        )

    async def apply(self, target: WeightTarget, banned_coldkeys: Optional[Set[str]] = None,
                    ban_emissions: bool = False, force: bool = False) -> bool:
        """Submit the weights for `target` if they changed or a refresh is due.
        Returns True when the chain now has these weights (just set, or already set)."""
        uids, weights, description = self.build(target, banned_coldkeys, ban_emissions)
        description = f"{description} | weights {weights_vector(uids, weights)}"
        key = (tuple(uids), tuple(weights))
        changed = key != self._last_applied
        refresh_due = (time.monotonic() - self._last_applied_at) >= self.refresh_seconds

        if not (changed or refresh_due or force):
            return True

        if key == self._failed_key and time.monotonic() < self._retry_at:
            return False

        if not self._rate_limit_allows():
            if changed and self._pending_logged != key:
                logger.info(f"Weights pending (chain rate limit): {description}")
                self._pending_logged = key
            return False

        logger.info(f"Setting weights: {description}")
        try:
            response = await asyncio.to_thread(self._submit, uids, weights)
        except Exception as e:
            self._record_failure(key)
            logger.error(f"set_weights raised: {e} (retry in {self._retry_at - time.monotonic():.0f}s)")
            return False

        if response_succeeded(response):
            self._last_applied = key
            self._last_applied_at = time.monotonic()
            self._pending_logged = None
            self._failed_key, self._failures = None, 0
            self._last_description, self._last_applied_wall = description, time.time()
            logger.info(f"Weights set on chain: {description}")
            return True

        self._record_failure(key)
        message = getattr(response, "message", response)
        logger.error(f"Chain rejected set_weights ({description}): {message} "
                     f"(retry in {self._retry_at - time.monotonic():.0f}s)")
        return False

    def status_line(self, target: WeightTarget, banned_coldkeys: Optional[Set[str]] = None,
                    ban_emissions: bool = False) -> str:
        """One line on what is on chain and what is wanted, for the periodic status log."""
        uids, weights, wanted = self.build(target, banned_coldkeys, ban_emissions)
        if self._last_description is None:
            on_chain = "nothing set since start"
        else:
            ago = int((time.time() - (self._last_applied_wall or time.time())) / 60)
            on_chain = f"{self._last_description}, set {ago} min ago"
        line = f"Weights on chain: {on_chain}"
        if (tuple(uids), tuple(weights)) != self._last_applied:
            reason = "waiting for the chain's rate limit" if not self._rate_limit_allows() else "being submitted"
            line += f" | wanted: {wanted} ({reason})"
        return line

    def _record_failure(self, key: Tuple) -> None:
        self._failures = self._failures + 1 if key == self._failed_key else 1
        self._failed_key = key
        self._retry_at = time.monotonic() + min(600, 30 * 2 ** (self._failures - 1))
