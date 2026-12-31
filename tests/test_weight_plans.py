"""Varying weights on the validator: the server's plan per tempo (weight_plans.py), applied only for the
tempo number the chain reports; the burn only to the burn UID or a neuron of its coldkey; no plan = the
plain record ladder, exactly as before."""
import asyncio
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest
from bittensor.core.types import ExtrinsicResponse

from validator_utils import weight_plans as wp
from validator_utils.weight_manager import WeightManager, WeightTarget

#            0: burn     1: validator   2: miner A  3: miner B  4: owner's 2nd  5: banned     6: somebody  7, 8: owner's
HOTKEYS = ["hk_owner", "hk_validator", "hk_a", "hk_b", "hk_owner_2", "hk_banned", "hk_other", "hk_owner_3", "hk_owner_4"]
COLDKEYS = ["ck_owner", "ck_val", "ck_a", "ck_b", "ck_owner", "ck_bad", "ck_other", "ck_owner", "ck_owner"]


def manager(percentage=100.0):
    subtensor = MagicMock()
    subtensor.set_weights.return_value = ExtrinsicResponse(True, "ok")
    subtensor.blocks_since_last_update.return_value = 500
    subtensor.weights_rate_limit.return_value = 100
    wallet = MagicMock()
    wallet.hotkey.ss58_address = "hk_validator"
    metagraph = SimpleNamespace(hotkeys=list(HOTKEYS), coldkeys=list(COLDKEYS))
    return WeightManager(wallet, subtensor, metagraph, SimpleNamespace(netuid=108),
                         miner_emission_percentage=percentage), subtensor


def plan(epoch, entries, split=0.0, burn_2="hk_owner_2", burn=None):
    """`split` of the burned part to `burn_2`, or `burn` = [(hotkey, share), ...]; the rest to the burn UID."""
    if burn is None:
        burn = [(burn_2, split)] if burn_2 else []
    return {"epoch": epoch, "burn_shares": [{"hotkey": hk, "share": s} for hk, s in burn],
            "entries": [{"hotkey": hk, "share": s, "submission_id": hk, "kind": "place"} for hk, s in entries]}


def target(entries, split=0.0, burn_2="hk_owner_2", epoch=7, burn=None):
    return WeightTarget.planned(wp._valid_plan(plan(epoch, entries, split, burn_2, burn)), "t")


def built(wm, *args, **kwargs):
    uids, weights, description = wm.build(*args, **kwargs)
    assert sum(weights) == pytest.approx(1.0, abs=2e-6) and all(w > 0 for w in weights)
    return dict(zip(uids, weights)), description


# --- building the weights of a plan ------------------------------------------------------------------------

def test_two_records_get_exactly_the_planned_shares():
    wm, _ = manager()
    got, description = built(wm, target([("hk_a", 0.553), ("hk_b", 0.447)]))
    assert got == {2: 0.553, 3: 0.447}
    assert "tempo 7 plan" in description and "UID 2" in description and "burn" not in description


def test_what_a_single_record_does_not_get_is_burned_and_split_between_the_two_burn_uids():
    wm, _ = manager()
    got, description = built(wm, target([("hk_a", 0.9)], split=0.3))
    assert got == {0: pytest.approx(0.07), 4: pytest.approx(0.03), 2: 0.9}
    assert "burn 10.00%" in description and "UID 4 3.00%" in description


def test_nobody_paid_the_whole_burn_is_split():
    wm, _ = manager()
    assert built(wm, target([], split=0.8))[0] == {0: pytest.approx(0.2), 4: pytest.approx(0.8)}
    assert built(wm, target([], split=0.0))[0] == {0: 1.0}
    assert built(wm, target([], split=1.0))[0] == {4: 1.0}


@pytest.mark.parametrize("burn_2, why", [
    ("hk_other", "not the burn UID's coldkey"),       # the server may never turn the burn into income
    ("hk_nobody", "not registered"),
    ("hk_owner", "is the burn UID"),
    (None, None),
])
def test_the_burn_only_goes_to_a_neuron_of_the_burn_uids_coldkey(burn_2, why):
    wm, _ = manager()
    got, description = built(wm, target([("hk_a", 0.6)], split=0.5, burn_2=burn_2))
    assert got == {0: 0.4, 2: 0.6}
    if why:
        assert why in description


