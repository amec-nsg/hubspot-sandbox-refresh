from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path

DATA_DIR = Path("data")
LOGS_DIR = DATA_DIR / "logs"
SCHEMAS_FILE = DATA_DIR / "schemas.json"
ASSOCIATIONS_FILE = DATA_DIR / "associations.json"


@dataclass(frozen=True)
class ObjectConfig:
    logical_name: str
    file_name: str
    external_id_property: str
    kind: str  # native | custom
    native_object_type: str | None = None
    custom_label_plural: str | None = None


OBJECTS: dict[str, ObjectConfig] = {
    "deal": ObjectConfig(
        logical_name="deal",
        file_name="deals.json",
        external_id_property="n4empire_project_id",
        kind="native",
        native_object_type="deals",
    ),
    "company": ObjectConfig(
        logical_name="company",
        file_name="companies.json",
        external_id_property="n4empire_company_id",
        kind="native",
        native_object_type="companies",
    ),
    "property": ObjectConfig(
        logical_name="property",
        file_name="properties.json",
        external_id_property="uid_4empire_property_id",
        kind="custom",
        custom_label_plural="Properties",
    ),
    "management_office": ObjectConfig(
        logical_name="management_office",
        file_name="management_offices.json",
        external_id_property="n4empire_office_id",
        kind="custom",
        custom_label_plural="Management Offices",
    ),
}

# Properties to always drop on write.
GLOBAL_SKIP_PROPERTIES = {
    "hs_object_id",
    "createdate",
    "hs_lastmodifieddate",
    "hubspot_owner_id",
}

CALCULATED_PREFIXES = ("hs_calculated_",)
