from __future__ import annotations

from hubspot_sandbox_refresh.hubspot_client import HubSpotClient, _parse_retry_after


def test_chunked_splits_into_even_groups():
    chunks = list(HubSpotClient._chunked([1, 2, 3, 4], size=2))
    assert chunks == [[1, 2], [3, 4]]


def test_chunked_handles_remainder():
    chunks = list(HubSpotClient._chunked([1, 2, 3, 4, 5], size=2))
    assert chunks == [[1, 2], [3, 4], [5]]


def test_chunked_empty_list():
    assert list(HubSpotClient._chunked([], size=2)) == []


def test_chunked_default_size():
    items = list(range(150))
    chunks = list(HubSpotClient._chunked(items))
    assert len(chunks) == 2
    assert len(chunks[0]) == 100
    assert len(chunks[1]) == 50


# --- _parse_retry_after -----------------------------------------------------------------------


def test_parse_retry_after_integer_seconds():
    assert _parse_retry_after("5", attempt=0) == 5.0


def test_parse_retry_after_fractional_seconds():
    assert _parse_retry_after("1.5", attempt=0) == 1.5


def test_parse_retry_after_caps_at_30_seconds():
    assert _parse_retry_after("100", attempt=0) == 30.0


def test_parse_retry_after_invalid_value_falls_back_to_exponential():
    assert _parse_retry_after("not-a-number", attempt=3) == min(2**3, 30)


def test_parse_retry_after_none_falls_back_to_exponential():
    assert _parse_retry_after(None, attempt=2) == min(2**2, 30)


# --- batch error surfacing (207 multi-status) ------------------------------------------------


def test_batch_upsert_returns_results_and_errors(monkeypatch):
    client = HubSpotClient(token="test", portal_label="test")
    try:
        monkeypatch.setattr(
            client,
            "_request",
            lambda method, path, **kwargs: {
                "results": [{"id": "1"}],
                "errors": [{"message": "boom"}],
            },
        )
        results, errors = client.batch_upsert(
            "deals", [{"external_id": "e1", "properties": {}}], "ext_id"
        )
        assert results == [{"id": "1"}]
        assert errors == [{"message": "boom"}]
    finally:
        client.close()


def test_batch_upsert_no_errors_key_returns_empty_list(monkeypatch):
    client = HubSpotClient(token="test", portal_label="test")
    try:
        monkeypatch.setattr(
            client, "_request", lambda method, path, **kwargs: {"results": [{"id": "1"}]}
        )
        results, errors = client.batch_upsert(
            "deals", [{"external_id": "e1", "properties": {}}], "ext_id"
        )
        assert results == [{"id": "1"}]
        assert errors == []
    finally:
        client.close()


def test_repr_does_not_leak_token():
    client = HubSpotClient(token="super-secret", portal_label="prod")
    try:
        assert "super-secret" not in repr(client)
    finally:
        client.close()


# --- list_objects strategy selection ---------------------------------------------------------


def test_list_objects_short_properties_uses_get_path(monkeypatch):
    client = HubSpotClient(token="test", portal_label="test")
    try:
        calls = []

        def fake_request(method, path, **kwargs):
            calls.append((method, path, kwargs))
            return {"results": [{"id": "1", "properties": {"name": "Acme"}}], "paging": {}}

        monkeypatch.setattr(client, "_request", fake_request)
        results = client.list_objects("companies", ["name"])

        assert results == [{"id": "1", "properties": {"name": "Acme"}}]
        assert len(calls) == 1
        method, path, kwargs = calls[0]
        assert method == "GET"
        assert path == "/crm/v3/objects/companies"
        assert kwargs["params"]["properties"] == "name"
    finally:
        client.close()


def test_list_objects_long_properties_uses_id_scan_and_batch_read(monkeypatch):
    properties = [f"custom_property_number_{i}" for i in range(500)]
    client = HubSpotClient(token="test", portal_label="test")
    try:
        calls = []

        def fake_request(method, path, **kwargs):
            calls.append((method, path, kwargs))
            if method == "GET":
                return {"results": [{"id": "1"}, {"id": "2"}], "paging": {}}
            assert method == "POST"
            assert path == "/crm/v3/objects/companies/batch/read"
            ids = [item["id"] for item in kwargs["json"]["inputs"]]
            return {
                "results": [
                    {"id": value, "properties": {"name": f"Company {value}"}} for value in ids
                ]
            }

        monkeypatch.setattr(client, "_request", fake_request)
        results = client.list_objects("companies", properties)

        assert {r["id"] for r in results} == {"1", "2"}
        assert all("properties" in r for r in results)

        get_calls = [c for c in calls if c[0] == "GET"]
        post_calls = [c for c in calls if c[0] == "POST"]
        assert get_calls, "expected an id-scan GET call"
        assert post_calls, "expected a batch/read POST call"
        assert all("properties" not in c[2]["params"] for c in get_calls)
    finally:
        client.close()


def test_batch_create_associations_returns_errors(monkeypatch):
    client = HubSpotClient(token="test", portal_label="test")
    try:
        monkeypatch.setattr(
            client, "_request", lambda method, path, **kwargs: {"errors": [{"message": "conflict"}]}
        )
        errors = client.batch_create_associations(
            "deals", "companies", [{"from_id": "1", "to_id": "2", "type_id": 1}]
        )
        assert errors == [{"message": "conflict"}]
    finally:
        client.close()