def test_the_whole_burn_goes_to_the_one_burn_neuron_the_plan_names():
    wm, _ = manager(percentage=40.0)
    entries = [("hk_a", 0.5), ("hk_b", 0.5)]
    for hotkey, uid in (("hk_owner_2", 4), ("hk_owner_3", 7), ("hk_owner_4", 8)):
        got, description = built(wm, target(entries, burn=[(hotkey, 1.0)]))
        assert got == {uid: pytest.approx(0.6), 2: 0.2, 3: 0.2}                # nothing on the burn UID
        assert f"burn 60.00% (UID {uid} 60.00%)" in description
    assert built(wm, target(entries, burn=[]))[0] == {0: pytest.approx(0.6), 2: 0.2, 3: 0.2}   # the burn UID's turn
    # a plan may also split it; what the shares leave goes to the burn UID
    got, _ = built(wm, target([], burn=[("hk_owner_2", 0.5), ("hk_owner_3", 0.25), ("hk_owner_4", 0.125)]))
    assert got == {0: pytest.approx(0.125), 4: 0.5, 7: 0.25, 8: 0.125}


def test_a_plan_that_names_somebody_else_for_the_burn_burns_that_part_on_the_burn_uid():
    wm, _ = manager()
    got, description = built(wm, target([("hk_a", 0.6)], burn=[("hk_other", 0.5), ("hk_owner_3", 0.5)]))
    assert got == {0: pytest.approx(0.2), 7: pytest.approx(0.2), 2: 0.6}
    assert "not the burn UID's coldkey" in description
    assert built(wm, target([], burn=[("hk_a", 1.0)]))[0] == {0: 1.0}          # a miner never gets the burn


def test_the_miners_percentage_scales_a_plan_and_the_rest_is_burned_too():
    wm, _ = manager(percentage=40.0)
    got, _ = built(wm, target([("hk_a", 0.5), ("hk_b", 0.5)], split=0.25))
    assert got == {0: pytest.approx(0.45), 4: pytest.approx(0.15), 2: 0.2, 3: 0.2}


def test_an_entry_that_cannot_be_paid_is_burned_and_the_others_keep_their_weights():
    wm, _ = manager()
    got, description = built(wm, target([("hk_a", 0.5), ("hk_banned", 0.3), ("hk_gone", 0.2)], split=0.5),
                             banned_coldkeys={"ck_bad"})
    assert got == {0: 0.25, 4: 0.25, 2: 0.5}
    assert "burned instead" in description and "not registered" in description and "banned" in description


def test_emissions_banned_burns_everything_and_still_splits_it():
    wm, _ = manager()
    got, description = built(wm, target([("hk_a", 0.6), ("hk_b", 0.4)], split=0.4), ban_emissions=True)
    assert got == {0: pytest.approx(0.6), 4: pytest.approx(0.4)} and "emissions banned" in description


def test_a_hotkey_with_two_entries_gets_their_sum():
    wm, _ = manager()
    assert built(wm, target([("hk_a", 0.5), ("hk_a", 0.2), ("hk_b", 0.3)]))[0] == {2: 0.7, 3: 0.3}


def test_a_new_tempo_with_other_weights_is_set_on_chain():
    wm, subtensor = manager()
    assert asyncio.run(wm.apply(target([("hk_a", 0.55), ("hk_b", 0.45)], epoch=7)))
    assert asyncio.run(wm.apply(target([("hk_a", 0.55), ("hk_b", 0.45)], epoch=7)))      # unchanged: no new call
    assert subtensor.set_weights.call_count == 1
    assert asyncio.run(wm.apply(target([("hk_a", 0.61), ("hk_b", 0.39)], epoch=8)))
    assert subtensor.set_weights.call_count == 2
    assert subtensor.set_weights.call_args.kwargs["weights"] == [0.61, 0.39]


