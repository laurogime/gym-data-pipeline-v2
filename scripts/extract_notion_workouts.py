"""In-memory, read-only Notion extraction. Importing this module performs no I/O."""

from copy import deepcopy
from datetime import datetime
import math
from urllib.parse import quote, unquote, urlencode
from uuid import UUID

from scripts import verify_notion_schema as schema


PAGE_SIZE = 100
MAX_PAGINATION_PAGES = 10_000


class ExtractionError(RuntimeError):
    """A safe extraction failure; no partial result or private values are exposed."""


def parse_uuid(value) -> UUID:
    """Validate a supplied UUID string without changing it; reject invalid identifiers safely."""
    if not isinstance(value, str) or not value.strip():
        raise ExtractionError("Missing or malformed Notion identifier.")
    try:
        return UUID(value)
    except ValueError:
        raise ExtractionError("Missing or malformed Notion identifier.") from None


def check_timestamp(value) -> None:
    """Require an ISO timestamp with timezone; preserve the supplied string or fail safely."""
    if not isinstance(value, str):
        raise ExtractionError("Missing or malformed source timestamp.")
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        raise ExtractionError("Missing or malformed source timestamp.") from None
    if parsed.tzinfo is None or parsed.utcoffset() is None:
        raise ExtractionError("Source timestamp has no timezone.")


def index_properties(properties) -> dict:
    """Build an opaque-ID lookup from display-name keys; reject malformed or duplicate IDs."""
    if not isinstance(properties, dict):
        raise ExtractionError("Page properties must be an object.")
    result = {}
    for prop in properties.values():
        if not isinstance(prop, dict):
            raise ExtractionError("Page property mapping is malformed.")
        property_id = prop.get("id")
        if not isinstance(property_id, str) or not property_id.strip():
            raise ExtractionError("Page property ID is missing or malformed.")
        if property_id in result:
            raise ExtractionError("Duplicate page property ID.")
        result[property_id] = prop
    return result


def paginated_results(method: str, path: str):
    """Yield every result from a fixed query/property endpoint, or raise a safe failure.

    Validate pagination state before yielding each batch. Reject incomplete query
    status, cursor cycles, inconsistent termination, and an excessive page count.
    Never follow server-provided URLs. Callers must not return accumulated partial data.
    """
    cursor = None
    seen_cursors = set()
    for _ in range(MAX_PAGINATION_PAGES):
        parameters = {"page_size": PAGE_SIZE}
        if cursor is not None:
            parameters["start_cursor"] = cursor
        if method == "POST":
            # Include available archived pages too; do not apply workout filters.
            payload = schema.request_json(method, path, {**parameters, "archive_status": "all"}, retry=True)
        else:
            payload = schema.request_json(method, path + "?" + urlencode(parameters), retry=True)
        if not isinstance(payload, dict) or payload.get("object") != "list":
            raise ExtractionError("Notion pagination response is malformed.")
        status = payload.get("request_status")
        if "request_status" in payload:
            if not isinstance(status, dict) or status.get("type") != "complete" or status.get("incomplete_reason"):
                raise ExtractionError("Notion reported an incomplete or invalid query result.")
        results = payload.get("results")
        has_more = payload.get("has_more")
        if not isinstance(results, list) or not isinstance(has_more, bool) or "next_cursor" not in payload:
            raise ExtractionError("Notion pagination fields are malformed.")
        next_cursor = payload["next_cursor"]
        if has_more:
            if not results or not isinstance(next_cursor, str) or not next_cursor.strip():
                raise ExtractionError("Notion pagination is incomplete.")
            if next_cursor in seen_cursors:
                raise ExtractionError("Notion pagination cursor repeated.")
            seen_cursors.add(next_cursor)
        elif next_cursor is not None:
            raise ExtractionError("Notion pagination termination is inconsistent.")
        yield from results
        if not has_more:
            return
        cursor = next_cursor
    raise ExtractionError("Notion pagination safety limit reached.")


def check_value(value, property_type: str) -> None:
    """Reject malformed typed values without applying measurement or reporting rules.

    Null numbers and empty relations/titles are valid source values. No coercion,
    pairing, text flattening, or measurement filtering is performed.
    """
    if property_type == "number":
        if value is not None and (isinstance(value, bool) or not isinstance(value, (int, float))):
            raise ExtractionError("Mapped numeric value is malformed.")
        if isinstance(value, float) and not math.isfinite(value):
            raise ExtractionError("Mapped numeric value is not finite.")
    elif property_type == "checkbox":
        if not isinstance(value, bool):
            raise ExtractionError("Mapped checkbox value is malformed.")
    elif property_type == "created_time":
        check_timestamp(value)
    elif property_type == "title":
        if not isinstance(value, list):
            raise ExtractionError("Mapped title value is malformed.")
        for item in value:
            if not isinstance(item, dict) or item.get("type") not in {"text", "mention", "equation"}:
                raise ExtractionError("Mapped title item is malformed.")
            if not isinstance(item.get(item["type"]), dict):
                raise ExtractionError("Mapped title item payload is malformed.")
    elif property_type == "relation":
        if not isinstance(value, list):
            raise ExtractionError("Mapped relation value is malformed.")
        seen = set()
        for reference in value:
            if not isinstance(reference, dict):
                raise ExtractionError("Mapped relation reference is malformed.")
            identifier = parse_uuid(reference.get("id"))
            if identifier in seen:
                raise ExtractionError("Duplicate reference in relation values.")
            seen.add(identifier)


