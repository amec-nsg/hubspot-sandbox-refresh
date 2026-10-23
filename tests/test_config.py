from __future__ import annotations

import pytest

from hubspot_sandbox_refresh.config import load_objects_config


def _write(tmp_path, text: str):
    path = tmp_path / "hubspot-refresh.config.toml"
    path.write_text(text)
    return path


def test_load_objects_config_happy_path(tmp_path):
    path = _write(
        tmp_path,
        """
        [objects.deal]
        file_name = "deals.json"
        external_id_property = "deal_ext_id"
        kind = "native"
        native_object_type = "deals"

        [objects.widget]
        file_name = "widgets.json"
        external_id_property = "widget_ext_id"
        kind = "custom"
        custom_label_plural = "Widgets"
        """,
    )

    app_config = load_objects_config(path)
    objects = app_config.objects

    assert set(objects) == {"deal", "widget"}
    deal = objects["deal"]
    assert deal.kind == "native"
    assert deal.native_object_type == "deals"
    # The singular key normalises to a one-element list, so existing config files
    # keep working untouched.
    assert deal.external_id_properties == ("deal_ext_id",)
    assert deal.pipeline_properties == ("pipeline", "dealstage")
    assert deal.match_strategy == "upsert"
    widget = objects["widget"]
    assert widget.kind == "custom"
    assert widget.custom_label_plural == "Widgets"
    assert widget.external_id_properties == ("widget_ext_id",)
    assert widget.pipeline_properties == ()
    assert app_config.max_lengths == {}


def test_load_objects_config_accepts_external_id_properties_list(tmp_path):
    path = _write(
        tmp_path,
        """
        [objects.change_order]
        file_name = "change_orders.json"
        external_id_properties = ["request_id", "change_order_id"]
        kind = "custom"
        custom_label_plural = "Change Orders"
        pipeline_properties = ["hs_pipeline", "hs_pipeline_stage"]
        match_strategy = "index"
        """,
    )

    change_order = load_objects_config(path).objects["change_order"]

    assert change_order.external_id_properties == ("request_id", "change_order_id")
    assert change_order.pipeline_properties == ("hs_pipeline", "hs_pipeline_stage")
    assert change_order.match_strategy == "index"


def test_load_objects_config_rejects_empty_external_id_properties(tmp_path):
    path = _write(
        tmp_path,
        """
        [objects.widget]
        file_name = "widgets.json"
        external_id_properties = []
        kind = "custom"
        custom_label_plural = "Widgets"
        """,
    )

    with pytest.raises(RuntimeError, match="external_id_properties must not be empty"):
        load_objects_config(path)


def test_load_objects_config_rejects_both_external_id_keys(tmp_path):
    path = _write(
        tmp_path,
        """
        [objects.widget]
        file_name = "widgets.json"
        external_id_property = "widget_ext_id"
        external_id_properties = ["widget_ext_id"]
        kind = "custom"
        custom_label_plural = "Widgets"
        """,
    )

    with pytest.raises(RuntimeError, match="not both"):
        load_objects_config(path)


def test_load_objects_config_rejects_duplicate_external_id_properties(tmp_path):
    path = _write(
        tmp_path,
        """
        [objects.widget]
        file_name = "widgets.json"
        external_id_properties = ["a", "a"]
        kind = "custom"
        custom_label_plural = "Widgets"
        """,
    )

    with pytest.raises(RuntimeError, match="must not repeat a property name"):
        load_objects_config(path)


def test_load_objects_config_explicit_empty_pipeline_properties_disables_pipelines(tmp_path):
    path = _write(
        tmp_path,
        """
        [objects.deal]
        file_name = "deals.json"
        external_id_property = "deal_ext_id"
        kind = "native"
        native_object_type = "deals"
        pipeline_properties = []
        """,
    )

    assert load_objects_config(path).objects["deal"].pipeline_properties == ()


def test_load_objects_config_rejects_one_sided_pipeline_properties(tmp_path):
    path = _write(
        tmp_path,
        """
        [objects.widget]
        file_name = "widgets.json"
        external_id_property = "widget_ext_id"
        kind = "custom"
        custom_label_plural = "Widgets"
        pipeline_properties = ["hs_pipeline"]
        """,
    )

    with pytest.raises(RuntimeError, match="exactly two entries"):
        load_objects_config(path)


def test_load_objects_config_rejects_unknown_match_strategy(tmp_path):
    path = _write(
        tmp_path,
        """
        [objects.widget]
        file_name = "widgets.json"
        external_id_property = "widget_ext_id"
        kind = "custom"
        custom_label_plural = "Widgets"
        match_strategy = "magic"
        """,
    )

    with pytest.raises(RuntimeError, match="match_strategy must be one of"):
        load_objects_config(path)


def test_load_objects_config_parses_max_lengths(tmp_path):
    path = _write(
        tmp_path,
        """
        [objects.deal]
        file_name = "deals.json"
        external_id_property = "deal_ext_id"
        kind = "native"
        native_object_type = "deals"

        [max_lengths]
        some_property = 50
        """,
    )

    app_config = load_objects_config(path)

    assert app_config.max_lengths == {"some_property": 50}


def test_load_objects_config_invalid_max_lengths_value(tmp_path):
    path = _write(
        tmp_path,
        """
        [objects.deal]
        file_name = "deals.json"
        external_id_property = "deal_ext_id"
        kind = "native"
        native_object_type = "deals"

        [max_lengths]
        some_property = "fifty"
        """,
    )

    with pytest.raises(RuntimeError, match="max_lengths.some_property must be an integer"):
        load_objects_config(path)


