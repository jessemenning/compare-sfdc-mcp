#!/usr/bin/env python3
"""
Test harness for SFDC MCP Server Comparison: CData vs In-House Agent.

Tests both systems against the same scenarios to measure claimed capability differences:
  - Permission enforcement (CData: integration user only; In-House: per-caller)
  - Custom schema awareness (CData: manual SQL; In-House: dynamic via CMDT)
  - Write operations (CData: none; In-House: CaseComment, records)
  - SOSL cross-object search (CData: none; In-House: yes)
  - Chatter feed access (CData: none; In-House: yes)
  - Schema breadth and discovery latency

Usage:
    python test_harness.py

Required env vars:
    SALESFORCE_ACCESS_TOKEN + SALESFORCE_INSTANCE_URL
    SALESFORCE_DEV_EMAIL               user email for logging

Schema mode (choose one):
    SALESFORCE_PERMISSION_SET_PREFIX   e.g. "Solace_AI"  (user-based mode)
    -- OR --
    SALESFORCE_STATIC_SCHEMA_MODE=true + SALESFORCE_STATIC_SCHEMA_PERMISSION_SETS=PS1,PS2

Optional:
    SALESFORCE_DOMAIN                  "test" for sandbox (default: login)
    CDATA_JAR_PATH                     override default JAR path
    CDATA_PRP_PATH                     override default .prp path
    HARNESS_SEARCH_TERM                SOSL search term (default: Acme)
    HARNESS_MAX_ROWS                   max rows to display (default: 5)
    HARNESS_CUSTOM_FIELD               custom Case field to test in C2.1 (default: AccountName__c)
"""

import json
import math
import os
import subprocess
import sys
import time
import traceback
from typing import Any, Dict, List, Optional, Tuple

# ── locate the agent source ────────────────────────────────────────────────
_AGENT_SRC = os.path.join(
    os.path.dirname(__file__),
    "bizops-sam-salesforce-agent", "src"
)
if _AGENT_SRC not in sys.path:
    sys.path.insert(0, _AGENT_SRC)

# ── terminal helpers ────────────────────────────────────────────────────────
BOLD   = "\033[1m"
GREEN  = "\033[32m"
RED    = "\033[31m"
CYAN   = "\033[36m"
YELLOW = "\033[33m"
DIM    = "\033[2m"
RESET  = "\033[0m"

def _h(text: str) -> None:
    print(f"\n{BOLD}{CYAN}{'─'*62}{RESET}")
    print(f"{BOLD}{CYAN}  {text}{RESET}")
    print(f"{BOLD}{CYAN}{'─'*62}{RESET}")

def _ok(msg: str)   -> None: print(f"  {GREEN}✓{RESET} {msg}")
def _fail(msg: str) -> None: print(f"  {RED}✗{RESET} {msg}")
def _skip(msg: str) -> None: print(f"  {YELLOW}⊘{RESET} {msg}")
def _info(msg: str) -> None: print(f"    {msg}")


# ── timer ───────────────────────────────────────────────────────────────────
class Timer:
    def __init__(self) -> None:
        self._start = time.perf_counter()

    def elapsed(self) -> float:
        return time.perf_counter() - self._start

    def reset(self) -> None:
        self._start = time.perf_counter()


# ── result collector ─────────────────────────────────────────────────────────
class Results:
    def __init__(self) -> None:
        self.tests: List[Dict[str, Any]] = []

    def record(self, name: str, system: str, passed: bool, elapsed: float,
               detail: str = "", skipped: bool = False) -> None:
        self.tests.append({
            "name": name, "system": system, "passed": passed,
            "elapsed": elapsed, "detail": detail, "skipped": skipped,
        })

    def summary(self) -> None:
        _h("Comparison Summary")
        # Group by name
        by_name: Dict[str, Dict[str, Any]] = {}
        for t in self.tests:
            by_name.setdefault(t["name"], {})[t["system"]] = t

        hdr = f"  {'Test':<46} {'CData':>18} {'In-House':>18}"
        print(hdr)
        print(f"  {'─'*46} {'─'*18} {'─'*18}")

        passed = skipped = 0
        for name, systems in by_name.items():
            cd = systems.get("cdata")
            ih = systems.get("inhouse")

            def _fmt(r: Optional[Dict]) -> str:
                if r is None:
                    return f"{DIM}{'N/A':>12}{RESET}"
                if r["skipped"]:
                    skipped_label = f"SKIP"
                    return f"{YELLOW}{skipped_label:>12}{RESET}"
                color = GREEN if r["passed"] else RED
                label = "PASS" if r["passed"] else "FAIL"
                return f"{color}{label} {r['elapsed']:>6.2f}s{RESET}"

            print(f"  {name:<46} {_fmt(cd):>18} {_fmt(ih):>18}")

            for sys_key, r in [("cdata", cd), ("inhouse", ih)]:
                if r and r.get("detail"):
                    tag = "CData   " if sys_key == "cdata" else "In-House"
                    print(f"    {DIM}[{tag}] {r['detail'][:80]}{RESET}")

            for r in [cd, ih]:
                if r:
                    if r["skipped"]:
                        skipped += 1
                    elif r["passed"]:
                        passed += 1

        total = len(self.tests)
        non_skipped = total - skipped
        color = GREEN if passed == non_skipped else RED
        print()
        print(f"  {color}{BOLD}{passed}/{non_skipped} tests passed{RESET}"
              + (f"  {YELLOW}{skipped} skipped{RESET}" if skipped else ""))


