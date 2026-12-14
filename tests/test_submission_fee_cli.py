"""The miner CLI and the submission fee: what pays for a submission (--payment, a credit, a payment saved from an
upload that failed, a new transfer), that nothing is paid twice or without asking, and that the upload waits for
finality. No chain and no server: bt.Subtensor and SolutionSubmitter.submit_solution are replaced."""
from types import SimpleNamespace

import pytest

FEE_WALLET = "5EYCAe5jLQhn6ofDSvvwjqqAMLq8ziEANmj8GPVNwof84VTF"


def fee(**kw):
    return {"enabled": True, "amount_tao": "0.05", "amount_rao": 50_000_000, "address": FEE_WALLET, "network": "test",
            "max_age_hours": 72, "credits_available": 0, **kw}


@pytest.fixture
def cli(temp_wallet, monkeypatch, tmp_path):
    import bittensor as bt
    from python_scripts import miner_cli

    monkeypatch.setattr(bt, "Wallet", lambda config=None, **kw: temp_wallet)
    monkeypatch.setattr(miner_cli, "FEE_STORE", tmp_path / "home" / "fee_payments.json")
    monkeypatch.setattr(miner_cli.time, "sleep", lambda s: None)
    c = miner_cli.MinerCLI(SimpleNamespace(api_url="http://localhost:1", chain_endpoint=None))
    c.paid = []

    def pay(wallet, fee, chain_endpoint=None):
        c.paid.append(fee["amount_tao"])
        return f"90000{len(c.paid)}-4"

    monkeypatch.setattr(miner_cli, "pay_submission_fee", pay)
    return c


def store():
    from python_scripts import miner_cli
    return miner_cli.FeePayments()


def test_a_payment_given_by_hand_is_used_as_is(cli):
    assert cli.settle_fee(fee(credits_available=2), "8657950-6", yes=False) == "8657950-6"
    assert cli.paid == []


def test_a_credit_comes_before_paying(cli):
    assert cli.settle_fee(fee(credits_available=1), None, yes=True) is None
    assert cli.paid == []


def test_pays_once_and_remembers_the_payment(cli):
    ref = cli.settle_fee(fee(), None, yes=True)
    assert ref == "900001-4" and cli.paid == ["0.05"]
    row, = store().all()
    assert row["status"] == "unused" and row["network"] == "test" and row["address"] == FEE_WALLET
    assert (store().path.stat().st_mode & 0o777) == 0o600
    # the upload failed for another reason: the next submit uses the same payment, nothing new is paid
    assert cli.settle_fee(fee(), None, yes=True) == "900001-4" and cli.paid == ["0.05"]


def test_a_saved_payment_is_not_offered_where_the_server_would_refuse_it(cli):
    cli.settle_fee(fee(), None, yes=True)
    hk = cli.submitter.miner_hotkey
    s = store()
    assert s.unused("test", hk, FEE_WALLET, 50_000_000, 72)
    assert s.unused("finney", hk, FEE_WALLET, 50_000_000, 72) == []          # another network
    assert s.unused("test", hk, "5Other", 50_000_000, 72) == []              # the fee wallet changed
    assert s.unused("test", hk, FEE_WALLET, 60_000_000, 72) == []            # the fee went up
    assert s.unused("test", "5OtherHotkey", FEE_WALLET, 50_000_000, 72) == []
    assert s.unused("test", hk, FEE_WALLET, 50_000_000, 0) == []             # too old


def test_never_pays_without_asking(cli, monkeypatch):
    import sys
    monkeypatch.setattr(sys.stdin, "isatty", lambda: False, raising=False)
    with pytest.raises(SystemExit):
        cli.settle_fee(fee(), None, yes=False)                               # no terminal, no --yes
    monkeypatch.setattr(sys.stdin, "isatty", lambda: True, raising=False)
    monkeypatch.setattr("builtins.input", lambda prompt: "n")
    with pytest.raises(SystemExit):
        cli.settle_fee(fee(), None, yes=False)
    assert cli.paid == [] and store().all() == []
    monkeypatch.setattr("builtins.input", lambda prompt: "y")
    assert cli.settle_fee(fee(), None, yes=False) == "900001-4"


def test_never_pays_more_than_the_cap_whatever_the_server_asks(cli):
    with pytest.raises(SystemExit):
        cli.settle_fee(fee(amount_tao="5", amount_rao=5_000_000_000), None, yes=True)
    assert cli.paid == []


