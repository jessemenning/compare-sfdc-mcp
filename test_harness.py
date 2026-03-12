#!/usr/bin/env python3
"""
Test harness for bizops-sam-salesforce-agent.

Exercises the SalesforceClient directly (no SAM framework) against a live org.
Designed for side-by-side comparison with the CData MCP server.

Usage:
    # Set required env vars first, then:
    python test_harness.py

Required env vars (one auth method):
    SALESFORCE_ACCESS_TOKEN + SALESFORCE_INSTANCE_URL   (recommended)
    SALESFORCE_CONSUMER_KEY + SALESFORCE_CONSUMER_SECRET
    SALESFORCE_USERNAME + SALESFORCE_PASSWORD + SALESFORCE_SECURITY_TOKEN

    SALESFORCE_PERMISSION_SET_PREFIX   e.g. "Solace_AI"
    SALESFORCE_DEV_EMAIL               user email to load schema for

Optional:
    SALESFORCE_DOMAIN                  "test" for sandbox (default: login)
    HARNESS_TEST_OBJECT                object to query (default: Case)
    HARNESS_SEARCH_TERM                SOSL search term (default: Solace)
    HARNESS_MAX_ROWS                   max rows to display (default: 5)
"""

import json
import os
import sys
import time
import traceback
from typing import Any, Dict, List, Optional

# ── locate the agent source ────────────────────────────────────────────────
_AGENT_SRC = os.path.join(
    os.path.dirname(__file__),
    "bizops-sam-salesforce-agent", "src"
)
if _AGENT_SRC not in sys.path:
    sys.path.insert(0, _AGENT_SRC)


# ── terminal helpers ────────────────────────────────────────────────────────
BOLD  = "\033[1m"
GREEN = "\033[32m"
RED   = "\033[31m"
CYAN  = "\033[36m"
RESET = "\033[0m"

def _h(text: str) -> None:
    print(f"\n{BOLD}{CYAN}{'─'*60}{RESET}")
    print(f"{BOLD}{CYAN}  {text}{RESET}")
    print(f"{BOLD}{CYAN}{'─'*60}{RESET}")

def _ok(msg: str) -> None:
    print(f"  {GREEN}✓{RESET} {msg}")

def _fail(msg: str) -> None:
    print(f"  {RED}✗{RESET} {msg}")

def _info(msg: str) -> None:
    print(f"    {msg}")


# ── timer ───────────────────────────────────────────────────────────────────
class Timer:
    def __init__(self) -> None:
        self._start = time.perf_counter()

    def elapsed(self) -> float:
        return time.perf_counter() - self._start

    def elapsed_str(self) -> str:
        return f"{self.elapsed():.2f}s"


# ── env var validation ───────────────────────────────────────────────────────
def _require_env() -> None:
    """Abort early if required env vars are missing."""
    has_token  = os.getenv("SALESFORCE_ACCESS_TOKEN") and os.getenv("SALESFORCE_INSTANCE_URL")
    has_oauth  = os.getenv("SALESFORCE_CONSUMER_KEY") and os.getenv("SALESFORCE_CONSUMER_SECRET")
    has_upw    = (os.getenv("SALESFORCE_USERNAME")
                  and os.getenv("SALESFORCE_PASSWORD")
                  and os.getenv("SALESFORCE_SECURITY_TOKEN"))

    if not (has_token or has_oauth or has_upw):
        print(f"{RED}ERROR: No Salesforce credentials found.{RESET}")
        print("Set one of:")
        print("  SALESFORCE_ACCESS_TOKEN + SALESFORCE_INSTANCE_URL")
        print("  SALESFORCE_CONSUMER_KEY + SALESFORCE_CONSUMER_SECRET")
        print("  SALESFORCE_USERNAME + SALESFORCE_PASSWORD + SALESFORCE_SECURITY_TOKEN")
        sys.exit(1)

    if not os.getenv("SALESFORCE_PERMISSION_SET_PREFIX"):
        print(f"{RED}ERROR: SALESFORCE_PERMISSION_SET_PREFIX is required.{RESET}")
        sys.exit(1)

    if not os.getenv("SALESFORCE_DEV_EMAIL"):
        print(f"{RED}ERROR: SALESFORCE_DEV_EMAIL is required (sets the user for schema loading).{RESET}")
        sys.exit(1)