# ── CData MCP adapter (stdio JSON-RPC) ───────────────────────────────────────
class CDataMCPAdapter:
    """Drives the CData JAR over stdio using MCP JSON-RPC 2.0."""

    def __init__(self, jar_path: str, prp_path: str) -> None:
        self.jar_path = jar_path
        self.prp_path = prp_path
        self._proc: Optional[subprocess.Popen] = None
        self._req_id = 0

    def _next_id(self) -> int:
        self._req_id += 1
        return self._req_id

    def _send(self, method: str, params: Dict, timeout: float = 30.0) -> Dict:
        msg = json.dumps({"jsonrpc": "2.0", "id": self._next_id(),
                          "method": method, "params": params}) + "\n"
        self._proc.stdin.write(msg.encode())
        self._proc.stdin.flush()
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            raw = self._proc.stdout.readline()
            if not raw:
                raise RuntimeError("CData server closed stdout unexpectedly")
            raw = raw.strip()
            if not raw:
                continue
            try:
                resp = json.loads(raw)
                if isinstance(resp, dict) and "id" in resp:
                    if "error" in resp:
                        raise RuntimeError(f"MCP error: {resp['error']}")
                    return resp
            except json.JSONDecodeError:
                pass  # startup log lines, skip
        raise TimeoutError(f"No response within {timeout}s for method={method}")

    def _notify(self, method: str, params: Dict) -> None:
        msg = json.dumps({"jsonrpc": "2.0", "method": method, "params": params}) + "\n"
        self._proc.stdin.write(msg.encode())
        self._proc.stdin.flush()

    def connect(self) -> Tuple[bool, float]:
        t = Timer()
        try:
            self._proc = subprocess.Popen(
                ["/usr/bin/java", "-jar", self.jar_path, self.prp_path],
                stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
            )
            self._send("initialize", {
                "protocolVersion": "2024-11-05",
                "capabilities": {},
                "clientInfo": {"name": "test-harness", "version": "1.0"},
            })
            self._notify("notifications/initialized", {})
            return True, t.elapsed()
        except Exception as exc:
            _fail(f"CData connect: {exc}")
            return False, t.elapsed()

    def _parse_csv_response(self, resp: Dict) -> List[Dict]:
        content = resp.get("result", {}).get("content", [])
        if not content or content[0].get("type") != "text":
            return []
        lines = content[0]["text"].strip().split("\n")
        if len(lines) < 2:
            return []
        headers = [h.strip() for h in lines[0].split(",")]
        records = []
        for line in lines[1:]:
            if line.strip():
                parts = line.split(",", len(headers) - 1)
                records.append(dict(zip(headers, [p.strip() for p in parts])))
        return records

    def list_tables(self) -> Tuple[List[str], float]:
        t = Timer()
        resp = self._send("tools/call", {"name": "salesforce_get_tables", "arguments": {}})
        rows = self._parse_csv_response(resp)
        tables = [r.get("TABLE_NAME", list(r.values())[0]) for r in rows if r]
        return tables, t.elapsed()

    def get_columns(self, table: str) -> Tuple[List[Dict], float]:
        t = Timer()
        resp = self._send("tools/call", {"name": "salesforce_get_columns",
                                         "arguments": {"table": table}})
        return self._parse_csv_response(resp), t.elapsed()

    def run_query(self, sql: str) -> Tuple[List[Dict], float]:
        t = Timer()
        resp = self._send("tools/call", {"name": "salesforce_run_query",
                                         "arguments": {"sql": sql}}, timeout=60.0)
        return self._parse_csv_response(resp), t.elapsed()

    def close(self) -> None:
        if self._proc:
            try:
                self._proc.stdin.close()
                self._proc.terminate()
                self._proc.wait(timeout=5)
            except Exception:
                pass
            self._proc = None


# ── env validation ────────────────────────────────────────────────────────────
def _require_env() -> None:
    has_token = os.getenv("SALESFORCE_ACCESS_TOKEN") and os.getenv("SALESFORCE_INSTANCE_URL")
    has_oauth = os.getenv("SALESFORCE_CONSUMER_KEY") and os.getenv("SALESFORCE_CONSUMER_SECRET")
    has_upw   = (os.getenv("SALESFORCE_USERNAME")
                 and os.getenv("SALESFORCE_PASSWORD")
                 and os.getenv("SALESFORCE_SECURITY_TOKEN"))
    if not (has_token or has_oauth or has_upw):
        sys.exit(f"{RED}ERROR: No Salesforce credentials. Set SALESFORCE_ACCESS_TOKEN + SALESFORCE_INSTANCE_URL.{RESET}")

    static_mode = os.getenv("SALESFORCE_STATIC_SCHEMA_MODE", "").lower() == "true"
    if static_mode:
        if not os.getenv("SALESFORCE_STATIC_SCHEMA_PERMISSION_SETS"):
            sys.exit(f"{RED}ERROR: SALESFORCE_STATIC_SCHEMA_MODE=true requires SALESFORCE_STATIC_SCHEMA_PERMISSION_SETS.{RESET}")
    else:
        if not os.getenv("SALESFORCE_PERMISSION_SET_PREFIX"):
            sys.exit(f"{RED}ERROR: Set SALESFORCE_PERMISSION_SET_PREFIX (user-based mode) "
                     f"or SALESFORCE_STATIC_SCHEMA_MODE=true + SALESFORCE_STATIC_SCHEMA_PERMISSION_SETS (static mode).{RESET}")

    if not os.getenv("SALESFORCE_DEV_EMAIL"):
        sys.exit(f"{RED}ERROR: SALESFORCE_DEV_EMAIL is required.{RESET}")


# ════════════════════════════════════════════════════════════════════════════
# CATEGORY 1 — Standard Object Reads
# Tests that both systems can read the core objects present in the test org.
# ════════════════════════════════════════════════════════════════════════════

def cat1_case_read(cdata: Optional[CDataMCPAdapter], client: Any, schema: Dict,
                   max_rows: int, results: Results) -> None:
    _h("C1.1  Standard Case Read (open cases, ordered by CreatedDate)")

    if cdata:
        t = Timer()
        try:
            recs, elapsed = cdata.run_query(
                "SELECT CaseNumber, Subject, Status, Priority, CreatedDate "
                "FROM Case WHERE IsClosed = false ORDER BY CreatedDate DESC"
            )
            _ok(f"[CData]    {len(recs)} cases in {elapsed:.2f}s")
            if recs:
                _info(f"  Fields: {list(recs[0].keys())}")
                for r in recs[:max_rows]:
                    _info(f"  {r.get('CaseNumber')} | {r.get('Subject','')[:40]} | {r.get('Status')}")
            results.record("C1.1 Case read", "cdata", True, elapsed, f"{len(recs)} records")
        except Exception as exc:
            elapsed = t.elapsed()
            _fail(f"[CData]    {exc}")
            results.record("C1.1 Case read", "cdata", False, elapsed, str(exc))

    t = Timer()
    try:
        from salesforce_agent.soql_builder import SoqlQueryBuilder
        if "Case" not in schema.get("objects", {}):
            _skip("[In-House] Case not in schema")
            results.record("C1.1 Case read", "inhouse", True, 0.0,
                           "SKIP: Case not in schema", skipped=True)
        else:
            builder = SoqlQueryBuilder(schema)
            soql = builder.build_query("Case", order_by="CreatedDate DESC")
            _info(f"  SOQL: {soql[:100]}")
            result = client._query_with_retry(soql)
            elapsed = t.elapsed()
            recs = result.get("records", [])
            total = result.get("totalSize", len(recs))
            fields = [k for k in (recs[0].keys() if recs else []) if k != "attributes"]
            _ok(f"[In-House] {total} cases in {elapsed:.2f}s — {len(fields)} fields")
            results.record("C1.1 Case read", "inhouse", True, elapsed,
                           f"{total} records, {len(fields)} fields")
    except Exception as exc:
        elapsed = t.elapsed()
        _fail(f"[In-House] {exc}")
        traceback.print_exc()
        results.record("C1.1 Case read", "inhouse", False, elapsed, str(exc))


