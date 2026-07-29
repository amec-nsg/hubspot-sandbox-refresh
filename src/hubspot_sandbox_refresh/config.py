from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
import tomllib

DATA_DIR = Path("data")
LOGS_DIR = DATA_DIR / "logs"
SCHEMAS_FILE = DATA_DIR / "schemas.json"
ASSOCIATIONS_FILE = DATA_DIR / "associations.json"
CONFIG_FILE = Path("hubspot-refresh.config.toml")
CONFIG_EXAMPLE_FILE = Path("hubspot-refresh.config.example.toml")


@dataclass(frozen=True)
class ObjectConfig:
    logical_name: str
    file_name: str
    external_id_property: str
    kind: str  # native | custom
    native_object_type: str | None = None
    custom_label_plural: str | None = None


@dataclass(frozen=True)
class AppConfig:
    objects: dict[str, ObjectConfig]
    max_lengths: dict[str, int]


def _require_string(data: dict[str, object], key: str, context: str) -> str:
    value = data.get(key)
    if not isinstance(value, str) or not value.strip():
        raise RuntimeError(f"Missing or blank string config value: {context}.{key}")
    return value


def _optional_string(data: dict[str, object], key: str, context: str) -> str | None:
    value = data.get(key)
    if value is None:
        return None
    if not isinstance(value, str) or not value.strip():
        raise RuntimeError(f"Config value must be a non-blank string when set: {context}.{key}")
    return value


def _parse_max_lengths(raw: dict[str, object], config_path: Path) -> dict[str, int]:
    max_lengths_raw = raw.get("max_lengths")
    if max_lengths_raw is None:
        return {}
    if not isinstance(max_lengths_raw, dict):
        raise RuntimeError(f"{config_path}: [max_lengths] must be a table")

    max_lengths: dict[str, int] = {}
    for prop_name, value in max_lengths_raw.items():
        if not isinstance(prop_name, str) or not prop_name.strip():
            raise RuntimeError(f"{config_path}: [max_lengths] keys must be non-blank strings")
        if not isinstance(value, int) or isinstance(value, bool):
            raise RuntimeError(f"{config_path}: max_lengths.{prop_name} must be an integer")
        max_lengths[prop_name] = value
    return max_lengths


def load_objects_config(config_path: Path = CONFIG_FILE) -> AppConfig:
    if not config_path.exists():
        raise RuntimeError(
            f"Missing local config file: {config_path}. "
            f"Copy {CONFIG_EXAMPLE_FILE} to {config_path} and fill in your HubSpot object settings."
        )

    try:
        raw = tomllib.loads(config_path.read_text())
    except tomllib.TOMLDecodeError as exc:
        raise RuntimeError(f"Invalid TOML in {config_path}: {exc}") from exc

    objects_raw = raw.get("objects")
    if not isinstance(objects_raw, dict) or not objects_raw:
        raise RuntimeError(f"{config_path} must contain a non-empty [objects] table")

    objects: dict[str, ObjectConfig] = {}
    for logical_name, object_raw in objects_raw.items():
        context = f"objects.{logical_name}"
        if not isinstance(logical_name, str) or not logical_name.strip():
            raise RuntimeError("Object config keys must be non-blank strings")
        if not isinstance(object_raw, dict):
            raise RuntimeError(f"Config table [{context}] must be a table")

        kind = _require_string(object_raw, "kind", context)
        if kind not in {"native", "custom"}:
            raise RuntimeError(f"{context}.kind must be either 'native' or 'custom'")

        native_object_type = _optional_string(object_raw, "native_object_type", context)
        custom_label_plural = _optional_string(object_raw, "custom_label_plural", context)
        if kind == "native" and not native_object_type:
            raise RuntimeError(f"{context}.native_object_type is required for native objects")
        if kind == "custom" and not custom_label_plural:
            raise RuntimeError(f"{context}.custom_label_plural is required for custom objects")

        objects[logical_name] = ObjectConfig(
            logical_name=logical_name,
            file_name=_require_string(object_raw, "file_name", context),
            external_id_property=_require_string(object_raw, "external_id_property", context),
            kind=kind,
            native_object_type=native_object_type,
            custom_label_plural=custom_label_plural,
        )

    max_lengths = _parse_max_lengths(raw, config_path)

    return AppConfig(objects=objects, max_lengths=max_lengths)


# Properties to always drop on write.
GLOBAL_SKIP_PROPERTIES = {
    "hs_object_id",
    "createdate",
    "hs_lastmodifieddate",
    "hubspot_owner_id",
    # Derived from owner/business-unit assignment, which doesn't map between
    # portals (owners are dropped on write).
    "hs_owning_teams",
    "hs_all_assigned_business_unit_ids",
    # References an engagement by portal-specific ID; engagements aren't migrated,
    # so the sandbox rejects the write with INVALID_OBJECT_COORDINATES.
    "hs_pinned_engagement_id",
}

CALCULATED_PREFIXES = ("hs_calculated_",)
