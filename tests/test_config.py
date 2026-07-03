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
    assert deal.external_id_property == "deal_ext_id"
    widget = objects["widget"]
    assert widget.kind == "custom"
    assert widget.custom_label_plural == "Widgets"
    assert app_config.max_lengths == {}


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