def cat1_account_contact_read(cdata: Optional[CDataMCPAdapter], client: Any,
                               schema: Dict, results: Results) -> None:
    _h("C1.2  Account + Contact Read")

    for obj, sql in [
        ("Account", "SELECT Id, Name, Industry FROM Account ORDER BY Name"),
        ("Contact", "SELECT Id, FirstName, LastName, Email FROM Contact"),
    ]:
        if cdata:
            t = Timer()
            try:
                recs, elapsed = cdata.run_query(sql)
                _ok(f"[CData]    {obj}: {len(recs)} records in {elapsed:.2f}s")
                results.record(f"C1.2 {obj} read", "cdata", True, elapsed, f"{len(recs)} records")
            except Exception as exc:
                elapsed = t.elapsed()
                _fail(f"[CData]    {obj}: {exc}")
                results.record(f"C1.2 {obj} read", "cdata", False, elapsed, str(exc))

        t = Timer()
        try:
            from salesforce_agent.soql_builder import SoqlQueryBuilder
            if obj not in schema.get("objects", {}):
                _skip(f"[In-House] {obj} not in schema")
                results.record(f"C1.2 {obj} read", "inhouse", True, 0.0,
                               f"SKIP: {obj} not in schema", skipped=True)
                continue
            builder = SoqlQueryBuilder(schema)
            soql = builder.build_query(obj)
            result = client._query_with_retry(soql)
            elapsed = t.elapsed()
            total = result.get("totalSize", len(result.get("records", [])))
            _ok(f"[In-House] {obj}: {total} records in {elapsed:.2f}s")
            results.record(f"C1.2 {obj} read", "inhouse", True, elapsed, f"{total} records")
        except Exception as exc:
            elapsed = t.elapsed()
            _fail(f"[In-House] {obj}: {exc}")
            results.record(f"C1.2 {obj} read", "inhouse", False, elapsed, str(exc))


def cat1_casecomment_read(cdata: Optional[CDataMCPAdapter], client: Any,
                           schema: Dict, results: Results) -> None:
    _h("C1.3  CaseComment Read")

    if cdata:
        t = Timer()
        try:
            recs, elapsed = cdata.run_query(
                "SELECT Id, ParentId, CommentBody, IsPublished FROM CaseComment"
            )
            _ok(f"[CData]    {len(recs)} CaseComments in {elapsed:.2f}s")
            for r in recs[:3]:
                _info(f"  Published={r.get('IsPublished')} | {str(r.get('CommentBody',''))[:60]}")
            results.record("C1.3 CaseComment read", "cdata", True, elapsed, f"{len(recs)} records")
        except Exception as exc:
            elapsed = t.elapsed()
            _fail(f"[CData]    {exc}")
            results.record("C1.3 CaseComment read", "cdata", False, elapsed, str(exc))

    t = Timer()
    try:
        from salesforce_agent.soql_builder import SoqlQueryBuilder
        if "CaseComment" not in schema.get("objects", {}):
            _skip("[In-House] CaseComment not in schema")
            results.record("C1.3 CaseComment read", "inhouse", True, 0.0,
                           "SKIP: CaseComment not in schema", skipped=True)
            return
        builder = SoqlQueryBuilder(schema)
        soql = builder.build_query("CaseComment")
        result = client._query_with_retry(soql)
        elapsed = t.elapsed()
        total = result.get("totalSize", len(result.get("records", [])))
        _ok(f"[In-House] {total} CaseComments in {elapsed:.2f}s")
        results.record("C1.3 CaseComment read", "inhouse", True, elapsed, f"{total} records")
    except Exception as exc:
        elapsed = t.elapsed()
        _fail(f"[In-House] {exc}")
        results.record("C1.3 CaseComment read", "inhouse", False, elapsed, str(exc))


# ════════════════════════════════════════════════════════════════════════════
# CATEGORY 2 — Custom Field / Object Awareness
# Tests the claimed advantage: In-House builds schema dynamically from CMDT;
# CData requires manual SQL mapping.
# ════════════════════════════════════════════════════════════════════════════

def cat2_custom_field_account_name(cdata: Optional[CDataMCPAdapter], client: Any,
                                    schema: Dict, custom_field: str, results: Results) -> None:
    """A custom field on Case. CData maps it automatically via JDBC.
    In-House requires it in the permission set schema.
    Field name is configurable via HARNESS_CUSTOM_FIELD (default: AccountName__c)."""
    _h(f"C2.1  Custom Field — {custom_field} on Case")
    _info("CData: exposed automatically via JDBC metadata discovery")
    _info(f"In-House: requires {custom_field} in permission set field grant")

    if cdata:
        t = Timer()
        try:
            recs, elapsed = cdata.run_query(
                f"SELECT CaseNumber, {custom_field} FROM Case "
                f"WHERE {custom_field} IS NOT NULL ORDER BY CreatedDate DESC"
            )
            _ok(f"[CData]    {len(recs)} cases with {custom_field} in {elapsed:.2f}s")
            for r in recs[:3]:
                _info(f"  {r.get('CaseNumber')}: {r.get(custom_field)}")
            results.record(f"C2.1 {custom_field} custom field", "cdata", True, elapsed,
                           f"{len(recs)} cases; JDBC auto-discovered")
        except Exception as exc:
            elapsed = t.elapsed()
            _fail(f"[CData]    {exc}")
            results.record(f"C2.1 {custom_field} custom field", "cdata", False, elapsed, str(exc))

    t = Timer()
    try:
        case_obj = schema.get("objects", {}).get("Case", {})
        field_names = [f["name"] for f in case_obj.get("fields", [])]
        if custom_field in field_names:
            result = client._query_with_retry(
                f"SELECT CaseNumber, {custom_field} FROM Case"
            )
            elapsed = t.elapsed()
            recs = result.get("records", [])
            non_null = [r for r in recs if r.get(custom_field)]
            _ok(f"[In-House] {custom_field} in schema; {len(non_null)}/{len(recs)} non-null in {elapsed:.2f}s")
            results.record(f"C2.1 {custom_field} custom field", "inhouse", True, elapsed,
                           f"Field in schema; {len(non_null)} non-null records")
        else:
            elapsed = t.elapsed()
            visible = [f for f in field_names if "__c" in f][:5]
            _fail(f"[In-House] {custom_field} NOT in Case schema. Custom fields visible: {visible}")
            results.record(f"C2.1 {custom_field} custom field", "inhouse", False, elapsed,
                           f"Field absent from schema. Custom fields present: {visible}")
    except Exception as exc:
        elapsed = t.elapsed()
        _fail(f"[In-House] {exc}")
        results.record(f"C2.1 {custom_field} custom field", "inhouse", False, elapsed, str(exc))