# --- the plans a validator holds ---------------------------------------------------------------------------

def payload(first=10, count=4, burn_2="hk_owner_2"):
    return {"epoch": first, "tempo": 360, "burn_hotkeys": [burn_2],
            "plans": [plan(first + k, [("hk_a", 0.5 + k / 100), ("hk_b", 0.5 - k / 100)], 0.3) for k in range(count)]}


@pytest.fixture()
def store(tmp_path, monkeypatch):
    monkeypatch.setenv("CHIPFORGE_DATA_DIR", str(tmp_path))
    return wp.WeightPlans()


def test_only_the_plan_of_the_chains_tempo_is_used(store):
    assert not store.active and store.current(10) is None
    assert store.update(payload()) and store.active
    assert store.current(11)["burn_shares"] == [{"hotkey": "hk_owner_2", "share": 0.3}]
    assert store.current(11)["entries"][0]["share"] == 0.51
    assert store.current(14) is None and store.current(9) is None and store.current(None) is None
    assert not store.update(payload())                               # the same again: nothing changed


def test_plans_survive_a_restart_and_a_redrawn_plan_replaces_the_old_one(store):
    store.update(payload())
    again = wp.WeightPlans()
    assert again.current(12) == store.current(12) and again.current(12)["burn_shares"][0]["hotkey"] == "hk_owner_2"
    redrawn = payload(first=11, count=4)
    redrawn["plans"][0]["entries"] = [{"hotkey": "hk_a", "share": 0.9}]          # hk_b's record was voided
    assert again.update(redrawn)
    assert [e["hotkey"] for e in again.current(11)["entries"]] == ["hk_a"]
    assert again.current(10) is not None and again.current(14) is not None        # the last tempo is kept
    again.update(payload(first=20))
    assert again.current(11) is None and sorted(again.plans) == [20, 21, 22, 23]  # old tempos are dropped


@pytest.mark.parametrize("bad", [
    {"plans": [{"epoch": 1, "entries": [{"hotkey": "a", "share": 0.7}, {"hotkey": "b", "share": 0.7}]}]},
    {"plans": [{"epoch": 1, "entries": [{"hotkey": "a", "share": -0.1}]}]},
    {"plans": [{"epoch": 1, "entries": [{"hotkey": "", "share": 0.1}]}]},
    {"plans": [{"epoch": 1, "entries": [{"hotkey": "a", "share": float("nan")}]}]},
    {"plans": [{"epoch": 1, "burn_shares": [{"hotkey": "a", "share": 1.5}], "entries": []}]},
    {"plans": [{"epoch": 1, "burn_shares": [{"hotkey": "a", "share": 0.6}, {"hotkey": "b", "share": 0.6}], "entries": []}]},
    {"plans": [{"epoch": 1, "burn_shares": [{"hotkey": "a", "share": 0.5}, {"hotkey": "a", "share": 0.5}], "entries": []}]},
    {"plans": [{"epoch": 1, "burn_shares": [{"hotkey": 5, "share": 0.5}], "entries": []}]},
    {"plans": [{"epoch": 1, "burn_shares": [{"share": 0.5}], "entries": []}]},
    {"plans": [{"epoch": 1, "burn_shares": [{"hotkey": f"h{i}", "share": 0.1} for i in range(9)], "entries": []}]},
    {"plans": [{"entries": []}]},
    {"plans": "x"}, None,
])
def test_a_malformed_payload_is_ignored_and_the_previous_plans_stay(store, bad):
    store.update(payload())
    assert not store.update(bad)
    assert sorted(store.plans) == [10, 11, 12, 13]


def test_clear_goes_back_to_no_plans(store):
    store.update(payload())
    assert store.clear() and not store.active and not wp.WeightPlans().active and not store.clear()


