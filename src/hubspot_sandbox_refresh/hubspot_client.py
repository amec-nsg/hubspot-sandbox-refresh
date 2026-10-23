from __future__ import annotations

import time
from dataclasses import dataclass, field
from typing import Any, Iterable

import httpx

from hubspot_sandbox_refresh.logging_utils import get_verbose_logger


class HubSpotAPIError(RuntimeError):
    pass


MAX_PROPERTIES_QUERY_CHARS = 3000


def _parse_retry_after(value: str | None, attempt: int) -> float:
    if value is not None:
        try:
            return min(float(value), 30.0)
        except ValueError:
            pass
    return min(2**attempt, 30)


@dataclass
class HubSpotClient:
    token: str = field(repr=False)
    portal_label: str
    base_url: str = "https://api.hubapi.com"
    timeout_seconds: float = 60.0
    max_retries: int = 6

    def __post_init__(self) -> None:
        self._client = httpx.Client(
            base_url=self.base_url,
            headers={
                "Authorization": f"Bearer {self.token}",
                "Content-Type": "application/json",
            },
            timeout=self.timeout_seconds,
        )

    def close(self) -> None:
        self._client.close()

    def _request(self, method: str, path: str, **kwargs: Any) -> dict[str, Any]:
        logger = get_verbose_logger()
        last_failure: str | None = None
        for attempt in range(self.max_retries + 1):
            logger.info(
                "portal=%s request method=%s path=%s attempt=%s params=%s json_keys=%s",
                self.portal_label,
                method,
                path,
                attempt + 1,
                kwargs.get("params"),
                sorted((kwargs.get("json") or {}).keys()),
            )
            try:
                response = self._client.request(method, path, **kwargs)
            except httpx.HTTPError as exc:
                last_failure = f"transport error: {exc!r}"
                logger.warning(
                    "portal=%s request_error method=%s path=%s attempt=%s error=%r",
                    self.portal_label,
                    method,
                    path,
                    attempt + 1,
                    exc,
                )
                if attempt >= self.max_retries:
                    break
                wait = min(2**attempt, 30)
                logger.info(
                    "portal=%s retrying method=%s path=%s wait_seconds=%s",
                    self.portal_label,
                    method,
                    path,
                    wait,
                )
                time.sleep(wait)
                continue

            logger.info(
                "portal=%s response method=%s path=%s attempt=%s status=%s bytes=%s",
                self.portal_label,
                method,
                path,
                attempt + 1,
                response.status_code,
                len(response.content),
            )

            if response.status_code in (429, 500, 502, 503, 504):
                last_failure = f"HTTP {response.status_code}: {response.text[:500]}"
                if attempt >= self.max_retries:
                    break
                wait = _parse_retry_after(response.headers.get("Retry-After"), attempt)
                logger.warning(
                    "portal=%s transient_error method=%s path=%s attempt=%s status=%s wait_seconds=%s body=%s",
                    self.portal_label,
                    method,
                    path,
                    attempt + 1,
                    response.status_code,
                    wait,
                    response.text[:500],
                )
                time.sleep(wait)
                continue

            if response.status_code >= 400:
                logger.error(
                    "portal=%s fatal_error method=%s path=%s status=%s body=%s",
                    self.portal_label,
                    method,
                    path,
                    response.status_code,
                    response.text[:500],
                )
                raise HubSpotAPIError(
                    f"[{self.portal_label}] {method} {path} failed ({response.status_code}): {response.text[:500]}"
                )

            if not response.content:
                return {}
            return response.json()

        logger.error(
            "portal=%s request_failed method=%s path=%s attempts=%s last_failure=%s",
            self.portal_label,
            method,
            path,
            self.max_retries + 1,
            last_failure,
        )
        raise HubSpotAPIError(
            f"[{self.portal_label}] {method} {path} failed after {self.max_retries + 1} attempts. "
            f"Last failure: {last_failure}"
        )

    def get_account_info(self) -> dict[str, Any]:
        """Portal metadata for the token in use — notably `portalId` and `accountType`
        (`STANDARD` / `SANDBOX` / `DEVELOPER_TEST`). Used to refuse writes against a
        production portal."""
        return self._request("GET", "/account-info/v3/details")

    def list_schemas(self) -> list[dict[str, Any]]:
        payload = self._request("GET", "/crm/v3/schemas")
        return payload.get("results", [])

    def list_properties(self, object_type: str) -> list[dict[str, Any]]:
        payload = self._request("GET", f"/crm/v3/properties/{object_type}")
        return payload.get("results", [])

    def get_property(self, object_type: str, property_name: str) -> dict[str, Any]:
        return self._request("GET", f"/crm/v3/properties/{object_type}/{property_name}")

    def update_property(
        self, object_type: str, property_name: str, payload: dict[str, Any]
    ) -> dict[str, Any]:
        return self._request(
            "PATCH", f"/crm/v3/properties/{object_type}/{property_name}", json=payload
        )

    # --- property validation rules -------------------------------------------------
    # `object_type` must be something the validations API can resolve: a native name
    # (`deals`, `tickets`) or an objectTypeId (`2-268324351`); a custom object's
    # fully-qualified name is rejected with "Unable to infer object type". There is
    # no delete: DELETE on either the property or the rule-type path is a 405.

    def list_property_validations(self, object_type: str) -> list[dict[str, Any]]:
        """Every property of the object that carries validation rules, as
        `{propertyName, propertyValidationRules: [{ruleType, ruleArguments, ...}]}`."""
        payload = self._request("GET", f"/crm/v3/property-validations/{object_type}")
        return payload.get("results", [])

    def put_property_validation_rule(
        self,
        object_type: str,
        property_name: str,
        rule_type: str,
        rule_arguments: list[str],
        should_apply_normalization: bool | None = None,
    ) -> dict[str, Any]:
        """Create or replace the rule of `rule_type` on the property; other rule types
        on the same property are left alone."""
        body: dict[str, Any] = {"ruleArguments": rule_arguments}
        if should_apply_normalization is not None:
            body["shouldApplyNormalization"] = should_apply_normalization
        return self._request(
            "PUT",
            f"/crm/v3/property-validations/{object_type}/{property_name}/rule-type/{rule_type}",
            json=body,
        )

    def list_association_labels(
        self, from_type: str, to_type: str
    ) -> list[dict[str, Any]]:
        payload = self._request(
            "GET", f"/crm/v4/associations/{from_type}/{to_type}/labels"
        )
        return payload.get("results", [])

    def list_pipelines(self, object_type: str) -> list[dict[str, Any]]:
        payload = self._request("GET", f"/crm/v3/pipelines/{object_type}")
        return payload.get("results", [])

    def list_objects(self, object_type: str, properties: list[str]) -> list[dict[str, Any]]:
        logger = get_verbose_logger()
        joined_length = len(",".join(properties)) if properties else 0
        if joined_length > MAX_PROPERTIES_QUERY_CHARS:
            logger.info(
                "portal=%s object_type=%s properties_query_chars=%s exceeds %s; "
                "using id-scan + batch/read strategy",
                self.portal_label,
                object_type,
                joined_length,
                MAX_PROPERTIES_QUERY_CHARS,
            )
            return self._list_objects_via_batch_read(object_type, properties)

        logger.info(
            "portal=%s object_type=%s properties_query_chars=%s; using single-pass GET",
            self.portal_label,
            object_type,
            joined_length,
        )
        return self._list_objects_via_get(object_type, properties)

    def _list_objects_via_get(
        self, object_type: str, properties: list[str]
    ) -> list[dict[str, Any]]:
        results: list[dict[str, Any]] = []
        after: str | None = None
        while True:
            params: dict[str, Any] = {"limit": 100, "archived": "false"}
            if after:
                params["after"] = after
            if properties:
                params["properties"] = ",".join(properties)
            payload = self._request("GET", f"/crm/v3/objects/{object_type}", params=params)
            results.extend(payload.get("results", []))
            paging = payload.get("paging", {})
            after = paging.get("next", {}).get("after")
            if not after:
                break
        return results

    def list_object_ids(self, object_type: str) -> list[str]:
        ids: list[str] = []
        after: str | None = None
        while True:
            params: dict[str, Any] = {"limit": 100, "archived": "false"}
            if after:
                params["after"] = after
            payload = self._request("GET", f"/crm/v3/objects/{object_type}", params=params)
            ids.extend(
                str(rec["id"]) for rec in payload.get("results", []) if rec.get("id") is not None
            )
            paging = payload.get("paging", {})
            after = paging.get("next", {}).get("after")
            if not after:
                break
        return ids

    def _list_objects_via_batch_read(
        self, object_type: str, properties: list[str]
    ) -> list[dict[str, Any]]:
        ids = self.list_object_ids(object_type)
        results: list[dict[str, Any]] = []
        for chunk in self._chunked(ids, 100):
            payload = self._request(
                "POST",
                f"/crm/v3/objects/{object_type}/batch/read",
                json={"properties": properties, "inputs": [{"id": value} for value in chunk]},
            )
            results.extend(payload.get("results", []))
        return results

    @staticmethod
    def _chunked(items: list[Any], size: int = 100) -> Iterable[list[Any]]:
        for i in range(0, len(items), size):
            yield items[i : i + size]

    def batch_upsert(
        self, object_type: str, records: list[dict[str, Any]], id_property: str
    ) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
        if not records:
            return [], []
        all_results: list[dict[str, Any]] = []
        all_errors: list[dict[str, Any]] = []
        for chunk in self._chunked(records, 100):
            inputs = [
                {
                    "idProperty": id_property,
                    "id": row["external_id"],
                    "properties": row["properties"],
                }
                for row in chunk
            ]
            payload = self._request(
                "POST",
                f"/crm/v3/objects/{object_type}/batch/upsert",
                json={"inputs": inputs},
            )
            all_results.extend(payload.get("results", []))
            all_errors.extend(payload.get("errors") or [])
        return all_results, all_errors

    def batch_create(
        self, object_type: str, records: list[dict[str, Any]]
    ) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
        """Create records. Each record is {"properties": {...}}."""
        if not records:
            return [], []
        all_results: list[dict[str, Any]] = []
        all_errors: list[dict[str, Any]] = []
        for chunk in self._chunked(records, 100):
            payload = self._request(
                "POST",
                f"/crm/v3/objects/{object_type}/batch/create",
                json={"inputs": [{"properties": row["properties"]} for row in chunk]},
            )
            all_results.extend(payload.get("results", []))
            all_errors.extend(payload.get("errors") or [])
        return all_results, all_errors

    def batch_update(
        self, object_type: str, records: list[dict[str, Any]]
    ) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
        """Update records by HubSpot internal id. Each record is {"id", "properties"}."""
        if not records:
            return [], []
        all_results: list[dict[str, Any]] = []
        all_errors: list[dict[str, Any]] = []
        for chunk in self._chunked(records, 100):
            payload = self._request(
                "POST",
                f"/crm/v3/objects/{object_type}/batch/update",
                json={
                    "inputs": [
                        {"id": str(row["id"]), "properties": row["properties"]} for row in chunk
                    ]
                },
            )
            all_results.extend(payload.get("results", []))
            all_errors.extend(payload.get("errors") or [])
        return all_results, all_errors

    def batch_archive(self, object_type: str, ids: list[str]) -> None:
        """Archive records by HubSpot internal id.

        HubSpot's archive is a **soft** delete: records land in the recycle bin for
        ~90 days rather than being destroyed. Archived records do not reserve their
        unique property values, so a purge followed by a reload works (verified
        against the sandbox portal, 2026-07-29). The endpoint answers 204 with an
        empty body, which `_request` returns as `{}`.
        """
        if not ids:
            return
        for chunk in self._chunked(ids, 100):
            self._request(
                "POST",
                f"/crm/v3/objects/{object_type}/batch/archive",
                json={"inputs": [{"id": str(value)} for value in chunk]},
            )

    def batch_read_by_id_property(
        self, object_type: str, id_property: str, external_ids: list[str]
    ) -> list[dict[str, Any]]:
        if not external_ids:
            return []
        all_results: list[dict[str, Any]] = []
        for chunk in self._chunked(external_ids, 100):
            payload = self._request(
                "POST",
                f"/crm/v3/objects/{object_type}/batch/read",
                json={
                    "idProperty": id_property,
                    "properties": [id_property],
                    "inputs": [{"id": value} for value in chunk],
                },
            )
            all_results.extend(payload.get("results", []))
        return all_results

    def batch_read_associations(
        self, from_type: str, to_type: str, from_ids: list[str]
    ) -> list[dict[str, Any]]:
        if not from_ids:
            return []
        merged: dict[str, dict[str, Any]] = {}
        path = f"/crm/v4/associations/{from_type}/{to_type}/batch/read"

        def _merge(result: dict[str, Any]) -> str | None:
            from_id = str((result.get("from") or {}).get("id") or "")
            if not from_id:
                return None
            entry = merged.setdefault(from_id, {"from": {"id": from_id}, "to": []})
            entry["to"].extend(result.get("to") or [])
            next_after = (result.get("paging") or {}).get("next", {}).get("after")
            return next_after

        for chunk in self._chunked(from_ids, 100):
            payload = self._request(
                "POST", path, json={"inputs": [{"id": value} for value in chunk]}
            )
            pending: list[dict[str, str]] = []
            for result in payload.get("results", []):
                next_after = _merge(result)
                if next_after:
                    pending.append(
                        {"id": str((result.get("from") or {}).get("id")), "after": next_after}
                    )

            while pending:
                payload = self._request("POST", path, json={"inputs": pending})
                pending = []
                for result in payload.get("results", []):
                    next_after = _merge(result)
                    if next_after:
                        pending.append(
                            {
                                "id": str((result.get("from") or {}).get("id")),
                                "after": next_after,
                            }
                        )

        return list(merged.values())

    def batch_create_associations(
        self, from_type: str, to_type: str, rows: list[dict[str, Any]]
    ) -> list[dict[str, Any]]:
        if not rows:
            return []
        all_errors: list[dict[str, Any]] = []
        for chunk in self._chunked(rows, 100):
            inputs = [
                {
                    "from": {"id": row["from_id"]},
                    "to": {"id": row["to_id"]},
                    "types": [
                        {
                            "associationCategory": row.get("category", "HUBSPOT_DEFINED"),
                            "associationTypeId": row["type_id"],
                        }
                    ],
                }
                for row in chunk
            ]
            payload = self._request(
                "POST",
                f"/crm/v4/associations/{from_type}/{to_type}/batch/create",
                json={"inputs": inputs},
            )
            all_errors.extend(payload.get("errors") or [])
        return all_errors