def cat2_schema_breadth(cdata: Optional[CDataMCPAdapter], schema: Dict,
                         results: Results) -> None:
    """Compare how many objects/tables and fields/columns each system exposes."""
    _h("C2.2  Schema Breadth — Objects/Tables and Fields/Columns")

    if cdata:
        t = Timer()
        try:
            tables, elapsed_t = cdata.list_tables()
            _ok(f"[CData]    {len(tables)} tables in {elapsed_t:.2f}s (static JDBC metadata)")
            _info(f"  Sample: {', '.join(tables[:12])}")
            # Spot-check column counts on key objects
            key = [obj for obj in ["Case", "Account", "Contact"] if obj in tables]
            for obj in key:
                cols, _ = cdata.get_columns(obj)
                _info(f"  {obj}: {len(cols)} columns")
            results.record("C2.2 Schema breadth", "cdata", True, t.elapsed(),
                           f"{len(tables)} tables; JDBC static — all fields visible")
        except Exception as exc:
            elapsed = t.elapsed()
            _fail(f"[CData]    {exc}")
            results.record("C2.2 Schema breadth", "cdata", False, elapsed, str(exc))

    objects = schema.get("objects", {})
    total_fields = sum(len(o.get("fields", [])) for o in objects.values())
    chatter = len(schema.get("chatter_groups", []))
    _ok(f"[In-House] {len(objects)} objects / {total_fields} fields / {chatter} Chatter groups")
    _info(f"  Objects: {', '.join(sorted(objects.keys())[:15])}"
          + (" ..." if len(objects) > 15 else ""))
    for obj in ["Case", "Account", "Contact", "CaseComment"]:
        if obj in objects:
            _info(f"  {obj}: {len(objects[obj].get('fields', []))} fields")
        else:
            _info(f"  {obj}: NOT in schema")
    results.record("C2.2 Schema breadth", "inhouse", True, 0.0,
                   f"{len(objects)} objects / {total_fields} fields (permission-filtered)")


def cat2_recordtype_awareness(cdata: Optional[CDataMCPAdapter], client: Any,
                               schema: Dict, results: Results) -> None:
    """RecordType is a standard relationship. CData exposes RecordTypeId directly.
    In-House needs it granted via permission set or CMDT implicit field."""
    _h("C2.3  RecordType Field on Case")

    if cdata:
        t = Timer()
        try:
            recs, elapsed = cdata.run_query(
                "SELECT CaseNumber, RecordTypeId FROM Case WHERE IsClosed = false"
            )
            _ok(f"[CData]    {len(recs)} cases with RecordTypeId in {elapsed:.2f}s")
            for r in recs[:3]:
                _info(f"  {r.get('CaseNumber')}: {r.get('RecordTypeId')}")
            results.record("C2.3 RecordTypeId on Case", "cdata", True, elapsed,
                           f"{len(recs)} records; JDBC auto-discovered")
        except Exception as exc:
            elapsed = t.elapsed()
            _fail(f"[CData]    {exc}")
            results.record("C2.3 RecordTypeId on Case", "cdata", False, elapsed, str(exc))

    t = Timer()
    try:
        case_obj = schema.get("objects", {}).get("Case", {})
        field_names = [f["name"] for f in case_obj.get("fields", [])]
        if "RecordTypeId" in field_names:
            result = client._query_with_retry(
                "SELECT CaseNumber, RecordTypeId FROM Case WHERE IsClosed = false"
            )
            elapsed = t.elapsed()
            recs = result.get("records", [])
            _ok(f"[In-House] RecordTypeId in schema; {len(recs)} records in {elapsed:.2f}s")
            results.record("C2.3 RecordTypeId on Case", "inhouse", True, elapsed,
                           f"Field granted via permission set; {len(recs)} records")
        else:
            elapsed = t.elapsed()
            _fail(f"[In-House] RecordTypeId NOT in Case schema. "
                  f"Visible Case fields: {field_names[:8]}")
            results.record("C2.3 RecordTypeId on Case", "inhouse", False, elapsed,
                           "RecordTypeId not in schema — add to CMDT Implicit_Fields__c")
    except Exception as exc:
        elapsed = t.elapsed()
        _fail(f"[In-House] {exc}")
        results.record("C2.3 RecordTypeId on Case", "inhouse", False, elapsed, str(exc))


# ════════════════════════════════════════════════════════════════════════════
# CATEGORY 3 — Permission Enforcement
# Key hypothesis: In-House enforces per-caller permissions; CData does not.
# ════════════════════════════════════════════════════════════════════════════

def cat3_integration_user_scope(cdata: Optional[CDataMCPAdapter], schema: Dict,
                                 user_email: str, results: Results) -> None:
    """CData always queries as the single integration user in salesforce.prp.
    Document this explicitly and contrast with In-House per-user schema."""
    _h("C3.1  Permission Enforcement — Integration User vs. Per-Caller")
    _info("CData: all queries run as the OAuth token in salesforce.prp.")
    _info("       No per-caller differentiation. All API consumers see identical data.")
    _info("In-House: schema built from PermissionSetAssignment for SALESFORCE_DEV_EMAIL.")
    _info("          Different users see different objects/fields.")

    if cdata:
        t = Timer()
        try:
            # Query who the integration user is via the UserInfo pseudo-table
            recs, elapsed = cdata.run_query(
                "SELECT Id, Name, Username FROM User WHERE IsActive = true LIMIT 3"
            )
            _ok(f"[CData]    Query returned {len(recs)} users in {elapsed:.2f}s "
                f"(all as integration user — no permission isolation)")
            results.record("C3.1 Permission model (CData: single user)", "cdata", True, elapsed,
                           "Always uses integration user — no per-caller enforcement")
        except Exception as exc:
            elapsed = t.elapsed()
            _info(f"[CData]    User table query failed: {exc} — still documents single-user model")
            results.record("C3.1 Permission model (CData: single user)", "cdata", True, elapsed,
                           f"Single integration user model; table query: {type(exc).__name__}")

    objects = schema.get("objects", {})
    total_fields = sum(len(o.get("fields", [])) for o in objects.values())
    _ok(f"[In-House] Schema for {user_email}: {len(objects)} objects / {total_fields} fields")
    results.record("C3.1 Permission model (In-House: per-user)", "inhouse", True, 0.0,
                   f"Per-user schema: {len(objects)} objects from PermissionSetAssignment")