def answers(cli, monkeypatch, *replies):
    """submit_solution answers these in turn: True, or an error code."""
    calls = []

    def fake(challenge_id, submission_data, path, replaces=None, payment=None):
        reply = replies[len(calls)]
        calls.append(payment)
        cli.submitter.last_error = {} if reply is True else {"code": reply, "retry_after": 15, "message": reply}
        cli.submitter.last_result = {"submission_id": "s" * 32} if reply is True else {}
        return reply is True

    monkeypatch.setattr(cli.submitter, "submit_solution", fake)
    return calls


def test_the_upload_waits_until_the_server_sees_the_block_finalized(cli, monkeypatch):
    ref = cli.settle_fee(fee(), None, yes=True)
    calls = answers(cli, monkeypatch, "not_finalized", "chain_unavailable", True)
    assert cli.submit_with_fee("c", {}, None, None, ref, "test") is True
    assert calls == [ref, ref, ref]
    row, = store().all()
    assert row["status"] == "used" and row["note"] == "s" * 32


@pytest.mark.parametrize("code, status", [("already_used", "used"), ("wrong_sender", "refused"),
                                          ("underpaid", "refused"), ("too_old", "refused"), ("no_transfer", "refused")])
def test_a_payment_the_server_will_never_take_is_not_offered_again(cli, monkeypatch, code, status):
    ref = cli.settle_fee(fee(), None, yes=True)
    answers(cli, monkeypatch, code)
    assert cli.submit_with_fee("c", {}, None, None, ref, "test") is False
    assert store().all()[0]["status"] == status
    assert store().unused("test", cli.submitter.miner_hotkey, FEE_WALLET, 50_000_000, 72) == []


@pytest.mark.parametrize("code", [None, "one_at_a_time", "no_answer"])
def test_a_payment_stays_good_when_the_upload_fails_for_another_reason(cli, monkeypatch, code):
    ref = cli.settle_fee(fee(), None, yes=True)
    calls = answers(cli, monkeypatch, code)
    assert cli.submit_with_fee("c", {}, None, None, ref, "test") is False and len(calls) == 1
    assert store().all()[0]["status"] == "unused"
    assert cli.settle_fee(fee(), None, yes=True) == ref and cli.paid == ["0.05"]


def test_no_fee_means_the_old_flow(cli, monkeypatch):
    calls = answers(cli, monkeypatch, True)
    assert cli.submit_with_fee("c", {}, None, None, None, "finney") is True
    assert calls == [None] and store().all() == []


def test_the_transfer_goes_to_the_fee_wallet_and_is_awaited_to_finality(temp_wallet, monkeypatch):
    import bittensor as bt
    from python_scripts import miner_cli
    seen = {}

    class Receipt:
        block_hash, extrinsic_hash = "0xabc", "0xdef"

        def get_extrinsic_identifier(self):
            return "8657950-6"

    class FakeSubtensor:
        def __init__(self, network=None):
            seen["network"] = network

        def transfer(self, **kw):
            seen.update(kw)
            return SimpleNamespace(success=seen.get("ok", True), message="Not enough balance", extrinsic_receipt=Receipt())

        def close(self):
            seen["closed"] = True

    monkeypatch.setattr(bt, "Subtensor", FakeSubtensor)
    assert miner_cli.pay_submission_fee(temp_wallet, fee()) == "8657950-6"
    assert seen["network"] == "test" and seen["destination_ss58"] == FEE_WALLET and seen["closed"]
    assert seen["amount"].rao == 50_000_000 and seen["wait_for_finalization"] is True and seen["wallet"] is temp_wallet
    assert miner_cli.pay_submission_fee(temp_wallet, fee(), chain_endpoint="ws://node:9944") and seen["network"] == "ws://node:9944"
    seen["ok"] = False
    with pytest.raises(miner_cli.FeePaymentError, match="Not enough balance"):
        miner_cli.pay_submission_fee(temp_wallet, fee())


def test_parser_takes_payment_and_yes(monkeypatch):
    import sys
    from python_scripts import miner_cli
    captured = {}

    class FakeCLI:
        def __init__(self, config):
            captured["config"] = config

        def submit_solution(self, **kw):
            captured["submit"] = kw

        def show_fee(self, **kw):
            captured["fee"] = kw

    monkeypatch.setattr(miner_cli, "MinerCLI", FakeCLI)
    monkeypatch.setattr(sys, "argv", ["miner_cli.py", "submit", "sol.zip", "--payment", "8657950-6", "--yes"])
    miner_cli.main()
    assert captured["submit"]["payment"] == "8657950-6" and captured["submit"]["yes"] is True
    monkeypatch.setattr(sys, "argv", ["miner_cli.py", "--chain_endpoint", "ws://n:9944", "fee"])
    miner_cli.main()
    assert captured["fee"] == {"challenge_id": None} and captured["config"].chain_endpoint == "ws://n:9944"
