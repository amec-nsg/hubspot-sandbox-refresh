from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
import tomllib

DATA_DIR = Path("data")
LOGS_DIR = DATA_DIR / "logs"
SCHEMAS_FILE = DATA_DIR / "schemas.json"
ASSOCIATIONS_FILE = DATA_DIR / "associations.json"
CONFIG_FILE = Path("hubspot-refresh.config.toml")
CONFIG_EXAMPLE_FILE = Path("hubspot-refresh.config.example.toml")
# Each account (a prod/sandbox portal pair) gets accounts/<name>/ holding its own .env,
# config TOML and data dir; --account <name> selects one.
ACCOUNTS_DIR = Path("accounts")
ENV_FILE_NAME = ".env"


@dataclass(frozen=True)
class AccountPaths:
    name: str
    root: Path
    config: Path
    data_dir: Path
    env_file: Path


def resolve_account(name: str, accounts_dir: Path = ACCOUNTS_DIR) -> AccountPaths:
    """Map an account name to its directory layout, or raise ValueError.

    The .env must exist: falling back to whatever tokens happen to be in the
    environment is exactly how a run ends up pointed at the other account's portals.
    """
    if not name or name.startswith(".") or Path(name).name != name:
        raise ValueError(f"invalid account name {name!r}: use a plain directory name")
    root = accounts_dir / name
    if not root.is_dir():
        available = (
            sorted(p.name for p in accounts_dir.iterdir() if p.is_dir())
            if accounts_dir.is_dir()
            else []
        )
        hint = f"available: {', '.join(available)}" if available else f"no accounts under {accounts_dir}/"
        raise ValueError(f"unknown account {name!r} (no directory {root}); {hint}")
    env_file = root / ENV_FILE_NAME
    if not env_file.is_file():
        raise ValueError(
            f"account {name!r} has no {env_file}; create it with HUBSPOT_PROD_TOKEN "
            f"and HUBSPOT_SANDBOX_TOKEN (see .env.example)"
        )
    return AccountPaths(
        name=name,
        root=root,
        config=root / CONFIG_FILE,
        data_dir=root / DATA_DIR,
        env_file=env_file,
    )


# How load matches a dumped row to an existing sandbox record.
#   upsert — POST batch/upsert with idProperty=<external id property>. Requires the
#            property to be a unique-value property in both portals; HubSpot silently
#            fails to match on non-unique properties, creating a duplicate per run.
#   index  — read every sandbox record's external-ID properties once, build an
#            in-memory {(id_property, value) -> sandbox id} index, then batch/update
#            the matches and batch/create the rest. Works with non-unique properties.
MATCH_STRATEGY_UPSERT = "upsert"
MATCH_STRATEGY_INDEX = "index"
MATCH_STRATEGIES = {MATCH_STRATEGY_UPSERT, MATCH_STRATEGY_INDEX}

# Where a record's external ID comes from.
#   properties — an external-system ID stored in one of the record's own properties
#                (the original behaviour; requires the property in both portals).
#   record_id  — the record has no external-system ID; the prod record's own HubSpot
#                ID (the envelope `id`) is used as the key, and load writes it into a
#                sandbox-only property named by external_id_property. The property
#                only needs to exist in the sandbox, not in prod.
EXTERNAL_ID_SOURCE_PROPERTIES = "properties"
EXTERNAL_ID_SOURCE_RECORD_ID = "record_id"
EXTERNAL_ID_SOURCES = {EXTERNAL_ID_SOURCE_PROPERTIES, EXTERNAL_ID_SOURCE_RECORD_ID}

# Deals name their pipeline properties differently from every other object type
# (custom objects use hs_pipeline / hs_pipeline_stage).
DEAL_PIPELINE_PROPERTIES = ("pipeline", "dealstage")