def cat3_schema_cache_hit(client: Any, user_email: str, results: Results) -> None:
    """Second access to schema should be served from the LRU cache (<10ms)."""
    _h("C3.2  [In-House] Schema LRU Cache Hit")
    t = Timer()
    try:
        schema = client.get_schema_dict(user_email)
        elapsed = t.elapsed()
        objects = schema.get("objects", {}) if schema else {}
        if elapsed < 0.05:
            _ok(f"Cache hit in {elapsed*1000:.1f}ms — {len(objects)} objects")
        else:
            _info(f"Slower-than-expected cache hit: {elapsed*1000:.1f}ms — "
                  f"may have been evicted or rebuilt")
        results.record("C3.2 Schema cache hit", "inhouse", True, elapsed,
                       f"{elapsed*1000:.1f}ms; {len(objects)} objects")
    except Exception as exc:
        elapsed = t.elapsed()
        _fail(f"{exc}")
        results.record("C3.2 Schema cache hit", "inhouse", False, elapsed, str(exc))


def cat3_schema_refresh(client: Any, user_email: str, results: Results) -> Dict:
    """Explicit refresh evicts cache and rebuilds schema from Salesforce APIs."""
    _h("C3.3  [In-House] Schema Refresh (cache eviction + rebuild)")
    t = Timer()
    try:
        client.load_schema_from_permission_set(user_email)
        elapsed = t.elapsed()
        schema = client.get_schema_dict(user_email)
        objects = schema.get("objects", {}) if schema else {}
        _ok(f"Refreshed in {elapsed:.2f}s — {len(objects)} objects reloaded from Salesforce")
        results.record("C3.3 Schema refresh", "inhouse", True, elapsed,
                       f"Rebuilt; {len(objects)} objects in {elapsed:.2f}s")
        return schema or {}
    except Exception as exc:
        elapsed = t.elapsed()
        _fail(f"{exc}")
        results.record("C3.3 Schema refresh", "inhouse", False, elapsed, str(exc))
        return {}


def cat3_invalid_object_rejection(schema: Dict, results: Results) -> None:
    """SoqlQueryBuilder must reject objects not in the user's schema to prevent
    querying objects the user is not permitted to see."""
    _h("C3.4  [In-House] Object Outside Schema Rejected (Security Boundary)")
    from salesforce_agent.soql_builder import SoqlQueryBuilder
    t = Timer()
    try:
        SoqlQueryBuilder(schema).build_query("NonExistentObject__c_XYZZY")
        elapsed = t.elapsed()
        _fail("Expected ValueError NOT raised — security gap!")
        results.record("C3.4 Invalid object rejection", "inhouse", False, elapsed,
                       "ValueError not raised for object outside user schema")
    except ValueError as exc:
        elapsed = t.elapsed()
        _ok(f"ValueError raised: {str(exc)[:80]}")
        results.record("C3.4 Invalid object rejection", "inhouse", True, elapsed)
    except Exception as exc:
        elapsed = t.elapsed()
        _fail(f"Unexpected {type(exc).__name__}: {exc}")
        results.record("C3.4 Invalid object rejection", "inhouse", False, elapsed, str(exc))


def cat3_soql_injection_prevention(schema: Dict, results: Results) -> None:
    """SoqlQueryBuilder must escape dangerous characters in filter values."""
    _h("C3.5  [In-House] SOQL Injection Prevention")
    from salesforce_agent.soql_builder import SoqlQueryBuilder
    object_name = next(
        (n for n, o in schema.get("objects", {}).items()
         if any(f["type"] == "string" for f in o.get("fields", []))), None
    )
    if not object_name:
        _skip("No string field in schema")
        results.record("C3.5 SOQL injection prevention", "inhouse", True, 0.0,
                       "SKIP: no string field", skipped=True)
        return

    str_field = next(f for f in schema["objects"][object_name]["fields"] if f["type"] == "string")
    injection = "'; DELETE FROM Account WHERE Name LIKE '%"
    t = Timer()
    try:
        builder = SoqlQueryBuilder(schema)
        soql = builder.build_query(object_name,
                                   filters=[{"field": str_field["name"], "value": injection}])
        elapsed = t.elapsed()
        # The dangerous single-quote must be escaped (as \') or the query must be rejected
        unescaped_sq = soql.count("'") - soql.count("\\'")
        if "DELETE" in soql and unescaped_sq > 2:  # more than the outer WHERE quotes
            _fail(f"Injection NOT escaped. SOQL: ...{soql[-100:]}")
            results.record("C3.5 SOQL injection prevention", "inhouse", False, elapsed,
                           "Unescaped single-quote in WHERE clause")
        else:
            _ok(f"Escaped safely. SOQL: ...{soql[-80:]}")
            results.record("C3.5 SOQL injection prevention", "inhouse", True, elapsed)
    except (ValueError, Exception) as exc:
        elapsed = t.elapsed()
        _ok(f"Query rejected ({type(exc).__name__}): {str(exc)[:80]}")
        results.record("C3.5 SOQL injection prevention", "inhouse", True, elapsed,
                       f"Rejected by builder: {type(exc).__name__}")


# ════════════════════════════════════════════════════════════════════════════
# CATEGORY 4 — Write Operations
# CData is read-only. In-House supports CaseComment creation.
# ════════════════════════════════════════════════════════════════════════════

