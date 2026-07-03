from __future__ import annotations

import inspect

from hubspot_sandbox_refresh.dump import _sanitize_properties, run_dump


def test_run_dump_has_no_dry_run_parameter():
    assert "dry_run" not in inspect.signature(run_dump).parameters


def test_sanitize_properties_strips_global_skip_list():
    props = {"createdate": "2024-01-01", "name": "Acme"}
    out = _sanitize_properties(props, read_only_names=set())
    assert out == {"name": "Acme"}


def test_sanitize_properties_strips_read_only():
    props = {"score": "42", "name": "Acme"}
    out = _sanitize_properties(props, read_only_names={"score"})
    assert out == {"name": "Acme"}


def test_sanitize_properties_strips_hs_calculated_prefix():
    props = {"hs_calculated_total": "100", "name": "Acme"}
    out = _sanitize_properties(props, read_only_names=set())
    assert out == {"name": "Acme"}


def test_sanitize_properties_keeps_everything_else():
    props = {"name": "Acme", "custom_field": "value"}
    out = _sanitize_properties(props, read_only_names=set())
    assert out == {"name": "Acme", "custom_field": "value"}