def test_the_tempo_number_is_read_from_the_chain():
    subtensor = MagicMock()
    subtensor.query_subtensor.return_value = SimpleNamespace(value=1730)
    assert wp.read_epoch(subtensor, 108) == 1730
    subtensor.query_subtensor.assert_called_with("SubnetEpochIndex", params=[108])
    subtensor.query_subtensor.return_value = 1731
    assert wp.read_epoch(subtensor, 108) == 1731
    subtensor.query_subtensor.side_effect = RuntimeError("node down")
    assert wp.read_epoch(subtensor, 108) is None


# --- the validator -----------------------------------------------------------------------------------------

def validator(tmp_path, monkeypatch, sync_state, epoch=10):
    monkeypatch.setenv("CHIPFORGE_DATA_DIR", str(tmp_path))
    from validator import ChipForgeValidator
    from validator_utils import reward_ladder as rl
    v = ChipForgeValidator.__new__(ChipForgeValidator)
    v.reward_ladder = rl.RewardLadder()
    v.weight_plans = wp.WeightPlans()
    v._epoch, v._epoch_read_at, v._no_plan_logged, v._plans_paused = None, 0.0, None, False
    v._last_ladder_target = v._ladder_withheld = v._last_ladder_report = None
    v.weight_manager, _ = manager()
    v.banned_coldkeys = SimpleNamespace(get_active_ban_set=lambda challenge_id: set())
    v.state = SimpleNamespace(last_challenge_id="c", ban_emissions=False)
    v.api_client = SimpleNamespace(_sync_state=sync_state)
    v.config = SimpleNamespace(netuid=108)
    v.subtensor = MagicMock()
    v.subtensor.query_subtensor.return_value = SimpleNamespace(value=epoch)
    return v


def ladder(*hotkeys):
    now = datetime.now(timezone.utc)
    return {"size": 3, "decay_ratio": 0.6, "records": [
        {"submission_id": hk, "hotkey": hk, "score": 1 + i,
         "qualified_at": (now - timedelta(hours=30 - i)).isoformat(),
         "pays_from": (now - timedelta(hours=6)).isoformat(), "pays_until": (now + timedelta(hours=18)).isoformat()}
        for i, hk in enumerate(hotkeys)]}


def weights(v):
    v.refresh_reward_ladder()
    epoch = asyncio.run(v.chain_epoch())
    return built(v.weight_manager, v.effective_target(epoch))[0]


def test_validator_pays_the_plan_of_the_current_tempo(tmp_path, monkeypatch):
    v = validator(tmp_path, monkeypatch, {"reward_ladder": ladder("hk_a", "hk_b"), "weight_plans": payload()}, epoch=11)
    assert weights(v) == {2: 0.51, 3: 0.49}
    v._epoch_read_at = 0.0
    v.subtensor.query_subtensor.return_value = SimpleNamespace(value=12)
    assert weights(v) == {2: 0.52, 3: 0.48}


def test_validator_without_plans_pays_the_plain_ladder_and_never_reads_the_tempo(tmp_path, monkeypatch):
    v = validator(tmp_path, monkeypatch, {"reward_ladder": ladder("hk_a", "hk_b")})
    assert weights(v) == {3: 0.625, 2: 0.375}                 # hk_b is the newer record: place 1
    v.subtensor.query_subtensor.assert_not_called()


def test_no_plan_for_the_chains_tempo_or_an_unreadable_tempo_falls_back_to_the_ladder(tmp_path, monkeypatch, caplog):
    v = validator(tmp_path, monkeypatch, {"reward_ladder": ladder("hk_a", "hk_b"), "weight_plans": payload()}, epoch=99)
    with caplog.at_level("WARNING"):
        assert weights(v) == {3: 0.625, 2: 0.375}
    assert "No weight plan for tempo 99" in caplog.text
    v._epoch_read_at = 0.0
    v.subtensor.query_subtensor.side_effect = RuntimeError("node down")
    assert weights(v) == {3: 0.625, 2: 0.375}