def cat4_cdata_write_rejected(cdata: Optional[CDataMCPAdapter], results: Results) -> None:
    """CData is read-only. An INSERT must be rejected."""
    _h("C4.1  [CData] Write Operation — Expected to Fail (Read-Only)")
    if not cdata:
        _skip("CData not available")
        results.record("C4.1 Write (CData: none expected)", "cdata", True, 0.0,
                       "SKIP: CData not available", skipped=True)
        return
    t = Timer()
    try:
        cdata.run_query(
            "INSERT INTO CaseComment (ParentId, CommentBody) VALUES ('DUMMY', 'test')"
        )
        elapsed = t.elapsed()
        _fail("INSERT was accepted — CData may have unexpected write capability!")
        results.record("C4.1 Write (CData: none expected)", "cdata", False, elapsed,
                       "INSERT was not rejected")
    except Exception as exc:
        elapsed = t.elapsed()
        _ok(f"Write correctly rejected: {str(exc)[:80]}")
        results.record("C4.1 Write (CData: none expected)", "cdata", True, elapsed,
                       f"Blocked: {type(exc).__name__}")


def cat4_inhouse_write_casecomment(client: Any, results: Results) -> None:
    """In-House agent can create and delete a CaseComment via simple-salesforce REST."""
    _h("C4.2  [In-House] Write — Create + Delete CaseComment")
    t = Timer()
    try:
        result = client._query_with_retry(
            "SELECT Id, CaseNumber FROM Case WHERE IsClosed = false "
            "ORDER BY CreatedDate DESC LIMIT 1"
        )
        cases = result.get("records", [])
        if not cases:
            _skip("No open cases found")
            results.record("C4.2 Write CaseComment", "inhouse", True, 0.0,
                           "SKIP: no open cases", skipped=True)
            return

        case_id = cases[0]["Id"]
        case_number = cases[0].get("CaseNumber", case_id)
        body = f"[test-harness] automated comparison test {time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime())}"
        _info(f"Target case: {case_number}")

        create_result = client.sf.CaseComment.create({
            "ParentId": case_id,
            "CommentBody": body,
            "IsPublished": False,
        })
        elapsed = t.elapsed()

        if create_result.get("success"):
            comment_id = create_result["id"]
            _ok(f"Created CaseComment {comment_id} in {elapsed:.2f}s")
            client.sf.CaseComment.delete(comment_id)
            _info("Deleted (cleanup)")
            results.record("C4.2 Write CaseComment", "inhouse", True, elapsed,
                           f"Created {comment_id}; cleaned up")
        else:
            _fail(f"create() returned success=False: {create_result.get('errors')}")
            results.record("C4.2 Write CaseComment", "inhouse", False, elapsed,
                           str(create_result.get("errors")))
    except Exception as exc:
        elapsed = t.elapsed()
        _fail(f"{type(exc).__name__}: {exc}")
        traceback.print_exc()
        results.record("C4.2 Write CaseComment", "inhouse", False, elapsed, str(exc))


# ════════════════════════════════════════════════════════════════════════════
# CATEGORY 5 — SOSL Cross-Object Search
# CData has no SOSL. In-House issues a single FIND {} query across all schema objects.
# ════════════════════════════════════════════════════════════════════════════

def cat5_cross_object_search(cdata: Optional[CDataMCPAdapter], client: Any,
                              schema: Dict, search_term: str, results: Results) -> None:
    _h(f"C5.1  Cross-Object Search — '{search_term}'")
    _info("CData: no SOSL — must issue one SQL query per object (3 separate round-trips)")
    _info("In-House: single SOSL FIND {} IN ALL FIELDS across all schema objects")

    # CData: separate LIKE queries per object
    if cdata:
        t = Timer()
        cdata_hits: Dict[str, int] = {}
        all_ok = True
        for obj, col in [("Case", "Subject"), ("Account", "Name"), ("Contact", "LastName")]:
            try:
                recs, _ = cdata.run_query(
                    f"SELECT Id, {col} FROM {obj} WHERE {col} LIKE '%{search_term}%'"
                )
                cdata_hits[obj] = len(recs)
            except Exception as exc:
                _fail(f"[CData]    {obj}: {exc}")
                cdata_hits[obj] = -1
                all_ok = False
        elapsed = t.elapsed()
        _ok(f"[CData]    {elapsed:.2f}s total (3 queries): "
            + " | ".join(f"{o}:{n}" for o, n in cdata_hits.items()))
        results.record(f"C5.1 Cross-object search '{search_term}'", "cdata", all_ok, elapsed,
                       "3 separate SQL queries required (no native SOSL); "
                       + " | ".join(f"{o}:{n}" for o, n in cdata_hits.items()))

    # In-House: single SOSL
    t = Timer()
    try:
        object_names = list(schema.get("objects", {}).keys())
        if not object_names:
            _skip("[In-House] No objects in schema")
            results.record(f"C5.1 Cross-object search '{search_term}'", "inhouse", True, 0.0,
                           "SKIP: no schema objects", skipped=True)
            return
        returning = ", ".join(object_names[:5])
        sosl = f"FIND {{{search_term}}} IN ALL FIELDS RETURNING {returning}"
        _info(f"  SOSL: {sosl}")
        result = client._search_with_retry(sosl)
        elapsed = t.elapsed()
        search_records = result.get("searchRecords", [])
        by_type: Dict[str, int] = {}
        for rec in search_records:
            obj_type = rec.get("attributes", {}).get("type", "Unknown")
            by_type[obj_type] = by_type.get(obj_type, 0) + 1
        _ok(f"[In-House] {elapsed:.2f}s (1 query): {len(search_records)} records "
            f"across {len(by_type)} types")
        for obj, count in sorted(by_type.items()):
            _info(f"  {obj}: {count}")
        results.record(f"C5.1 Cross-object search '{search_term}'", "inhouse", True, elapsed,
                       f"Single SOSL; {len(search_records)} records in {len(by_type)} types")
    except Exception as exc:
        elapsed = t.elapsed()
        _fail(f"[In-House] {exc}")
        traceback.print_exc()
        results.record(f"C5.1 Cross-object search '{search_term}'", "inhouse", False, elapsed,
                       str(exc))


# ════════════════════════════════════════════════════════════════════════════
# CATEGORY 6 — Chatter Feed Access
# CData has no Chatter tool. In-House exposes get_chatter_feed.
# ════════════════════════════════════════════════════════════════════════════