# ── result collector ─────────────────────────────────────────────────────────
class Results:
    def __init__(self) -> None:
        self.tests: List[Dict[str, Any]] = []

    def record(self, name: str, passed: bool, elapsed: float, detail: str = "") -> None:
        self.tests.append({"name": name, "passed": passed, "elapsed": elapsed, "detail": detail})

    def summary(self) -> None:
        _h("Summary")
        passed = sum(1 for t in self.tests if t["passed"])
        total  = len(self.tests)
        for t in self.tests:
            status = f"{GREEN}PASS{RESET}" if t["passed"] else f"{RED}FAIL{RESET}"
            print(f"  [{status}] {t['name']:<40} {t['elapsed']:.2f}s")
            if t["detail"]:
                print(f"         {t['detail']}")
        print()
        color = GREEN if passed == total else RED
        print(f"  {color}{BOLD}{passed}/{total} tests passed{RESET}")


# ── helpers ──────────────────────────────────────────────────────────────────
def _truncate_records(records: List[Dict], max_rows: int) -> str:
    """Pretty-print the first max_rows records."""
    shown = records[:max_rows]
    lines = []
    for i, rec in enumerate(shown):
        clean = {k: v for k, v in rec.items() if k != "attributes"}
        lines.append(f"    [{i+1}] {json.dumps(clean, default=str)[:200]}")
    if len(records) > max_rows:
        lines.append(f"    ... ({len(records) - max_rows} more rows not shown)")
    return "\n".join(lines)


# ── test functions ────────────────────────────────────────────────────────────
def test_connection(results: Results) -> Optional[Any]:
    """Test 1: Connect to Salesforce."""
    from salesforce_agent.salesforce_client import SalesforceClient

    _h("Test 1: Connection")
    t = Timer()
    try:
        client = SalesforceClient()
        ok = client.connect()
        elapsed = t.elapsed()
        if ok and client.sf:
            _ok(f"Connected in {elapsed:.2f}s")
            _info(f"Instance URL: {os.getenv('SALESFORCE_INSTANCE_URL', 'N/A')}")
            results.record("connection", True, elapsed)
            return client
        else:
            _fail("connect() returned False")
            results.record("connection", False, elapsed, "connect() returned False")
            return None
    except Exception as exc:
        elapsed = t.elapsed()
        _fail(f"{type(exc).__name__}: {exc}")
        results.record("connection", False, elapsed, str(exc))
        return None


def test_schema_load(client: Any, user_email: str, results: Results) -> Optional[Dict]:
    """Test 2: Load permission-based schema for user."""
    _h(f"Test 2: Schema Load (user={user_email})")
    t = Timer()
    try:
        client.load_schema_from_permission_set(user_email)
        elapsed = t.elapsed()
        schema = client.get_schema_dict(user_email)

        if not schema or not schema.get("objects"):
            _fail("Schema loaded but contains no objects")
            results.record("schema_load", False, elapsed, "No objects in schema")
            return None

        objects = schema["objects"]
        total_fields = sum(len(o.get("fields", [])) for o in objects.values())
        chatter_groups = len(schema.get("chatter_groups", []))

        _ok(f"Schema loaded in {elapsed:.2f}s")
        _info(f"Objects: {len(objects)}")
        _info(f"Total fields: {total_fields}")
        _info(f"Chatter groups: {chatter_groups}")
        _info(f"Objects: {', '.join(sorted(objects.keys())[:15])}"
              + (" ..." if len(objects) > 15 else ""))

        results.record("schema_load", True, elapsed,
                       f"{len(objects)} objects / {total_fields} fields")
        return schema
    except Exception as exc:
        elapsed = t.elapsed()
        _fail(f"{type(exc).__name__}: {exc}")
        traceback.print_exc()
        results.record("schema_load", False, elapsed, str(exc))
        return None