def test_the_server_stops_sending_plans_or_withholds_the_ladder(tmp_path, monkeypatch):
    v = validator(tmp_path, monkeypatch, {"reward_ladder": ladder("hk_a", "hk_b"), "weight_plans": payload()})
    assert weights(v) == {2: 0.5, 3: 0.5}
    v.api_client._sync_state = {"reward_ladder": ladder("hk_a", "hk_b")}           # switched off on the server
    assert weights(v) == {3: 0.625, 2: 0.375} and not v.weight_plans.active
    v.api_client._sync_state = {"reward_ladder": ladder("hk_a", "hk_b"), "weight_plans": payload()}
    assert weights(v) == {2: 0.5, 3: 0.5}
    v.api_client._sync_state = {"reward_ladder_withheld": "not evaluating", "weight_plans": payload()}
    assert weights(v) == {0: 1.0} and not v.weight_plans.active                    # no ladder: burn, plans dropped


def test_plans_are_followed_while_the_server_is_unreachable(tmp_path, monkeypatch):
    v = validator(tmp_path, monkeypatch, {"reward_ladder": ladder("hk_a", "hk_b"), "weight_plans": payload()})
    weights(v)
    restarted = validator(tmp_path, monkeypatch, None, epoch=13)                    # server not reached yet
    assert weights(restarted) == {2: 0.53, 3: 0.47}


# --- pen test, December 2026 -------------------------------------------------------------------------------

def test_a_burn_uid_named_as_a_paid_entry_is_burned_and_never_twice_in_the_weights():
    wm, _ = manager()
    uids, weights_, description = wm.build(target([("hk_owner_2", 0.3), ("hk_a", 0.5)], split=0.5))
    assert len(uids) == len(set(uids)) and sum(weights_) == pytest.approx(1.0)
    assert dict(zip(uids, weights_)) == {0: 0.25, 4: 0.25, 2: 0.5} and "is a burn neuron" in description
    uids, weights_, _ = wm.build(target([("hk_owner", 0.4), ("hk_owner_2", 0.6)], split=1.0))
    assert dict(zip(uids, weights_)) == {4: 1.0}
    # in a plan that names no other burn neuron the owner's other neuron is a neuron like any other
    assert built(wm, target([("hk_owner_2", 0.3), ("hk_a", 0.7)], burn_2=None))[0] == {4: 0.3, 2: 0.7}


def test_the_plans_stay_while_the_server_cannot_make_new_ones(tmp_path, monkeypatch, caplog):
    state = {"reward_ladder": ladder("hk_a", "hk_b"), "weight_plans": payload()}
    v = validator(tmp_path, monkeypatch, state, epoch=11)
    assert weights(v) == {2: 0.51, 3: 0.49}
    state["weight_plans"] = None                              # on, but the server can't read the chain
    with caplog.at_level("WARNING"):
        for _ in range(3):
            assert weights(v) == {2: 0.51, 3: 0.49}
    assert caplog.text.count("keeping the ones it sent") == 1         # logged on change only
    v._epoch_read_at = 0.0
    v.subtensor.query_subtensor.return_value = SimpleNamespace(value=13)
    assert weights(v) == {2: 0.53, 3: 0.47}                   # the next tempos are covered
    v._epoch_read_at = 0.0
    v.subtensor.query_subtensor.return_value = SimpleNamespace(value=14)
    assert weights(v) == {3: 0.625, 2: 0.375}                 # past the last plan: the plain ladder
    del state["weight_plans"]                                 # switched off: the plans go
    v._epoch_read_at = 0.0
    v.subtensor.query_subtensor.return_value = SimpleNamespace(value=12)
    assert weights(v) == {3: 0.625, 2: 0.375} and not v.weight_plans.active


def test_a_plan_of_a_server_without_burn_shares_burns_on_the_burn_uid(store):
    """The server of before neuron 1.0.14 sent burn_split and burn_hotkey_2: both are ignored."""
    old = {"epoch": 10, "tempo": 360, "burn_hotkey_2": "hk_owner_2",
           "plans": [{"epoch": 10, "burn_split": 0.4, "entries": [{"hotkey": "hk_a", "share": 0.5}]}]}
    assert store.update(old) and store.current(10)["burn_shares"] == []
    wm, _ = manager()
    assert built(wm, WeightTarget.planned(store.current(10), "t"))[0] == {0: 0.5, 2: 0.5}
