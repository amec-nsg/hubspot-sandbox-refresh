from __future__ import annotations

import pytest

from hubspot_sandbox_refresh.config import ObjectConfig
from hubspot_sandbox_refresh.hubspot_client import HubSpotClient
from hubspot_sandbox_refresh.purge import (
    AccountInfo,
    assert_write_target_allowed,
    confirm_automation_disabled,
    confirm_purge,
    fetch_account_info,
    remind_automation_reenable,
    run_purge,
)

DEAL = ObjectConfig(
    logical_name="deal",
    file_name="deals.json",
    external_id_properties=("deal_ext_id",),
    kind="native",
    native_object_type="deals",
)
CHANGE_ORDER = ObjectConfig(
    logical_name="change_order",
    file_name="change_orders.json",
    external_id_properties=("request_id", "change_order_id"),
    kind="custom",
    custom_label_plural="Change Orders",
)
OBJECTS = {"deal": DEAL, "change_order": CHANGE_ORDER}

SCHEMAS_DOC = {
    "objects": {
        "deal": {"prod_internal_name": "deals", "sandbox_internal_name": "deals"},
        "change_order": {
            "prod_internal_name": "p1_change_orders",
            "sandbox_internal_name": "p2_change_orders",
        },
    }
}

SANDBOX_ACCOUNT = AccountInfo(portal_id="777", account_type="SANDBOX")


class _FakeSandbox:
    def __init__(self, ids_by_type: dict[str, list[str]] | None = None):
        self.ids_by_type = ids_by_type or {"deals": ["1", "2", "3"], "p2_change_orders": ["9"]}
        self.archive_calls: list[tuple[str, list[str]]] = []

    def list_object_ids(self, object_type: str) -> list[str]:
        return list(self.ids_by_type.get(object_type, []))

    def batch_archive(self, object_type: str, ids: list[str]) -> None:
        self.archive_calls.append((object_type, list(ids)))


# --- run_purge --------------------------------------------------------------------------------


def test_run_purge_archives_every_configured_object():
    sandbox = _FakeSandbox()

    summary = run_purge(sandbox, SCHEMAS_DOC, OBJECTS)

    assert sandbox.archive_calls == [("deals", ["1", "2", "3"]), ("p2_change_orders", ["9"])]
    assert summary["found"] == 4
    assert summary["archived"] == 4
    assert [row["object"] for row in summary["objects"]] == ["deal", "change_order"]


def test_run_purge_dry_run_lists_and_counts_but_archives_nothing():
    sandbox = _FakeSandbox()

    summary = run_purge(sandbox, SCHEMAS_DOC, OBJECTS, dry_run=True)

    assert sandbox.archive_calls == []
    assert summary["found"] == 4
    assert summary["archived"] == 0
    assert summary["dry_run"] is True
    assert all(row["archived"] == 0 for row in summary["objects"])


def test_run_purge_empty_object_type_issues_no_archive_call():
    sandbox = _FakeSandbox({"deals": [], "p2_change_orders": ["9"]})

    summary = run_purge(sandbox, SCHEMAS_DOC, OBJECTS)

    assert sandbox.archive_calls == [("p2_change_orders", ["9"])]
    deal_row = next(row for row in summary["objects"] if row["object"] == "deal")
    assert deal_row["found"] == 0
    assert deal_row["archived"] == 0


def test_run_purge_confirm_sees_counts_before_anything_is_archived():
    sandbox = _FakeSandbox()
    seen: list[dict[str, int]] = []

    def confirm(counts: dict[str, int]) -> None:
        seen.append(counts)
        assert sandbox.archive_calls == [], "confirmation must run before the first archive"

    run_purge(sandbox, SCHEMAS_DOC, OBJECTS, confirm=confirm)

    assert seen == [{"deal": 3, "change_order": 1}]


def test_run_purge_aborts_without_archiving_when_confirm_raises():
    sandbox = _FakeSandbox()

    def confirm(counts: dict[str, int]) -> None:
        raise RuntimeError("nope")

    with pytest.raises(RuntimeError, match="nope"):
        run_purge(sandbox, SCHEMAS_DOC, OBJECTS, confirm=confirm)

    assert sandbox.archive_calls == []


# --- batch_archive chunking -------------------------------------------------------------------


def test_batch_archive_chunks_at_100(monkeypatch):
    client = HubSpotClient(token="test", portal_label="test")
    try:
        calls = []

        def fake_request(method, path, **kwargs):
            calls.append((method, path, kwargs))
            return {}

        monkeypatch.setattr(client, "_request", fake_request)
        client.batch_archive("deals", [str(i) for i in range(250)])

        assert [len(c[2]["json"]["inputs"]) for c in calls] == [100, 100, 50]
        assert all(c[0] == "POST" for c in calls)
        assert all(c[1] == "/crm/v3/objects/deals/batch/archive" for c in calls)
        assert calls[0][2]["json"]["inputs"][0] == {"id": "0"}
    finally:
        client.close()


def test_batch_archive_no_ids_issues_no_request(monkeypatch):
    client = HubSpotClient(token="test", portal_label="test")
    try:
        calls = []
        monkeypatch.setattr(client, "_request", lambda *a, **k: calls.append(a) or {})
        client.batch_archive("deals", [])
        assert calls == []
    finally:
        client.close()


# --- list_object_ids paging -------------------------------------------------------------------