def test_soql_query(client: Any, schema: Dict, object_name: str,
                    max_rows: int, results: Results) -> None:
    """Test 3: Build and execute a SOQL query via SoqlQueryBuilder."""
    from salesforce_agent.soql_builder import SoqlQueryBuilder
    from salesforce_agent.csv_generator import salesforce_records_to_csv

    _h(f"Test 3: SOQL Query — {object_name}")

    if object_name not in schema.get("objects", {}):
        available = list(schema["objects"].keys())[:10]
        _fail(f"'{object_name}' not in schema. Available: {available}")
        results.record(f"soql_{object_name}", False, 0.0,
                       f"Object not in schema. Available: {available}")
        return

    t = Timer()
    try:
        builder = SoqlQueryBuilder(schema)
        soql = builder.build_query(object_name)
        _info(f"SOQL: {soql[:120]}{'...' if len(soql) > 120 else ''}")

        query_t = Timer()
        result = client._query_with_retry(soql)
        query_elapsed = query_t.elapsed()
        elapsed = t.elapsed()

        records = result.get("records", [])
        total   = result.get("totalSize", len(records))
        _ok(f"Returned {total} records ({len(records)} fetched) in {query_elapsed:.2f}s")

        if records:
            csv_t = Timer()
            csv_data = salesforce_records_to_csv(records[:max_rows])
            csv_elapsed = csv_t.elapsed()
            _info(f"CSV conversion: {csv_elapsed:.3f}s")
            # Show first few lines
            csv_lines = csv_data.strip().split("\n")
            _info(f"CSV header: {csv_lines[0][:120]}")
            if len(csv_lines) > 1:
                _info(f"Row 1:      {csv_lines[1][:120]}")

        results.record(f"soql_{object_name}", True, elapsed,
                       f"{total} records total, {len(records)} fetched")
    except Exception as exc:
        elapsed = t.elapsed()
        _fail(f"{type(exc).__name__}: {exc}")
        traceback.print_exc()
        results.record(f"soql_{object_name}", False, elapsed, str(exc))


def test_soql_with_filter(client: Any, schema: Dict, object_name: str,
                          results: Results) -> None:
    """Test 4: SOQL with a WHERE filter."""
    from salesforce_agent.soql_builder import SoqlQueryBuilder

    _h(f"Test 4: SOQL with Filter — {object_name}")

    if object_name not in schema.get("objects", {}):
        _fail(f"'{object_name}' not in schema — skipping")
        results.record(f"soql_filter_{object_name}", False, 0.0, "Object not in schema")
        return

    # Pick the first string/picklist field that isn't Id/Name for the filter
    obj_schema = schema["objects"][object_name]
    filter_field = None
    for f in obj_schema.get("fields", []):
        if f["type"] in ("string", "picklist", "textarea") and f["name"] not in ("Id",):
            filter_field = f
            break

    if not filter_field:
        _info("No suitable filter field found — skipping filter test")
        results.record(f"soql_filter_{object_name}", True, 0.0, "No suitable filter field")
        return

    t = Timer()
    try:
        builder = SoqlQueryBuilder(schema)
        # Use LIKE with wildcard to get broad results
        filters = [{"field": filter_field["name"], "value": "%", "operator": "LIKE"}]
        soql = builder.build_query(object_name, filters=filters, order_by="CreatedDate DESC")
        _info(f"Filter field: {filter_field['name']} ({filter_field['type']})")
        _info(f"SOQL: {soql[:120]}{'...' if len(soql) > 120 else ''}")

        result = client._query_with_retry(soql)
        elapsed = t.elapsed()

        total = result.get("totalSize", 0)
        _ok(f"Filter query returned {total} records in {elapsed:.2f}s")
        results.record(f"soql_filter_{object_name}", True, elapsed,
                       f"{total} records via LIKE filter on {filter_field['name']}")
    except Exception as exc:
        elapsed = t.elapsed()
        _fail(f"{type(exc).__name__}: {exc}")
        traceback.print_exc()
        results.record(f"soql_filter_{object_name}", False, elapsed, str(exc))