def test_load_objects_config_missing_file(tmp_path):
    with pytest.raises(RuntimeError, match="Missing local config file"):
        load_objects_config(tmp_path / "does-not-exist.toml")


def test_load_objects_config_invalid_toml(tmp_path):
    path = _write(tmp_path, "this is not [valid toml")
    with pytest.raises(RuntimeError, match="Invalid TOML"):
        load_objects_config(path)


def test_load_objects_config_missing_kind(tmp_path):
    path = _write(
        tmp_path,
        """
        [objects.deal]
        file_name = "deals.json"
        external_id_property = "deal_ext_id"
        native_object_type = "deals"
        """,
    )
    with pytest.raises(RuntimeError, match="objects.deal.kind"):
        load_objects_config(path)


def test_load_objects_config_native_without_native_object_type(tmp_path):
    path = _write(
        tmp_path,
        """
        [objects.deal]
        file_name = "deals.json"
        external_id_property = "deal_ext_id"
        kind = "native"
        """,
    )
    with pytest.raises(RuntimeError, match="native_object_type is required"):
        load_objects_config(path)


def test_load_objects_config_custom_without_label_plural(tmp_path):
    path = _write(
        tmp_path,
        """
        [objects.widget]
        file_name = "widgets.json"
        external_id_property = "widget_ext_id"
        kind = "custom"
        """,
    )
    with pytest.raises(RuntimeError, match="custom_label_plural is required"):
        load_objects_config(path)


def test_load_objects_config_record_id_source(tmp_path):
    path = _write(
        tmp_path,
        """
        [objects.ticket]
        file_name = "tickets.json"
        external_id_source = "record_id"
        external_id_property = "prod_object_id"
        kind = "native"
        native_object_type = "tickets"
        pipeline_properties = ["hs_pipeline", "hs_pipeline_stage"]
        """,
    )

    ticket = load_objects_config(path).objects["ticket"]

    assert ticket.external_id_source == "record_id"
    assert ticket.external_id_properties == ("prod_object_id",)


def test_load_objects_config_external_id_source_defaults_to_properties(tmp_path):
    path = _write(
        tmp_path,
        """
        [objects.deal]
        file_name = "deals.json"
        external_id_property = "deal_ext_id"
        kind = "native"
        native_object_type = "deals"
        """,
    )

    assert load_objects_config(path).objects["deal"].external_id_source == "properties"


def test_load_objects_config_rejects_unknown_external_id_source(tmp_path):
    path = _write(
        tmp_path,
        """
        [objects.ticket]
        file_name = "tickets.json"
        external_id_source = "portal_id"
        external_id_property = "prod_object_id"
        kind = "native"
        native_object_type = "tickets"
        """,
    )

    with pytest.raises(RuntimeError, match="external_id_source must be one of"):
        load_objects_config(path)


def test_load_objects_config_record_id_requires_single_external_id_property(tmp_path):
    path = _write(
        tmp_path,
        """
        [objects.ticket]
        file_name = "tickets.json"
        external_id_source = "record_id"
        external_id_properties = ["prod_object_id", "other_id"]
        kind = "native"
        native_object_type = "tickets"
        """,
    )

    with pytest.raises(RuntimeError, match="exactly one external-ID property"):
        load_objects_config(path)


# --- resolve_only ---------------------------------------------------------------------------


def _dummy_objects():
    # resolve_only only looks at the keys.
    return {"deal": object(), "ticket": object(), "company": object()}


def test_resolve_only_absent_flag_means_no_filter():
    from hubspot_sandbox_refresh.config import resolve_only

    assert resolve_only(_dummy_objects(), None) is None
    assert resolve_only(_dummy_objects(), []) is None


def test_resolve_only_accepts_repeats_and_comma_lists():
    from hubspot_sandbox_refresh.config import resolve_only

    assert resolve_only(_dummy_objects(), ["ticket"]) == {"ticket"}
    assert resolve_only(_dummy_objects(), ["ticket,deal", "company"]) == {
        "ticket",
        "deal",
        "company",
    }


def test_resolve_only_rejects_unknown_names():
    from hubspot_sandbox_refresh.config import resolve_only

    with pytest.raises(RuntimeError, match="tickets"):
        # Plural typo of a valid name: must fail loudly, not load everything.
        resolve_only(_dummy_objects(), ["tickets"])


def test_resolve_only_rejects_blank_values():
    from hubspot_sandbox_refresh.config import resolve_only

    with pytest.raises(RuntimeError, match="named no objects"):
        resolve_only(_dummy_objects(), [" , "])


def test_load_objects_config_parses_skip_properties(tmp_path):
    path = _write(
        tmp_path,
        """
        [objects.deal]
        file_name = "deals.json"
        external_id_property = "deal_ext_id"
        kind = "native"
        native_object_type = "deals"
        skip_properties = ["complete_estimate_by", "another_field"]
        """,
    )

    app_config = load_objects_config(path)

    assert app_config.objects["deal"].skip_properties == ("complete_estimate_by", "another_field")


def test_load_objects_config_skip_properties_defaults_to_empty(tmp_path):
    path = _write(
        tmp_path,
        """
        [objects.deal]
        file_name = "deals.json"
        external_id_property = "deal_ext_id"
        kind = "native"
        native_object_type = "deals"
        """,
    )

    assert load_objects_config(path).objects["deal"].skip_properties == ()