def test_list_object_ids_follows_paging(monkeypatch):
    client = HubSpotClient(token="test", portal_label="test")
    try:
        pages = [
            {"results": [{"id": "1"}, {"id": "2"}], "paging": {"next": {"after": "2"}}},
            {"results": [{"id": "3"}], "paging": {}},
        ]
        seen_params = []

        def fake_request(method, path, **kwargs):
            seen_params.append(kwargs["params"])
            return pages[len(seen_params) - 1]

        monkeypatch.setattr(client, "_request", fake_request)
        assert client.list_object_ids("deals") == ["1", "2", "3"]
        assert "after" not in seen_params[0]
        assert seen_params[1]["after"] == "2"
        assert all(params["archived"] == "false" for params in seen_params)
    finally:
        client.close()


# --- account-type guard -----------------------------------------------------------------------


class _FakeAccountClient:
    def __init__(self, payload: dict):
        self.payload = payload

    def get_account_info(self) -> dict:
        return self.payload


def test_guard_rejects_production_account():
    client = _FakeAccountClient({"portalId": 111, "accountType": "STANDARD"})

    with pytest.raises(RuntimeError, match="Refusing to write"):
        assert_write_target_allowed(client)


def test_guard_allows_sandbox_account():
    client = _FakeAccountClient({"portalId": 222, "accountType": "SANDBOX"})

    account = assert_write_target_allowed(client)

    assert account == AccountInfo(portal_id="222", account_type="SANDBOX")


def test_guard_allows_developer_test_account():
    client = _FakeAccountClient({"portalId": 333, "accountType": "DEVELOPER_TEST"})

    assert assert_write_target_allowed(client).account_type == "DEVELOPER_TEST"


def test_guard_override_flag_bypasses_production_check():
    client = _FakeAccountClient({"portalId": 111, "accountType": "STANDARD"})

    account = assert_write_target_allowed(client, allow_production_target=True)

    assert account.portal_id == "111"


def test_guard_dry_run_passes_production_account():
    client = _FakeAccountClient({"portalId": 111, "accountType": "STANDARD"})

    assert assert_write_target_allowed(client, dry_run=True).portal_id == "111"


def test_fetch_account_info_errors_on_unexpected_payload():
    client = _FakeAccountClient({"someOtherKey": 1})

    with pytest.raises(RuntimeError, match="portalId/accountType"):
        fetch_account_info(client)


# --- confirmation prompt ----------------------------------------------------------------------


def test_confirm_purge_accepts_exact_portal_id():
    confirm_purge(
        SANDBOX_ACCOUNT, {"deal": 3}, assume_yes=False, reader=lambda prompt: " 777 "
    )


def test_confirm_purge_rejects_wrong_portal_id():
    with pytest.raises(RuntimeError, match="Purge aborted"):
        confirm_purge(SANDBOX_ACCOUNT, {"deal": 3}, assume_yes=False, reader=lambda p: "778")


def test_confirm_purge_rejects_empty_answer():
    with pytest.raises(RuntimeError, match="Purge aborted"):
        confirm_purge(SANDBOX_ACCOUNT, {"deal": 3}, assume_yes=False, reader=lambda p: "")


def test_confirm_purge_yes_skips_the_prompt():
    def reader(prompt: str) -> str:
        raise AssertionError("--yes must not prompt")

    confirm_purge(SANDBOX_ACCOUNT, {"deal": 3}, assume_yes=True, reader=reader)


def test_confirm_purge_aborts_when_stdin_is_not_a_tty(monkeypatch):
    class _NoTTY:
        def isatty(self) -> bool:
            return False

    monkeypatch.setattr("sys.stdin", _NoTTY())

    with pytest.raises(RuntimeError, match="not a TTY"):
        confirm_purge(SANDBOX_ACCOUNT, {"deal": 3}, assume_yes=False)


# --- automation-workflow confirmation ---------------------------------------------------------


@pytest.mark.parametrize("answer", ["y", "Y", "yes", "YES", " yes "])
def test_confirm_automation_accepts_affirmative_answers(answer):
    confirm_automation_disabled(SANDBOX_ACCOUNT, assume_yes=False, reader=lambda p: answer)


@pytest.mark.parametrize("answer", ["", "n", "no", "not yet", "ye", "1"])
def test_confirm_automation_aborts_on_anything_else(answer):
    with pytest.raises(RuntimeError, match="turn off the sync automation workflows"):
        confirm_automation_disabled(SANDBOX_ACCOUNT, assume_yes=False, reader=lambda p: answer)


def test_confirm_automation_yes_skips_the_prompt():
    def reader(prompt: str) -> str:
        raise AssertionError("--yes must not prompt")

    confirm_automation_disabled(SANDBOX_ACCOUNT, assume_yes=True, reader=reader)


def test_confirm_automation_aborts_when_stdin_is_not_a_tty(monkeypatch):
    class _NoTTY:
        def isatty(self) -> bool:
            return False

    monkeypatch.setattr("sys.stdin", _NoTTY())

    with pytest.raises(RuntimeError, match="not a TTY"):
        confirm_automation_disabled(SANDBOX_ACCOUNT, assume_yes=False)


def test_reminder_names_the_target_portal(capsys):
    remind_automation_reenable(SANDBOX_ACCOUNT)

    out = capsys.readouterr().out
    assert "back on" in out
    assert "777" in out


def test_wrong_portal_id_aborts_a_real_purge_run():
    sandbox = _FakeSandbox()

    with pytest.raises(RuntimeError, match="Purge aborted"):
        run_purge(
            sandbox,
            SCHEMAS_DOC,
            OBJECTS,
            confirm=lambda counts: confirm_purge(
                SANDBOX_ACCOUNT, counts, assume_yes=False, reader=lambda p: "wrong"
            ),
        )

    assert sandbox.archive_calls == []