@dataclass(frozen=True)
class ObjectConfig:
    logical_name: str
    file_name: str
    # External-ID properties in preference order; the first one set on a record wins.
    # With external_id_source = "record_id" this is exactly one sandbox-only property
    # that load fills with the prod record's HubSpot ID.
    external_id_properties: tuple[str, ...]
    kind: str  # native | custom
    native_object_type: str | None = None
    custom_label_plural: str | None = None
    # (pipeline_property, stage_property), or empty when the object has no pipeline.
    pipeline_properties: tuple[str, ...] = ()
    match_strategy: str = MATCH_STRATEGY_UPSERT
    external_id_source: str = EXTERNAL_ID_SOURCE_PROPERTIES
    # Properties never written to the sandbox for this object, on top of
    # GLOBAL_SKIP_PROPERTIES. The escape hatch for portal-specific fields the sandbox
    # rejects on write (e.g. a date property with a "must be in the future" rule).
    skip_properties: tuple[str, ...] = ()


def pick_external_id(
    properties: dict[str, object], id_properties: tuple[str, ...] | list[str]
) -> tuple[str, str] | None:
    """Return (id_property, external_id) for the first candidate property that is set.

    Preference order matters and is not "last non-empty wins": a record whose first
    candidate is populated must keep that key for life, even once a later candidate
    is also populated, or the key flips mid-lifecycle and the next run creates a
    duplicate instead of updating the existing sandbox record.
    """
    for name in id_properties:
        value = properties.get(name)
        if value is None:
            continue
        text = str(value).strip()
        if text:
            return name, text
    return None


def resolve_only(
    objects: dict[str, ObjectConfig], only_args: list[str] | None
) -> set[str] | None:
    """Resolve repeated/comma-separated --only values to a validated set of logical names.

    None (flag absent) means no filter. Unknown names raise rather than being ignored:
    a typo'd --only silently loading everything is exactly the surprise the flag's user
    is trying to avoid.
    """
    if not only_args:
        return None
    names = {name.strip() for arg in only_args for name in arg.split(",") if name.strip()}
    if not names:
        raise RuntimeError("--only was given but named no objects")
    unknown = sorted(names - set(objects))
    if unknown:
        raise RuntimeError(
            f"--only names no configured object: {', '.join(unknown)} "
            f"(configured: {', '.join(objects)})"
        )
    return names


CUTOFF_FORMAT_HELP = (
    "accepted formats: a bare date (2026-06-01), or an ISO 8601 datetime with an "
    "offset (2026-06-01T12:00:00+02:00 / 2026-06-01T12:00:00Z) or without one "
    "(2026-06-01T12:00:00, assumed UTC)"
)


def parse_iso_datetime(raw: str) -> datetime:
    """Parse an ISO 8601 date or datetime into a tz-aware UTC datetime.

    A value with no offset is assumed to be UTC — HubSpot's `createdAt`/`updatedAt`
    always carry `Z`, and a bare `--created-before` date is most usefully read as UTC.
    Raises ValueError on anything unparseable.
    """
    parsed = datetime.fromisoformat(str(raw).strip())
    if parsed.tzinfo is None:
        return parsed.replace(tzinfo=UTC)
    return parsed.astimezone(UTC)


def parse_cutoff(raw: str) -> datetime:
    """Resolve a `--created-before` value to a tz-aware UTC datetime.

    The comparison against it is strictly less-than, so a bare date excludes the whole
    of that date (`2026-06-01` keeps nothing created on or after midnight UTC that day).
    """
    try:
        return parse_iso_datetime(raw)
    except ValueError as exc:
        raise RuntimeError(f"Could not parse cut-off {raw!r}: {CUTOFF_FORMAT_HELP}") from exc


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


def _optional_string_list(
    data: dict[str, object], key: str, context: str
) -> list[str] | None:
    value = data.get(key)
    if value is None:
        return None
    if not isinstance(value, list):
        raise RuntimeError(f"{context}.{key} must be an array of strings")
    out: list[str] = []
    for item in value:
        if not isinstance(item, str) or not item.strip():
            raise RuntimeError(f"{context}.{key} entries must be non-blank strings")
        out.append(item)
    return out