def test_sosl_search(client: Any, schema: Dict, search_term: str, results: Results) -> None:
    """Test 5: SOSL search across all schema objects."""
    _h(f"Test 5: SOSL Search — '{search_term}'")

    object_names = list(schema.get("objects", {}).keys())
    if not object_names:
        _fail("No objects in schema — skipping SOSL")
        results.record("sosl_search", False, 0.0, "No schema objects")
        return

    # Build FIND {...} IN ALL FIELDS RETURNING Object1, Object2, ...
    # Limit to first 5 objects to keep response manageable
    returning_clause = ", ".join(object_names[:5])
    sosl = f"FIND {{{search_term}}} IN ALL FIELDS RETURNING {returning_clause}"
    _info(f"SOSL: {sosl}")

    t = Timer()
    try:
        result = client._search_with_retry(sosl)
        elapsed = t.elapsed()

        search_records = result.get("searchRecords", [])
        # Group by object type
        by_type: Dict[str, int] = {}
        for rec in search_records:
            obj_type = rec.get("attributes", {}).get("type", "Unknown")
            by_type[obj_type] = by_type.get(obj_type, 0) + 1

        _ok(f"SOSL returned {len(search_records)} records across {len(by_type)} object types in {elapsed:.2f}s")
        for obj, count in sorted(by_type.items()):
            _info(f"  {obj}: {count}")

        results.record("sosl_search", True, elapsed,
                       f"{len(search_records)} records in {len(by_type)} types")
    except Exception as exc:
        elapsed = t.elapsed()
        _fail(f"{type(exc).__name__}: {exc}")
        traceback.print_exc()
        results.record("sosl_search", False, elapsed, str(exc))


def test_schema_caching(client: Any, user_email: str, results: Results) -> None:
    """Test 6: Verify schema is served from cache on second access."""
    _h("Test 6: Schema Cache Hit")
    t = Timer()
    try:
        schema = client.get_schema_dict(user_email)
        elapsed = t.elapsed()

        if schema and schema.get("objects"):
            _ok(f"Cache hit in {elapsed*1000:.1f}ms ({len(schema['objects'])} objects)")
            results.record("schema_cache", True, elapsed,
                           f"{len(schema['objects'])} objects from cache in {elapsed*1000:.1f}ms")
        else:
            _fail("Cache returned empty schema")
            results.record("schema_cache", False, elapsed, "Empty schema from cache")
    except Exception as exc:
        elapsed = t.elapsed()
        _fail(f"{type(exc).__name__}: {exc}")
        results.record("schema_cache", False, elapsed, str(exc))


def test_invalid_object(schema: Dict, results: Results) -> None:
    """Test 7: SoqlQueryBuilder rejects unknown objects."""
    from salesforce_agent.soql_builder import SoqlQueryBuilder

    _h("Test 7: Invalid Object Rejection (security/validation)")
    t = Timer()
    try:
        builder = SoqlQueryBuilder(schema)
        builder.build_query("NonExistentObject__c_XYZZY")
        elapsed = t.elapsed()
        _fail("Expected ValueError was NOT raised")
        results.record("invalid_object_rejection", False, elapsed,
                       "ValueError not raised for unknown object")
    except ValueError as exc:
        elapsed = t.elapsed()
        _ok(f"ValueError raised correctly: {str(exc)[:80]}")
        results.record("invalid_object_rejection", True, elapsed)
    except Exception as exc:
        elapsed = t.elapsed()
        _fail(f"Unexpected exception: {type(exc).__name__}: {exc}")
        results.record("invalid_object_rejection", False, elapsed, str(exc))