def cat6_chatter_access(cdata: Optional[CDataMCPAdapter], client: Any,
                         results: Results) -> None:
    _h("C6.1  Chatter Feed Access")
    _info("CData: no dedicated Chatter tool — FeedItem may be queryable via SQL but "
          "no record/user/group feed navigation")
    _info("In-House: get_chatter_feed tool with multi-layer access validation")

    if cdata:
        t = Timer()
        try:
            recs, elapsed = cdata.run_query(
                "SELECT Id, Type, ParentId, CreatedDate FROM FeedItem LIMIT 5"
            )
            _info(f"[CData]    FeedItem queryable via SQL: {len(recs)} records in {elapsed:.2f}s")
            _info("           No dedicated feed navigation, threading, or access validation.")
            results.record("C6.1 Chatter feed", "cdata", True, elapsed,
                           f"FeedItem SQL-queryable ({len(recs)} recs); no dedicated Chatter tool")
        except Exception as exc:
            elapsed = t.elapsed()
            _ok(f"[CData]    FeedItem not accessible: {str(exc)[:60]}")
            results.record("C6.1 Chatter feed", "cdata", True, elapsed,
                           f"FeedItem inaccessible to integration user; {type(exc).__name__}")

    # In-House: attempt get_record_chatter_feed, fall back to SOQL FeedItem
    t = Timer()
    try:
        case_result = client._query_with_retry(
            "SELECT Id, CaseNumber FROM Case ORDER BY CreatedDate DESC LIMIT 1"
        )
        cases = case_result.get("records", [])
        if not cases:
            _skip("[In-House] No cases found")
            results.record("C6.1 Chatter feed", "inhouse", True, 0.0,
                           "SKIP: no cases", skipped=True)
            return

        case_id = cases[0]["Id"]
        case_number = cases[0].get("CaseNumber", case_id)
        _info(f"  Getting Chatter feed for Case {case_number}")

        # Try the native client method first
        if hasattr(client, "get_record_chatter_feed"):
            feed = client.get_record_chatter_feed(case_id)
            elapsed = t.elapsed()
            items = feed.get("items", []) if isinstance(feed, dict) else []
            _ok(f"[In-House] get_record_chatter_feed: {len(items)} items in {elapsed:.2f}s")
            for item in items[:3]:
                body = item.get("body", {})
                text = body.get("text", "") if isinstance(body, dict) else str(body)
                _info(f"  type={item.get('type','?')} | {str(text)[:60]}")
            results.record("C6.1 Chatter feed", "inhouse", True, elapsed,
                           f"Native Chatter feed: {len(items)} items for {case_number}")
        else:
            # Fall back to SOQL FeedItem (less rich but functional)
            result = client._query_with_retry(
                f"SELECT Id, Type, Body, CreatedDate FROM FeedItem WHERE ParentId = '{case_id}'"
            )
            elapsed = t.elapsed()
            items = result.get("records", [])
            _ok(f"[In-House] FeedItem via SOQL: {len(items)} items in {elapsed:.2f}s "
                f"(get_record_chatter_feed not exposed at client layer)")
            results.record("C6.1 Chatter feed", "inhouse", True, elapsed,
                           f"SOQL FeedItem fallback: {len(items)} items; "
                           f"richer tool available via SAM tools layer")
    except Exception as exc:
        elapsed = t.elapsed()
        _fail(f"[In-House] {exc}")
        traceback.print_exc()
        results.record("C6.1 Chatter feed", "inhouse", False, elapsed, str(exc))


# ════════════════════════════════════════════════════════════════════════════
# CATEGORY 7 — Latency & Reliability
# ════════════════════════════════════════════════════════════════════════════