def _parse_external_id_properties(object_raw: dict[str, object], context: str) -> tuple[str, ...]:
    singular = _optional_string(object_raw, "external_id_property", context)
    plural = _optional_string_list(object_raw, "external_id_properties", context)

    if singular is not None and plural is not None:
        raise RuntimeError(
            f"{context}: set either external_id_property or external_id_properties, not both"
        )
    if plural is None:
        if singular is None:
            raise RuntimeError(
                f"Missing or blank string config value: {context}.external_id_property"
            )
        plural = [singular]
    if not plural:
        raise RuntimeError(f"{context}.external_id_properties must not be empty")
    if len(set(plural)) != len(plural):
        raise RuntimeError(f"{context}.external_id_properties must not repeat a property name")
    return tuple(plural)


def _parse_pipeline_properties(
    object_raw: dict[str, object], context: str, native_object_type: str | None
) -> tuple[str, ...]:
    configured = _optional_string_list(object_raw, "pipeline_properties", context)
    if configured is None:
        # Default keeps existing config files working untouched: deals have a
        # pipeline, everything else opts in explicitly.
        return DEAL_PIPELINE_PROPERTIES if native_object_type == "deals" else ()
    if configured and len(configured) != 2:
        raise RuntimeError(
            f"{context}.pipeline_properties must be empty or contain exactly two entries: "
            f"[pipeline_property, stage_property]"
        )
    return tuple(configured)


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

        match_strategy = (
            _optional_string(object_raw, "match_strategy", context) or MATCH_STRATEGY_UPSERT
        )
        if match_strategy not in MATCH_STRATEGIES:
            raise RuntimeError(
                f"{context}.match_strategy must be one of: "
                + ", ".join(sorted(MATCH_STRATEGIES))
            )

        external_id_source = (
            _optional_string(object_raw, "external_id_source", context)
            or EXTERNAL_ID_SOURCE_PROPERTIES
        )
        if external_id_source not in EXTERNAL_ID_SOURCES:
            raise RuntimeError(
                f"{context}.external_id_source must be one of: "
                + ", ".join(sorted(EXTERNAL_ID_SOURCES))
            )

        external_id_properties = _parse_external_id_properties(object_raw, context)
        if (
            external_id_source == EXTERNAL_ID_SOURCE_RECORD_ID
            and len(external_id_properties) != 1
        ):
            # The key is always the prod record ID, so there is nothing for a
            # preference order to choose between.
            raise RuntimeError(
                f"{context}: external_id_source = \"record_id\" requires exactly one "
                f"external-ID property (the sandbox property that carries the prod "
                f"record ID)"
            )

        objects[logical_name] = ObjectConfig(
            logical_name=logical_name,
            file_name=_require_string(object_raw, "file_name", context),
            external_id_properties=external_id_properties,
            kind=kind,
            native_object_type=native_object_type,
            custom_label_plural=custom_label_plural,
            pipeline_properties=_parse_pipeline_properties(
                object_raw, context, native_object_type
            ),
            match_strategy=match_strategy,
            external_id_source=external_id_source,
            skip_properties=tuple(
                _optional_string_list(object_raw, "skip_properties", context) or ()
            ),
        )

    max_lengths = _parse_max_lengths(raw, config_path)

    return AppConfig(objects=objects, max_lengths=max_lengths)


# Properties to always drop on write.
GLOBAL_SKIP_PROPERTIES = {
    "hs_object_id",
    "createdate",
    "hs_lastmodifieddate",
    "hubspot_owner_id",
    # Derived from owner/business-unit/team assignment, which doesn't map between
    # portals (owners are dropped on write). hs_assigned_team_ids additionally has
    # read-only options in the sandbox, so its values can't even be re-created there.
    "hs_owning_teams",
    "hs_all_assigned_business_unit_ids",
    "hs_assigned_team_ids",
    # References an engagement by portal-specific ID; engagements aren't migrated,
    # so the sandbox rejects the write with INVALID_OBJECT_COORDINATES.
    "hs_pinned_engagement_id",
}

CALCULATED_PREFIXES = ("hs_calculated_",)