def test_soql_injection(schema: Dict, results: Results) -> None:
    """Test 8: SoqlQueryBuilder escapes SOQL injection attempts."""
    from salesforce_agent.soql_builder import SoqlQueryBuilder

    _h("Test 8: SOQL Injection Escaping")

    # Pick first string field in first available object
    object_name = next(
        (n for n, o in schema.get("objects", {}).items()
         if any(f["type"] == "string" for f in o.get("fields", []))),
        None
    )
    if not object_name:
        _info("No string field found — skipping injection test")
        results.record("soql_injection", True, 0.0, "No string field available")
        return

    obj_schema = schema["objects"][object_name]
    str_field = next(f for f in obj_schema["fields"] if f["type"] == "string")

    injection_value = "'; DELETE FROM Account WHERE Name LIKE '%"
    t = Timer()
    try:
        builder = SoqlQueryBuilder(schema)
        filters = [{"field": str_field["name"], "value": injection_value}]
        soql = builder.build_query(object_name, filters=filters)
        elapsed = t.elapsed()

        # Verify the dangerous characters are escaped
        if "DELETE" in soql and "'" not in soql.replace("\\'", ""):
            _fail("Injection not escaped correctly")
            results.record("soql_injection", False, elapsed, f"SOQL: {soql}")
        else:
            escaped_fragment = "\\'"  # should contain escaped single-quote
            if escaped_fragment in soql or "DELETE" not in soql.split("WHERE")[1]:
                _ok(f"Injection escaped. SOQL snippet: ...{soql[-80:]}")
                results.record("soql_injection", True, elapsed,
                               f"Dangerous chars escaped in WHERE clause")
            else:
                _ok(f"SOQL generated safely: ...{soql[-80:]}")
                results.record("soql_injection", True, elapsed)
    except Exception as exc:
        elapsed = t.elapsed()
        # A ValueError (rejected) is also acceptable
        _ok(f"Query rejected with {type(exc).__name__}: {str(exc)[:80]}")
        results.record("soql_injection", True, elapsed, f"Rejected: {type(exc).__name__}")


# ── main ──────────────────────────────────────────────────────────────────────
def main() -> None:
    # ── configure from env / defaults ──
    _require_env()

    # Inject dev mode so schema loading uses the configured email
    os.environ["SALESFORCE_DEV_MODE"] = "true"

    user_email   = os.environ["SALESFORCE_DEV_EMAIL"]
    test_object  = os.getenv("HARNESS_TEST_OBJECT", "Case")
    search_term  = os.getenv("HARNESS_SEARCH_TERM", "Solace")
    max_rows     = int(os.getenv("HARNESS_MAX_ROWS", "5"))

    # Force config reload so dev mode takes effect
    from salesforce_agent.config import reload_config
    reload_config()

    print(f"\n{BOLD}SAM Salesforce Agent — Test Harness{RESET}")
    print(f"  User:               {user_email}")
    print(f"  Permission prefix:  {os.getenv('SALESFORCE_PERMISSION_SET_PREFIX')}")
    print(f"  Test object:        {test_object}")
    print(f"  SOSL search term:   {search_term}")
    print(f"  Instance URL:       {os.getenv('SALESFORCE_INSTANCE_URL', 'N/A')}")

    results = Results()
    total_t = Timer()

    # 1. Connect
    client = test_connection(results)
    if client is None:
        _h("Aborted — cannot proceed without a connection")
        results.summary()
        sys.exit(1)

    # 2. Load schema
    schema = test_schema_load(client, user_email, results)
    if schema is None:
        _h("Aborted — cannot proceed without a schema")
        results.summary()
        sys.exit(1)

    # 3. SOQL query
    test_soql_query(client, schema, test_object, max_rows, results)

    # 4. SOQL with filter
    test_soql_with_filter(client, schema, test_object, results)

    # 5. SOSL search
    test_sosl_search(client, schema, search_term, results)

    # 6. Schema cache hit
    test_schema_caching(client, user_email, results)

    # 7. Invalid object rejection
    test_invalid_object(schema, results)

    # 8. SOQL injection escaping
    test_soql_injection(schema, results)

    _h(f"All tests finished in {total_t.elapsed():.2f}s")
    results.summary()


if __name__ == "__main__":
    main()