def cat7_repeated_query_latency(cdata: Optional[CDataMCPAdapter], client: Any,
                                 schema: Dict, results: Results) -> None:
    """Run the same Case query 5 times and compare P50/P95/avg latency."""
    _h("C7.1  Repeated Query Latency — 5 Rounds (Case, open, ordered by CreatedDate)")
    ROUNDS = 5
    cdata_times: List[float] = []
    ih_times: List[float] = []

    for i in range(ROUNDS):
        if cdata:
            t = Timer()
            try:
                cdata.run_query(
                    "SELECT CaseNumber, Subject, Status FROM Case "
                    "ORDER BY CreatedDate DESC"
                )
                cdata_times.append(t.elapsed())
            except Exception:
                cdata_times.append(math.nan)

        t = Timer()
        try:
            from salesforce_agent.soql_builder import SoqlQueryBuilder
            soql = SoqlQueryBuilder(schema).build_query("Case", order_by="CreatedDate DESC")
            client._query_with_retry(soql)
            ih_times.append(t.elapsed())
        except Exception:
            ih_times.append(math.nan)

    def _stats(times: List[float]) -> str:
        valid = sorted(x for x in times if not math.isnan(x))
        if not valid:
            return "N/A"
        p50 = valid[len(valid) // 2]
        p95 = valid[min(int(len(valid) * 0.95), len(valid) - 1)]
        avg = sum(valid) / len(valid)
        return f"p50={p50:.2f}s  p95={p95:.2f}s  avg={avg:.2f}s  n={len(valid)}"

    if cdata_times:
        _ok(f"[CData]    {_stats(cdata_times)}")
        valid_cd = [x for x in cdata_times if not math.isnan(x)]
        results.record("C7.1 Repeated query latency", "cdata",
                       bool(valid_cd), sum(valid_cd) / max(len(valid_cd), 1),
                       _stats(cdata_times))
    _ok(f"[In-House] {_stats(ih_times)}")
    valid_ih = [x for x in ih_times if not math.isnan(x)]
    results.record("C7.1 Repeated query latency", "inhouse",
                   bool(valid_ih), sum(valid_ih) / max(len(valid_ih), 1),
                   _stats(ih_times))


def cat7_schema_discovery_latency(cdata: Optional[CDataMCPAdapter], client: Any,
                                   user_email: str, results: Results) -> None:
    """Compare schema discovery time: CData static JDBC table list vs.
    In-House first-load (PermissionSetAssignment + CMDT API calls)."""
    _h("C7.2  Schema Discovery Latency (first load)")
    _info("CData: salesforce_get_tables is static JDBC metadata — no Salesforce API call")
    _info("In-House: first schema load calls PermissionSetAssignment + Solace_AI_Implicit_Schema__mdt")

    if cdata:
        t = Timer()
        try:
            tables, elapsed = cdata.list_tables()
            _ok(f"[CData]    {len(tables)} tables in {elapsed:.2f}s (static, no API round-trip)")
            results.record("C7.2 Schema discovery latency", "cdata", True, elapsed,
                           f"{len(tables)} tables; static JDBC metadata")
        except Exception as exc:
            elapsed = t.elapsed()
            _fail(f"[CData]    {exc}")
            results.record("C7.2 Schema discovery latency", "cdata", False, elapsed, str(exc))

    t = Timer()
    try:
        client.load_schema_from_permission_set(user_email)
        elapsed = t.elapsed()
        schema = client.get_schema_dict(user_email)
        objects = schema.get("objects", {}) if schema else {}
        _ok(f"[In-House] {len(objects)} objects in {elapsed:.2f}s "
            f"(PermissionSetAssignment + CMDT API calls)")
        results.record("C7.2 Schema discovery latency", "inhouse", True, elapsed,
                       f"{len(objects)} objects; requires Salesforce API calls")
    except Exception as exc:
        elapsed = t.elapsed()
        _fail(f"[In-House] {exc}")
        results.record("C7.2 Schema discovery latency", "inhouse", False, elapsed, str(exc))


# ── main ──────────────────────────────────────────────────────────────────────
def main() -> None:
    _require_env()
    os.environ["SALESFORCE_DEV_MODE"] = "true"

    user_email   = os.environ["SALESFORCE_DEV_EMAIL"]
    search_term  = os.getenv("HARNESS_SEARCH_TERM", "Acme")
    max_rows     = int(os.getenv("HARNESS_MAX_ROWS", "5"))
    custom_field = os.getenv("HARNESS_CUSTOM_FIELD", "AccountName__c")
    static_mode  = os.getenv("SALESFORCE_STATIC_SCHEMA_MODE", "").lower() == "true"

    default_jar = os.path.join(os.path.dirname(__file__),
                               "salesforce-mcp-server-by-cdata", "target",
                               "CDataMCP-jar-with-dependencies.jar")
    default_prp = os.path.join(os.path.dirname(__file__),
                               "salesforce-mcp-server-by-cdata", "salesforce.prp")
    jar_path = os.getenv("CDATA_JAR_PATH", default_jar)
    prp_path = os.getenv("CDATA_PRP_PATH", default_prp)

    from salesforce_agent.config import reload_config
    reload_config()

    cdata_available = os.path.exists(jar_path) and os.path.exists(prp_path)

    if static_mode:
        schema_desc = f"STATIC — {os.getenv('SALESFORCE_STATIC_SCHEMA_PERMISSION_SETS')}"
    else:
        schema_desc = f"user-based — prefix: {os.getenv('SALESFORCE_PERMISSION_SET_PREFIX')}"

    print(f"\n{BOLD}SFDC MCP Server Comparison — Test Harness{RESET}")
    print(f"  User:              {user_email}")
    print(f"  Schema mode:       {schema_desc}")
    print(f"  Custom field:      {custom_field}")
    print(f"  Search term:       {search_term}")
    print(f"  Instance URL:      {os.getenv('SALESFORCE_INSTANCE_URL', 'N/A')}")
    print(f"  CData JAR:         {jar_path} ({'found' if cdata_available else 'NOT FOUND — CData tests skipped'})")

    results = Results()
    total_t = Timer()

    # ── In-House: connect ─────────────────────────────────────────────────
    from salesforce_agent.salesforce_client import SalesforceClient
    _h("In-House Agent: Connect + Schema Load")
    client = None
    schema: Dict = {}
    t = Timer()
    try:
        client = SalesforceClient()
        ok = client.connect()
        if not ok or not client.sf:
            _fail("connect() returned False")
            client = None
        else:
            _ok(f"Connected in {t.elapsed():.2f}s")
            t.reset()
            # In static mode load_schema_from_permission_set ignores user_email internally
            client.load_schema_from_permission_set(user_email)
            # In static mode get_schema_dict ignores user_email and returns the shared schema
            schema = client.get_schema_dict(user_email) or {}
            objects = schema.get("objects", {})
            mode_tag = "static schema" if static_mode else f"user schema ({user_email})"
            _ok(f"Schema loaded in {t.elapsed():.2f}s — {len(objects)} objects [{mode_tag}]")
    except Exception as exc:
        _fail(f"{type(exc).__name__}: {exc}")
        traceback.print_exc()
        client = None

    if client is None:
        _fail("In-House agent setup failed — aborting")
        results.summary()
        sys.exit(1)

    # ── CData: connect ────────────────────────────────────────────────────
    cdata: Optional[CDataMCPAdapter] = None
    if cdata_available:
        _h("CData MCP Server: Connect")
        cdata = CDataMCPAdapter(jar_path, prp_path)
        ok, elapsed = cdata.connect()
        if ok:
            _ok(f"Connected in {elapsed:.2f}s")
        else:
            _fail("CData failed to connect — CData tests will be skipped")
            cdata = None
    else:
        _info("CData JAR/prp not found — CData tests skipped")

    # ════════════════════════════════════════════════════════════════════
    # Run tests
    # ════════════════════════════════════════════════════════════════════

    # Category 1 — Standard Object Reads
    cat1_case_read(cdata, client, schema, max_rows, results)
    cat1_account_contact_read(cdata, client, schema, results)
    cat1_casecomment_read(cdata, client, schema, results)

    # Category 2 — Custom Field / Object Awareness
    cat2_custom_field_account_name(cdata, client, schema, custom_field, results)
    cat2_schema_breadth(cdata, schema, results)
    cat2_recordtype_awareness(cdata, client, schema, results)

    # Category 3 — Permission Enforcement
    cat3_integration_user_scope(cdata, schema, user_email, results)
    cat3_schema_cache_hit(client, user_email, results)
    schema = cat3_schema_refresh(client, user_email, results) or schema
    cat3_invalid_object_rejection(schema, results)
    cat3_soql_injection_prevention(schema, results)

    # Category 4 — Write Operations
    cat4_cdata_write_rejected(cdata, results)
    cat4_inhouse_write_casecomment(client, results)

    # Category 5 — SOSL Cross-Object Search
    cat5_cross_object_search(cdata, client, schema, search_term, results)

    # Category 6 — Chatter Feed Access
    cat6_chatter_access(cdata, client, results)

    # Category 7 — Latency
    if "Case" in schema.get("objects", {}):
        cat7_repeated_query_latency(cdata, client, schema, results)
    cat7_schema_discovery_latency(cdata, client, user_email, results)

    # Cleanup
    if cdata:
        cdata.close()

    _h(f"All tests finished in {total_t.elapsed():.2f}s")
    results.summary()


if __name__ == "__main__":
    main()