def complete_property(page_id: str, prop: dict, property_type: str) -> list:
    """Retrieve an entire title/relation from its first property-item page.

    Match every item by ID/type. A matching inline prefix guards against a changed
    or truncated read; a relation marked has_more must actually gain references.
    Returned values preserve the property endpoint's rich-text/reference objects.
    """
    property_id = prop["id"]
    # Notion returns URL-encoded IDs. Canonicalize one path segment without
    # double-encoding existing escapes or using display names/next_url fields.
    segment = quote(unquote(property_id, errors="strict"), safe="")
    path = f"/v1/pages/{parse_uuid(page_id)}/properties/{segment}"
    values = []
    for item in paginated_results("GET", path):
        if not isinstance(item, dict) or item.get("object") != "property_item":
            raise ExtractionError("Notion property item is malformed.")
        if item.get("id") != property_id or item.get("type") != property_type or property_type not in item:
            raise ExtractionError("Notion property item identity or type is incorrect.")
        values.append(deepcopy(item[property_type]))
    check_value(values, property_type)
    inline = prop[property_type]
    if values[:len(inline)] != inline:
        raise ExtractionError("Paginated property disagrees with its inline prefix.")
    if property_type == "relation" and prop["has_more"] and len(values) <= len(inline):
        raise ExtractionError("Paginated relation retrieval is incomplete.")
    return values


def extract_page(page: dict, source_config: dict, expected_fields: dict) -> dict:
    """Copy one source page into traceable mapped values; reject malformed/incomplete data.

    Preserve raw IDs, timestamps, parent, optional archive/trash flags, and typed
    values. Unknown display names are ignored. This function never cleans values.
    """
    if not isinstance(page, dict) or page.get("object") != "page":
        raise ExtractionError("Query result is not a complete page object.")
    parse_uuid(page.get("id"))
    check_timestamp(page.get("created_time"))
    check_timestamp(page.get("last_edited_time"))
    parent = page.get("parent")
    if not isinstance(parent, dict) or parent.get("type") != "data_source_id":
        raise ExtractionError("Page parent is missing or malformed.")
    if parse_uuid(parent.get("data_source_id")) != parse_uuid(source_config["data_source_id"]):
        raise ExtractionError("Page belongs to a different source.")
    properties = index_properties(page.get("properties"))
    mapped = {}
    for field_name, property_type in expected_fields.items():
        property_id = source_config["properties"][field_name]["id"]
        prop = properties.get(property_id)
        if prop is None or prop.get("type") != property_type or property_type not in prop:
            raise ExtractionError("A required page property is missing or incompatible.")
        value = prop[property_type]
        check_value(value, property_type)
        if property_type == "relation":
            if not isinstance(prop.get("has_more"), bool):
                raise ExtractionError("Relation completeness flag is missing or malformed.")
            if prop["has_more"]:
                value = complete_property(page["id"], prop, property_type)
        elif property_type == "title":
            # Inline titles can omit mentions without a has_more flag. Always
            # retrieve title items rather than assume a short inline array is complete.
            value = complete_property(page["id"], prop, property_type)
        mapped[field_name] = {"id": property_id, "type": property_type, "value": deepcopy(value)}
    record = {
        "page_id": page["id"], "created_time": page["created_time"],
        "last_edited_time": page["last_edited_time"], "parent": deepcopy(parent),
        "properties": mapped,
    }
    for flag in ("archived", "is_archived", "in_trash"):
        if flag in page:
            if not isinstance(page[flag], bool):
                raise ExtractionError("Page archive/trash flag is malformed.")
            record[flag] = page[flag]
    return record


def extract_workouts(configuration: dict) -> dict:
    """Return complete in-memory records for all three sources, or raise ExtractionError.

    configuration uses Issue #7's sources/IDs/properties format. Preflight and live
    schema verification precede all record requests. No partial result is returned,
    no input is mutated, and nothing is printed or persisted. NOTION_TOKEN is read
    by the shared HTTP helper only after configuration passes preflight.
    """
    try:
        if schema.check_configuration(configuration):
            raise ExtractionError("Configuration preflight failed; extraction did not start.")
        metadata = schema.retrieve_metadata(configuration, retry=True)
        if schema.validate_schema(configuration, metadata):
            raise ExtractionError("Source schema verification failed; extraction did not start.")
        result = {"sources": {}}
        seen_page_ids = set()
        for source_name, expected_fields in schema.EXPECTED_FIELDS.items():
            source_config = configuration["sources"][source_name]
            records = []
            path = f"/v1/data_sources/{parse_uuid(source_config['data_source_id'])}/query"
            for page in paginated_results("POST", path):
                if not isinstance(page, dict):
                    raise ExtractionError("Query page mapping is malformed.")
                identifier = parse_uuid(page.get("id"))
                if identifier in seen_page_ids:
                    raise ExtractionError("Duplicate Notion page ID in extraction.")
                seen_page_ids.add(identifier)
                records.append(extract_page(page, source_config, expected_fields))
            result["sources"][source_name] = {
                "database_id": source_config["database_id"],
                "data_source_id": source_config["data_source_id"], "records": records,
            }
        return result
    except ExtractionError as error:
        raise error from None
    except schema.NotionRequestError as error:
        # Shared request errors have fixed safe messages, including retry exhaustion.
        raise ExtractionError("Extraction failed: " + str(error)) from None
    except Exception:
        # Do not expose raw exceptions, partial records, cursors, IDs, or values.
        raise ExtractionError("Extraction failed before completion.") from None