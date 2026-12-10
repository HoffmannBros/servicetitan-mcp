"""ServiceTitan MCP Server — multi-tenant integration for Claude.

Environment variables (set in claude_desktop_config.json or .env):
  ST_TENANTS                      — comma-separated tenant names (e.g.
                                    `acme,other`)
  ST_TENANT_<NAME>_ID             — Tenant ID for <NAME>
  ST_TENANT_<NAME>_CLIENT_ID      — Client ID for <NAME>
  ST_TENANT_<NAME>_CLIENT_SECRET  — Client Secret for <NAME>
  ST_TENANT_<NAME>_APP_KEY        — App Key from the developer portal
  ST_OUTPUTS_DIR                  — (optional) default directory for
                                    `run_report_to_file`; falls back to the
                                    in-repo `report_exports/` if unset
  ST_REPORT_QUERY_TIMEOUT_S       — (optional) seconds to poll an async
                                    report query page before cancelling
                                    (default 600)

Alternative (used by the Claude Desktop .mcpb bundle): ST_TENANTS_INLINE holds
every tenant on one line, `name | tenant id | client id | client secret |
app key ; name | ...`, from the bundle's single secret Tenants field. Legacy
numbered slots ST_TENANT_SLOT1_NAME / _ID / _CLIENT_ID / _CLIENT_SECRET /
_APP_KEY … up to SLOT4 are still read and merged with it. `ST_TENANTS` takes
precedence over both; see config.py.

Every @mcp.tool() takes a required `tenant` argument naming one of the
configured tenants. Call `list_tenants` to discover the names.
"""

from __future__ import annotations

import asyncio
import json
import os
import sys
import time
from datetime import date, timedelta

import httpx

from mcp.server.fastmcp import FastMCP

from .attachment_export import (
    CALL_AUDIO_KINDS,
    INCLUDE_MODES,
    build_call_audio_stem,
    build_stem,
    classify,
    ext_from_content_type,
    file_ext,
    local_date,
    resolve_call_audio_dir,
    resolve_photo_dir,
    selected,
)
from .client import ServiceTitanClient, _log, main_limiter_for, reporting_limiter_for
from .config import get_tenant, tenant_names
from .feed_export import FORMATS as FEED_FORMATS
from .feed_export import FeedFileWriter, resolve_feed_output_path
from .report_export import ReportFileWriter, resolve_output_path

# ── Bootstrap ────────────────────────────────────────────────────────

mcp = FastMCP(
    "ServiceTitan",
    instructions="""ServiceTitan field-service API: customers, jobs, invoices, estimates, dispatch, pricebook, payroll, memberships, reporting.

HOW TO USE THIS SERVER EFFICIENTLY:

1. PREFER FILTERS OVER LISTING-THEN-SCANNING. Most `list_*` tools accept
   server-side filters (name, status, customer_id, date ranges). Use them.
   Listing every customer then filtering locally wastes API quota and tokens.

2. PAGINATION. `list_*` tools default to page_size=200 (run_report stays at
   50 — its quota is much tighter). `page_size` is passed directly to
   ServiceTitan; most endpoints accept hundreds to a few thousand per page
   (ST enforces its own per-endpoint cap). For full-table scans, raise
   page_size further (500–1000) rather than walking many pages. ALWAYS trust
   the `hasMore=…` footer — NOT the number of items shown — to decide
   whether more pages exist. `totalCount` may be reported as `unknown` for
   endpoints that don't return it; in that case `hasMore` is inferred from
   whether a full page came back, so keep paging until `hasMore=False`.
   For a whole export feed, or everything changed since a date, use
   `export_feed_to_file`: it walks every continuation token to a file and
   returns only metadata, instead of `export_feed` one page at a time.

3. RATE LIMITS ARE HANDLED FOR YOU. The client retries 429s with backoff, so
   transient throttling is invisible. But you can still exhaust quotas:
     - Main API: ~30 req/sec (soft cap, ST allows 60/sec)
     - Reporting API: ~3 req/min (ST hard cap is 5/min) — run_report is SLOW
   If you see a surfaced 429, reduce parallel tool calls or batch via filters.

4. REPORTING IS A LAST RESORT. Prefer domain-specific tools (list_invoices,
   list_jobs, list_payments) with date filters over `run_report`. Reports are
   slow, quota-constrained, and return schemas that vary by report_id. Only
   reach for `run_report` when no typed tool can answer the question (e.g.
   aggregated revenue breakdowns). To run a specific report end-to-end:
   `get_report(category, report_id)` for its parameter schema → for any param
   with an `acceptValues.dynamicSetId`, `get_report_parameter_values(setId)`
   to get the legal value → `run_report(...)`. (Discover ids first via
   `list_report_categories` → `list_reports_in_category(category)` if unknown.)
   Each is a reporting-bucket call, so resolve value sets once and reuse them.

5. FIND-BEFORE-GET. `get_customer(customer_id)` needs an ID you don't know
   upfront. Use `list_customers(name=...)` to find the ID, then `get_customer`
   only if you need the full record.

6. STATIC LOOKUPS ARE CACHEABLE WITHIN A SESSION. When you need IDs from
   several of these tables, call `get_lookup_tables` once — it bundles the
   fan-out into one tool call. Otherwise, individual tools whose docstring
   contains the phrase "static config" (`list_business_units`,
   `list_job_types`, `list_zones`, `list_warehouses`, `list_payment_types`,
   `list_tax_zones`, `list_payment_terms`, `list_membership_types`,
   `list_tag_types`, `list_activity_categories`, `list_pricebook_categories`,
   `list_inventory_vendors`, `list_trucks`, `list_user_roles`,
   `list_campaigns`) rarely change. `get_lookup_tables` also carries
   `call_reasons` (Job Booking reasons for calls that did not book), which
   has no list tool of its own. Call once per conversation and reuse
   the IDs — re-fetching them on every question wastes calls. If your
   client supports MCP resources, prefer reading
   `servicetitan://lookups/{tenant}/{kind}` (or `servicetitan://tenants`
   for tenant discovery) over the corresponding `list_*` tool — same
   data, no tool-call charge, and the server caches each (tenant, kind)
   for an hour.

7. `list_*` USUALLY BEATS `get_*`. The list payload almost always contains
   every field `get_*` would return for the same record. Only call `get_*`
   when the docstring explicitly says you need extended fields not in the
   list response (line items on `get_invoice` / `get_estimate`, full custom
   fields and tags on `get_job`, full contact blocks on `get_customer`).

8. ESCAPE HATCH. `servicetitan_api_call` exposes arbitrary endpoints (use
   `{tenant_id}` placeholder). Use when a typed tool doesn't cover the
   endpoint you need — e.g. unusual search params, POST/PATCH writes, or
   beta endpoints. Check ServiceTitan's API docs for the exact path.
   `query_params` are sent with every method. API errors (404, 400, 403)
   come back as tool errors carrying ServiceTitan's response body; read it.
   ServiceTitan silently ignores query params it doesn't recognize, so a
   200 does not prove a filter worked: check that the result was narrowed.
""",
)

_CLIENT_CACHE: dict[str, ServiceTitanClient] = {}


def _get_client(tenant: str) -> ServiceTitanClient:
    """Get or build the cached client for `tenant`.

    Credentials come from config.get_tenant, which raises UnknownTenantError
    (a ValueError) when the tenant isn't configured. Caching one client per
    tenant preserves connection pooling, per-tenant rate-limit buckets, and
    per-tenant token caching.
    """
    name = tenant.strip().lower()
    if name not in _CLIENT_CACHE:
        creds = get_tenant(name)
        _CLIENT_CACHE[name] = ServiceTitanClient(
            creds.app_key,
            creds.client_id,
            creds.client_secret,
            creds.tenant_id,
            main_limiter=main_limiter_for(name),
            reporting_limiter=reporting_limiter_for(name),
        )
    return _CLIENT_CACHE[name]


def _resolve(tenant: str) -> ServiceTitanClient:
    """Tool-facing client resolver.

    Use from @mcp.tool() handlers. Raises UnknownTenantError (a ValueError
    subclass) if the tenant isn't configured; the message lists valid names.
    """
    return _get_client(tenant)


@mcp.tool()
def list_tenants() -> str:
    """List configured ServiceTitan tenants (names only; no IDs or secrets).

    When to use: call this first when the user names a specific business
    or asks for a cross-tenant aggregation (e.g. "total across all
    businesses"). Every other tool requires a `tenant` argument — use a
    name from this list.
    """
    return json.dumps({"tenants": tenant_names()}, indent=2)


def _dump_items(items: list) -> str:
    """Serialize a list of records as compact JSON, one record per line.

    The reader is a model, so `indent=2` whitespace is pure token cost. One
    record per line keeps the output greppable, and the result is still a
    valid JSON array.
    """
    if not items:
        return "[]"
    rows = ",\n".join(
        json.dumps(item, separators=(",", ":"), default=str) for item in items
    )
    return f"[\n{rows}\n]"


def _fmt(data: dict | list) -> str:
    """Format a list response as compact JSON and expose pagination state.

    Returns every item ServiceTitan returned — the caller's `page_size` is the
    only knob that governs output size. We do NOT further truncate here, because
    a hidden cap causes silent undercounts: callers assume `hasMore=False` means
    the result is complete when it actually only means "no more API pages."

    The trailer reports page, pageSize, totalCount, and hasMore so the caller
    can decide whether to fetch another page.
    """
    if isinstance(data, dict) and "data" in data:
        items = data["data"]
        raw_total = data.get("totalCount")
        if raw_total == 0 and items:
            # Some endpoints (forms, form submissions) send totalCount=0 with a
            # non-empty page and hasMore=True: the total is not computed, not
            # zero. Report it as unknown rather than "Showing 1 of 0".
            raw_total = None
        total_display = raw_total if raw_total is not None else "unknown"
        page = data.get("page", 1)
        page_size = data.get("pageSize", len(items))
        has_more = data.get("hasMore")
        if has_more is None:
            # ST didn't send hasMore — infer.
            if raw_total is not None:
                has_more = (page * page_size) < raw_total
            else:
                # Without a total, a full page is the only signal of "more".
                has_more = len(items) >= page_size > 0
        note = (
            f"\n\n(Showing {len(items)} of {total_display} results — "
            f"page {page}, pageSize {page_size}, hasMore={has_more})"
        )
        return _dump_items(items) + note
    return json.dumps(data, indent=2, default=str)


def _fmt_export(data: dict) -> str:
    """Format a bulk export-feed response as compact JSON with continuation state.

    Separate from _fmt because export feeds page via an opaque `continueFrom`
    token, not page numbers, and `hasMore` carries WAIT semantics distinct from
    page-based listings:
      - hasMore=True  → call export_feed again IMMEDIATELY with the new token.
      - hasMore=False → caught up. Do NOT loop. Wait 5–10 min before polling
        again with the same continueFrom token to pick up new changes.

    Like _fmt, returns every item the feed returned — no client-side truncation.
    """
    items = data.get("data", []) if isinstance(data, dict) else []
    has_more = bool(data.get("hasMore", False)) if isinstance(data, dict) else False
    continue_from = data.get("continueFrom") if isinstance(data, dict) else None
    if has_more:
        guidance = (
            f"hasMore=True — more data available NOW. Call export_feed again "
            f'immediately with from_token="{continue_from}".'
        )
    else:
        guidance = (
            "hasMore=False — caught up (no more data right now). Do NOT loop. "
            f'To resume later, wait 5–10 min then call with from_token="{continue_from}".'
        )
    note = (
        f"\n\n(Export feed — {len(items)} items this page, "
        f"hasMore={has_more}, continueFrom={continue_from!r}. {guidance})"
    )
    return _dump_items(items) + note


# ═══════════════════════════════════════════════════════════════════════
#  CRM — Customers, Contacts, Locations, Leads, Bookings
# ═══════════════════════════════════════════════════════════════════════

@mcp.tool()
async def list_customers(
    tenant: str,
    page: int = 1,
    page_size: int = 200,
    name: str | None = None,
    active_only: bool = True,
) -> str:
    """Search/list customer accounts (the billing entity, not individuals).

    When to use: starting from a customer's name, or enumerating customers for
    bulk analysis. The `name` param filters server-side (substring match).
    When NOT: if you already have a numeric customer_id, call `get_customer`
    instead. For individuals tied to a customer, use `list_contacts`.
    Note: ST has no phone/email filter on this endpoint — for those, use
    `servicetitan_api_call` with a specific search endpoint or search via a
    broader `list_contacts` call and match locally.

    tenant: name of a configured ServiceTitan tenant (call list_tenants)
    """
    client = _resolve(tenant)
    params: dict = {}
    if name:
        params["name"] = name
    if active_only:
        params["active"] = "True"
    data = await client.list_resource("crm", "customers", page, page_size, params)
    return _fmt(data)


@mcp.tool()
async def get_customer(tenant: str, customer_id: int) -> str:
    """Get the full record for one customer by numeric ID.

    When to use: you already have an ID (e.g. from `list_customers`,
    `list_jobs`, or an invoice) and need contact blocks, addresses, balance,
    or custom fields.
    When NOT: if you only know the name, call `list_customers(name=...)`
    first — that returns enough detail for most lookups without the follow-up.

    tenant: name of a configured ServiceTitan tenant (call list_tenants)
    """
    client = _resolve(tenant)
    data = await client.get_resource("crm", "customers", customer_id)
    return json.dumps(data, indent=2, default=str)


@mcp.tool()
async def list_locations(
    tenant: str,
    page: int = 1,
    page_size: int = 200,
    customer_id: int | None = None,
    ids: list[int] | None = None,
    name: str | None = None,
    street: str | None = None,
    unit: str | None = None,
    city: str | None = None,
    state: str | None = None,
    zip: str | None = None,
    country: str | None = None,
) -> str:
    """List service locations (physical addresses a customer owns).

    When to use: finding a location by street address (pass `street`, and
    `zip` or `city` to narrow it) — e.g. "which customer is at 123 Main St?";
    a customer has multiple sites and you need to pick one; fetching a known
    set of locations in one call with `ids` instead of one `get_location`
    per ID; enumerating locations for route/territory analysis.
    When NOT: a customer with a single location — the address is already
    inside the `list_customers` / `get_customer` response.

    Text filters (`name`, `street`, `unit`, `city`, `state`, `zip`,
    `country`) are case-insensitive "contains" matches, not exact: `street`
    "main st" matches "123 Main St" and "4500 Main Street"; `zip` "6312"
    matches every zip containing that run. Pass the house number with the
    street name for a tight match, and check the returned address before
    relying on a single hit. Filters combine with AND.
    Tip: always pass at least one filter — with none, this returns every
    location in the tenant.

    customer_id: only locations belonging to this customer.
    ids: specific location IDs (ServiceTitan accepts at most 50).
    name: location name (usually the customer's name), contains match.
    street / unit / city / state / zip / country: address parts, contains
        match.

    tenant: name of a configured ServiceTitan tenant (call list_tenants)
    """
    client = _resolve(tenant)
    params: dict = {}
    if customer_id:
        params["customerId"] = customer_id
    if ids:
        params["ids"] = ",".join(str(i) for i in ids)
    for key, value in (
        ("name", name),
        ("street", street),
        ("unit", unit),
        ("city", city),
        ("state", state),
        ("zip", zip),
        ("country", country),
    ):
        if value:
            params[key] = value
    data = await client.list_resource("crm", "locations", page, page_size, params)
    return _fmt(data)


@mcp.tool()
async def get_location(tenant: str, location_id: int) -> str:
    """Get the full record for one service location by ID.

    When to use: you have a location_id (from a job or `list_locations`) and
    need site-specific details (zone, access notes, installed equipment link).
    When NOT: if looking up by address, use `list_locations` with `street`
    (and `zip` or `city`).

    tenant: name of a configured ServiceTitan tenant (call list_tenants)
    """
    client = _resolve(tenant)
    data = await client.get_resource("crm", "locations", location_id)
    return json.dumps(data, indent=2, default=str)


@mcp.tool()
async def list_leads(
    tenant: str,
    page: int = 1,
    page_size: int = 200,
    status: str | None = None,
) -> str:
    """List leads/sales opportunities (not yet converted to jobs).

    When to use: pipeline questions ("how many open leads", "which leads
    stalled this month"). Filter by `status` (Open, Dismissed, Converted).
    When NOT: for work that's already been booked as a job, use `list_jobs`.
    For booking call intake, use `list_bookings`.

    tenant: name of a configured ServiceTitan tenant (call list_tenants)
    """
    client = _resolve(tenant)
    params: dict = {}
    if status:
        params["status"] = status
    data = await client.list_resource("crm", "leads", page, page_size, params)
    return _fmt(data)


@mcp.tool()
async def get_lead(tenant: str, lead_id: int) -> str:
    """Get the full record for one lead by numeric ID.

    When to use: you already have a lead_id (e.g. from `list_leads`) and need
    the full lead detail (summary, call/booking linkage, dismissal reason).
    When NOT: if you only know the customer, start from `list_leads`.

    tenant: name of a configured ServiceTitan tenant (call list_tenants)
    """
    client = _resolve(tenant)
    data = await client.get_resource("crm", "leads", lead_id)
    return json.dumps(data, indent=2, default=str)


@mcp.tool()
async def list_bookings(
    tenant: str,
    page: int = 1,
    page_size: int = 200,
    status: str | None = None,
) -> str:
    """List inbound bookings (call-in / web-form requests awaiting scheduling).

    When to use: front-office / CSR questions — what came in recently. Each
    row carries its own `status`; read it from the results.
    When NOT: if the booking has already been converted to a scheduled job,
    query `list_jobs` with a date filter instead.

    `status` is not supported: ServiceTitan's bookings endpoint has no status
    filter and silently ignores one (live-verified), so passing it raises
    rather than returning unfiltered rows.

    tenant: name of a configured ServiceTitan tenant (call list_tenants)
    """
    if status:
        raise ValueError(
            "list_bookings cannot filter by status: ServiceTitan's bookings "
            "endpoint has no status filter and would return every booking. "
            "Omit status and read each row's status field instead."
        )
    client = _resolve(tenant)
    data = await client.list_resource("crm", "bookings", page, page_size)
    return _fmt(data)


@mcp.tool()
async def get_booking(tenant: str, booking_id: int) -> str:
    """Get the full record for one booking by numeric ID.

    When to use: you have a booking_id (e.g. from `list_bookings`) and need the
    full intake detail (customer/address, source, dismissal reason, jobId once
    converted).
    When NOT: if the booking is already a scheduled job, query `list_jobs`.

    tenant: name of a configured ServiceTitan tenant (call list_tenants)
    """
    client = _resolve(tenant)
    data = await client.get_resource("crm", "bookings", booking_id)
    return json.dumps(data, indent=2, default=str)


@mcp.tool()
async def list_contacts(
    tenant: str,
    page: int = 1,
    page_size: int = 200,
    customer_id: int | None = None,
) -> str:
    """List individual contacts (phone/email) attached to customer accounts.

    When to use: finding who to call for a given customer_id, or enumerating
    contacts for a marketing export. Always pass `customer_id` when known —
    without it, this returns every contact in the tenant (many pages).
    When NOT: if the customer only has one primary contact, `get_customer`
    already includes it inline.

    With `customer_id` this reads the customer's own contact list
    (`/crm/.../customers/{id}/contacts`); the tenant-wide contacts endpoint
    has no customer filter.

    tenant: name of a configured ServiceTitan tenant (call list_tenants)
    """
    client = _resolve(tenant)
    if customer_id:
        # Live-verified: /crm/contacts has no customerId param (ignored);
        # the per-customer sub-resource is the filtered view.
        data = await client.list_resource(
            "crm", f"customers/{customer_id}/contacts", page, page_size
        )
    else:
        data = await client.list_resource("crm", "contacts", page, page_size)
    return _fmt(data)


# ── CRM sub-resources (notes, location contacts, custom-field catalogs) ──
# Nested paths embed the parent id directly in the `resource` string —
# list_resource interpolates it verbatim (slash preserved, same as the
# crm/export/customers/contacts feed). No client.py helper needed.
#
# NOT exposed (verified during planning — don't re-investigate):
#   • Customer/location TAGS read — ServiceTitan has only writes
#     (POST/DELETE /crm/.../tags/{tagTypeId}); there is no GET. The applied
#     `tagTypeIds` already appear inline in get_customer / list_customers
#     (and the location records). Resolve names via list_tag_types.
#   • Preferred technician — no read endpoint exists (404 on every candidate
#     path). Use servicetitan_api_call if ST ever ships one. See next_steps.md.

@mcp.tool()
async def list_customer_notes(
    tenant: str,
    customer_id: int,
    page: int = 1,
    page_size: int = 200,
) -> str:
    """List the free-text notes attached to one customer account.

    When to use: you have a customer_id and need the CSR/office notes
    (call memos, account flags, "$50 off" promises) that are NOT part of the
    structured `get_customer` record.
    When NOT: for job-specific notes use `list_job_notes`; for a location's
    own notes use `list_location_notes`.

    tenant: name of a configured ServiceTitan tenant (call list_tenants)
    """
    client = _resolve(tenant)
    data = await client.list_resource(
        "crm", f"customers/{customer_id}/notes", page, page_size
    )
    return _fmt(data)


@mcp.tool()
async def list_location_notes(
    tenant: str,
    location_id: int,
    page: int = 1,
    page_size: int = 200,
) -> str:
    """List the free-text notes attached to one service location.

    When to use: you have a location_id and need site-specific notes (gate
    codes, access instructions, prior-visit memos) distinct from the customer's
    account notes.
    When NOT: for account-level notes use `list_customer_notes`.

    tenant: name of a configured ServiceTitan tenant (call list_tenants)
    """
    client = _resolve(tenant)
    data = await client.list_resource(
        "crm", f"locations/{location_id}/notes", page, page_size
    )
    return _fmt(data)


@mcp.tool()
async def list_location_contacts(
    tenant: str,
    location_id: int,
    page: int = 1,
    page_size: int = 200,
) -> str:
    """List the contacts (phone/email) attached to one service location.

    When to use: you have a location_id and need the site's own contacts —
    these are SEPARATE from the customer-account contacts and are often a
    different person (property manager, tenant, on-site lead).
    When NOT: for customer-account contacts use `list_contacts(customer_id=...)`
    instead — that endpoint covers the account level, so there is no separate
    customer-contacts tool here.

    tenant: name of a configured ServiceTitan tenant (call list_tenants)
    """
    client = _resolve(tenant)
    data = await client.list_resource(
        "crm", f"locations/{location_id}/contacts", page, page_size
    )
    return _fmt(data)


@mcp.tool()
async def list_customer_custom_field_types(
    tenant: str,
    page: int = 1,
    page_size: int = 200,
) -> str:
    """List the tenant's customer custom-field DEFINITIONS (the field catalog).

    When to use: you need to know which custom fields exist on customers and
    their types/options — e.g. to interpret the `typeId`/`name` pairs in a
    customer's inline `customFields`, or to build a mapping table once.
    When NOT: to read the VALUES on a specific customer, those are already
    inline in `get_customer` (the `customFields` array) — this tool returns the
    schema (id, name, dataType, dataTypeOptions), not per-record values.

    tenant: name of a configured ServiceTitan tenant (call list_tenants)
    """
    client = _resolve(tenant)
    data = await client.list_resource(
        "crm", "customers/custom-fields", page, page_size
    )
    return _fmt(data)


@mcp.tool()
async def list_location_custom_field_types(
    tenant: str,
    page: int = 1,
    page_size: int = 200,
) -> str:
    """List the tenant's location custom-field DEFINITIONS (the field catalog).

    When to use: you need the schema of location custom fields (id, name,
    dataType, options) to interpret the `customFields` carried inline on
    location records.
    When NOT: per-record values are already inline in `get_location` /
    `list_locations` — this tool returns definitions, not values.

    tenant: name of a configured ServiceTitan tenant (call list_tenants)
    """
    client = _resolve(tenant)
    data = await client.list_resource(
        "crm", "locations/custom-fields", page, page_size
    )
    return _fmt(data)


# ═══════════════════════════════════════════════════════════════════════
#  JOB PLANNING & MANAGEMENT — Jobs, Appointments, Projects
# ═══════════════════════════════════════════════════════════════════════

def _on_or_before_as_before(value: str) -> str:
    """Translate an inclusive "on or before" bound into ServiceTitan's exclusive
    `...Before` param.

    Some ServiceTitan list endpoints silently ignore `...OnOrBefore` names and
    honor only `...Before` (exclusive). A bare date (YYYY-MM-DD) is advanced one
    day so the named day stays included; a full timestamp is passed through
    unchanged (the one-instant difference is immaterial).
    """
    if len(value) != 10:
        return value
    try:
        day = date.fromisoformat(value)
    except ValueError:
        return value
    return (day + timedelta(days=1)).isoformat()


def _created_upper_bound(
    params: dict, created_before: str | None, created_on_or_before: str | None
) -> None:
    """Set ServiceTitan's exclusive `createdBefore` from either upper bound.

    For endpoints that ignore `createdOnOrBefore` (live-verified on the
    inventory feeds): `created_before` is sent as-is, `created_on_or_before`
    goes through `_on_or_before_as_before`. Passing both is ambiguous.
    """
    if created_before and created_on_or_before:
        raise ValueError(
            "Pass only one of created_before (exclusive) or "
            "created_on_or_before (inclusive); both map to ServiceTitan's "
            "createdBefore."
        )
    if created_before:
        params["createdBefore"] = created_before
    elif created_on_or_before:
        params["createdBefore"] = _on_or_before_as_before(created_on_or_before)


@mcp.tool()
async def list_jobs(
    tenant: str,
    page: int = 1,
    page_size: int = 200,
    status: str | None = None,
    customer_id: int | None = None,
    created_on_or_after: str | None = None,
    completed_on_or_after: str | None = None,
    created_before: str | None = None,
    completed_before: str | None = None,
    modified_on_or_after: str | None = None,
    modified_before: str | None = None,
    job_number: str | None = None,
    ids: str | None = None,
    business_unit_id: int | None = None,
    job_type_id: int | None = None,
    campaign_id: int | None = None,
    technician_id: int | None = None,
    project_id: int | None = None,
) -> str:
    """List jobs (scheduled or completed work orders). THE core work entity.

    When to use: "what jobs for customer X", "jobs completed last week",
    "jobs created in October", "open in-progress jobs", "jobs for business
    unit / job type / campaign / technician X". Always pass at least one
    filter (status, customer_id, an id filter, or a date window) — an
    unfiltered list is huge.
    When NOT: if you want the individual scheduling slots, use
    `list_appointments` (one job can have multiple appointments). For
    technician → appointment assignments, use `list_appointment_assignments`.

    status values: Scheduled, InProgress, Hold, Completed, Canceled.

    Date windows (created_*, completed_*, modified_*): pass YYYY-MM-DD or a
    full ISO-8601 timestamp; times are UTC. Lower bounds (`*_on_or_after`)
    are inclusive; upper bounds (`*_before`) are EXCLUSIVE. For all of
    October: created_on_or_after="2026-10-01", created_before="2026-11-01".

    job_number: exact job number (the number shown in the ServiceTitan UI).
    ids: comma-separated job IDs (max 50). ServiceTitan rejects `ids`
    combined with any other filter (HTTP 400), so pass it alone.
    business_unit_id, job_type_id, campaign_id, technician_id, project_id:
    numeric IDs (see `get_lookup_tables`, `list_technicians`,
    `list_projects`).

    page_size is passed through to ServiceTitan (no client-side cap). For
    attribution / counting work, pick a page_size large enough to return every
    record in one call, then verify with the `hasMore=…` footer — do NOT infer
    totals from the number of items displayed.

    tenant: name of a configured ServiceTitan tenant (call list_tenants)
    """
    client = _resolve(tenant)
    params: dict = {}
    if status:
        params["jobStatus"] = status
    if customer_id:
        params["customerId"] = customer_id
    if created_on_or_after:
        params["createdOnOrAfter"] = created_on_or_after
    if completed_on_or_after:
        params["completedOnOrAfter"] = completed_on_or_after
    if created_before:
        params["createdBefore"] = created_before
    if completed_before:
        params["completedBefore"] = completed_before
    if modified_on_or_after:
        params["modifiedOnOrAfter"] = modified_on_or_after
    if modified_before:
        params["modifiedBefore"] = modified_before
    if job_number:
        # Live-verified: ST honors `number`; `jobNumber` is silently ignored.
        params["number"] = job_number
    if ids:
        params["ids"] = ids
    if business_unit_id:
        params["businessUnitId"] = business_unit_id
    if job_type_id:
        params["jobTypeId"] = job_type_id
    if campaign_id:
        params["campaignId"] = campaign_id
    if technician_id:
        params["technicianId"] = technician_id
    if project_id:
        params["projectId"] = project_id
    data = await client.list_resource("jpm", "jobs", page, page_size, params)
    return _fmt(data)


@mcp.tool()
async def get_job(tenant: str, job_id: int) -> str:
    """Get full details for one job by ID.

    When to use: you have a job_id and need customer/location/appointment/
    invoice links plus custom fields.
    When NOT: `list_jobs` already returns enough for summary work — only
    call `get_job` when you need a specific field (tags, custom fields,
    full notes) not present in the list response.

    tenant: name of a configured ServiceTitan tenant (call list_tenants)
    """
    client = _resolve(tenant)
    data = await client.get_resource("jpm", "jobs", job_id)
    return json.dumps(data, indent=2, default=str)


@mcp.tool()
async def list_job_notes(
    tenant: str,
    job_id: int,
    page: int = 1,
    page_size: int = 200,
) -> str:
    """List the free-text notes attached to one job.

    When to use: you have a job_id and need the technician/office notes logged
    against the work order (separate from the job's `summary` field).
    When NOT: for the structured event timeline (booked/dispatched/completed)
    use `get_job_history`; for account-level notes use `list_customer_notes`.

    tenant: name of a configured ServiceTitan tenant (call list_tenants)
    """
    client = _resolve(tenant)
    data = await client.list_resource(
        "jpm", f"jobs/{job_id}/notes", page, page_size
    )
    return _fmt(data)


@mcp.tool()
async def get_job_history(tenant: str, job_id: int) -> str:
    """Get the full lifecycle event timeline for one job.

    When to use: you have a job_id and need the ordered audit trail — Job
    Booked, Technician Assigned/Dispatched/Arrived/Done, Job Rescheduled,
    Job Completed, Tag Created, etc., each with employeeId + timestamp.
    When NOT: for free-text notes use `list_job_notes`; for the job's current
    state use `get_job`.

    Returns the complete timeline in one call as {"history": [...]} — this
    endpoint is scoped to the single job and is NOT paginated.

    tenant: name of a configured ServiceTitan tenant (call list_tenants)
    """
    client = _resolve(tenant)
    # Non-standard shape ({"history": [...]}, no {data,hasMore} envelope) and
    # not paginated — call the path directly and return as a single record.
    data = await client.get(
        f"/jpm/v2/tenant/{client.tenant_id}/jobs/{job_id}/history"
    )
    return json.dumps(data, indent=2, default=str)


@mcp.tool()
async def list_job_cancel_reasons(
    tenant: str,
    active_only: bool = True,
    page: int = 1,
    page_size: int = 200,
) -> str:
    """List the tenant's job cancellation-reason definitions (reference config).

    When to use: resolving a job's cancel reason to its name, or enumerating the
    valid reasons for reporting. Small, static list — one call returns all of
    them. `active_only=True` (default) returns only currently-usable reasons;
    pass `active_only=False` to include retired ones (e.g. to decode an old
    job's reason).
    When NOT: don't call this to find canceled jobs — use `list_jobs`.

    tenant: name of a configured ServiceTitan tenant (call list_tenants)
    """
    client = _resolve(tenant)
    params: dict = {}
    if active_only:
        params["active"] = "True"
    data = await client.list_resource(
        "jpm", "job-cancel-reasons", page, page_size, params
    )
    return _fmt(data)


@mcp.tool()
async def list_job_hold_reasons(
    tenant: str,
    active_only: bool = True,
    page: int = 1,
    page_size: int = 200,
) -> str:
    """List the tenant's job hold-reason definitions (reference config).

    When to use: resolving why jobs go on hold to a reason name, or enumerating
    the valid hold reasons. Small, static list — one call returns all.
    `active_only=True` (default) returns only currently-usable reasons; pass
    `active_only=False` to include retired ones.
    When NOT: don't call this to find on-hold jobs — use `list_jobs(status="Hold")`.

    tenant: name of a configured ServiceTitan tenant (call list_tenants)
    """
    client = _resolve(tenant)
    params: dict = {}
    if active_only:
        params["active"] = "True"
    data = await client.list_resource(
        "jpm", "job-hold-reasons", page, page_size, params
    )
    return _fmt(data)


# Job attachments live under `forms`, not `jpm` (the jpm path 404s): see
# `list_job_attachments` and `download_job_photos` in the FORMS section.


@mcp.tool()
async def list_appointments(
    tenant: str,
    page: int = 1,
    page_size: int = 200,
    starts_on_or_after: str | None = None,
    starts_on_or_before: str | None = None,
    starts_before: str | None = None,
    created_on_or_after: str | None = None,
    created_before: str | None = None,
    modified_on_or_after: str | None = None,
    modified_before: str | None = None,
    job_id: int | None = None,
) -> str:
    """List appointment slots (a scheduled visit; one job can have many).

    When to use: "what's on the calendar tomorrow", "reschedule count this
    week", "appointments booked (created) last week", "every visit for job
    X" (job_id). ALWAYS pass a date range or job_id — a full-tenant
    appointment list is very large.
    When NOT: to see who's assigned to run an appointment, use
    `list_appointment_assignments`. For non-customer-facing time blocks
    (meetings, training), use `list_non_job_appointments`.

    Dates: YYYY-MM-DD or a full ISO-8601 timestamp; times are UTC. Lower
    bounds (`*_on_or_after`) are inclusive; `*_before` bounds are EXCLUSIVE.
    For the appointments starting on 2026-11-10 only:
    starts_on_or_after="2026-11-10", starts_before="2026-11-11".

    Upper bound on start: prefer `starts_before` (exclusive, sent as-is).
    `starts_on_or_before` is kept for older callers: ServiceTitan ignores an
    "on or before" param here, so a bare date is sent as `startsBefore` of
    the next day (the named day stays included). Pass only one of the two.

    tenant: name of a configured ServiceTitan tenant (call list_tenants)
    """
    if starts_before and starts_on_or_before:
        raise ValueError(
            "Pass only one of starts_before (exclusive) or starts_on_or_before "
            "(inclusive); both map to ServiceTitan's startsBefore."
        )
    client = _resolve(tenant)
    params: dict = {}
    if starts_on_or_after:
        params["startsOnOrAfter"] = starts_on_or_after
    if starts_before:
        params["startsBefore"] = starts_before
    elif starts_on_or_before:
        # Live-verified: ST silently ignores `startsOnOrBefore`.
        params["startsBefore"] = _on_or_before_as_before(starts_on_or_before)
    if created_on_or_after:
        params["createdOnOrAfter"] = created_on_or_after
    if created_before:
        params["createdBefore"] = created_before
    if modified_on_or_after:
        params["modifiedOnOrAfter"] = modified_on_or_after
    if modified_before:
        params["modifiedBefore"] = modified_before
    if job_id:
        params["jobId"] = job_id
    data = await client.list_resource("jpm", "appointments", page, page_size, params)
    return _fmt(data)


@mcp.tool()
async def get_appointment(tenant: str, appointment_id: int) -> str:
    """Get one appointment slot by numeric ID.

    When to use: you have an appointmentId (e.g. from `list_appointments`, a
    job, or an assignment) and need its window, status, and job linkage.
    When NOT: to enumerate the calendar, use `list_appointments` with a date
    range.

    tenant: name of a configured ServiceTitan tenant (call list_tenants)
    """
    client = _resolve(tenant)
    data = await client.get_resource("jpm", "appointments", appointment_id)
    return json.dumps(data, indent=2, default=str)


@mcp.tool()
async def list_job_types(tenant: str, page: int = 1, page_size: int = 200) -> str:
    """List all job-type definitions in ServiceTitan — static config.

    When to use: mapping a jobTypeId from a job record to its human name;
    enumerating service offerings.
    When NOT: don't call this to find actual jobs — use `list_jobs` instead.
    The list is small and static; cache the result in your working memory.

    tenant: name of a configured ServiceTitan tenant (call list_tenants)
    """
    client = _resolve(tenant)
    data = await client.list_resource("jpm", "job-types", page, page_size)
    return _fmt(data)


@mcp.tool()
async def get_job_type(tenant: str, job_type_id: int) -> str:
    """Get one job-type definition by numeric ID — static config.

    When to use: resolving a single jobTypeId (from a job, lead, or booking) to
    its full definition (name, skills, duration, default actions).
    When NOT: to map many ids at once, `list_job_types` (or the bundled
    `get_lookup_tables`) returns the whole small, static set in one call.

    tenant: name of a configured ServiceTitan tenant (call list_tenants)
    """
    client = _resolve(tenant)
    data = await client.get_resource("jpm", "job-types", job_type_id)
    return json.dumps(data, indent=2, default=str)


@mcp.tool()
async def list_projects(
    tenant: str,
    page: int = 1,
    page_size: int = 200,
    status: str | None = None,
) -> str:
    """List multi-job projects (umbrella entity that groups related jobs).

    When to use: commercial / construction contexts where one engagement
    spans multiple jobs. Usually empty for pure residential service shops.
    When NOT: residential-only tenants rarely use projects — check by
    running once without a filter to see if any exist.

    tenant: name of a configured ServiceTitan tenant (call list_tenants)
    """
    client = _resolve(tenant)
    params: dict = {}
    if status:
        params["status"] = status
    data = await client.list_resource("jpm", "projects", page, page_size, params)
    return _fmt(data)


@mcp.tool()
async def get_project(tenant: str, project_id: int) -> str:
    """Get one project (multi-job umbrella) by ID.

    When to use: you have a project_id and need rollup details across its
    child jobs. See `list_projects` to discover IDs first.

    tenant: name of a configured ServiceTitan tenant (call list_tenants)
    """
    client = _resolve(tenant)
    data = await client.get_resource("jpm", "projects", project_id)
    return json.dumps(data, indent=2, default=str)


# ═══════════════════════════════════════════════════════════════════════
#  ACCOUNTING — Invoices, Payments, Bills
# ═══════════════════════════════════════════════════════════════════════

@mcp.tool()
async def list_invoices(
    tenant: str,
    page: int = 1,
    page_size: int = 200,
    job_id: int | None = None,
    customer_id: int | None = None,
    created_on_or_after: str | None = None,
) -> str:
    """List invoices (AR — money owed by customers).

    When to use: "invoice for job X", "customer's invoices this quarter",
    "revenue since date Y". Always filter — unfiltered is huge. For
    aggregate revenue across BUs, prefer a `run_report` call if the
    breakdown matters (slower but pre-aggregated).
    When NOT: for payments RECEIVED (the cash side), use `list_payments`.
    For vendor bills (AP), use `list_inventory_bills`.

    Tip: the list response includes totals; `get_invoice` is only needed
    for line-item detail.

    tenant: name of a configured ServiceTitan tenant (call list_tenants)
    """
    client = _resolve(tenant)
    params: dict = {}
    if job_id:
        params["jobId"] = job_id
    if customer_id:
        params["customerId"] = customer_id
    if created_on_or_after:
        params["createdOnOrAfter"] = created_on_or_after
    data = await client.list_resource("accounting", "invoices", page, page_size, params)
    return _fmt(data)


@mcp.tool()
async def get_invoice(tenant: str, invoice_id: int) -> str:
    """Get one invoice by ID with full line items.

    When to use: you need each line (service, material, equipment) with
    quantities and prices — e.g. to answer "what was actually sold on this
    job".
    When NOT: for totals and customer/job linkage, `list_invoices` already
    has enough.

    tenant: name of a configured ServiceTitan tenant (call list_tenants)
    """
    client = _resolve(tenant)
    data = await client.get_resource("accounting", "invoices", invoice_id)
    return json.dumps(data, indent=2, default=str)


@mcp.tool()
async def list_payments(
    tenant: str,
    page: int = 1,
    page_size: int = 200,
    created_on_or_after: str | None = None,
) -> str:
    """List payments received from customers (cash in).

    When to use: cash-flow questions, deposit reconciliation, "what came in
    yesterday". Use with `created_on_or_after` for date slices.
    When NOT: for amounts invoiced (billed but not necessarily collected),
    use `list_invoices`. Those are distinct accounting events.

    Note: ServiceTitan exposes no single-record GET for payments (no
    `GET /accounting/.../payments/{id}` — it 404s), so there is no `get_payment`
    tool. To fetch one payment, filter this list by date, or use the
    `servicetitan_api_call` escape hatch. (Same is true for `forms` and dispatch
    `appointment-assignments`.)

    tenant: name of a configured ServiceTitan tenant (call list_tenants)
    """
    client = _resolve(tenant)
    params: dict = {}
    if created_on_or_after:
        params["createdOnOrAfter"] = created_on_or_after
    data = await client.list_resource("accounting", "payments", page, page_size, params)
    return _fmt(data)


@mcp.tool()
async def list_payment_types(tenant: str, page: int = 1, page_size: int = 200) -> str:
    """List configured payment types (Cash, Check, Visa, ACH, etc.) — static config.

    When to use: resolving a paymentTypeId from a `list_payments` row.
    When NOT: small, static; cache the result rather than calling repeatedly.

    tenant: name of a configured ServiceTitan tenant (call list_tenants)
    """
    client = _resolve(tenant)
    data = await client.list_resource("accounting", "payment-types", page, page_size)
    return _fmt(data)


@mcp.tool()
async def list_inventory_bills(
    tenant: str,
    page: int = 1,
    page_size: int = 200,
    created_on_or_after: str | None = None,
) -> str:
    """List AP bills from vendors (inventory purchases, cost side).

    When to use: vendor spend analysis, AP aging.
    When NOT: for customer-facing revenue, use `list_invoices` /
    `list_payments`.

    tenant: name of a configured ServiceTitan tenant (call list_tenants)
    """
    client = _resolve(tenant)
    params: dict = {}
    if created_on_or_after:
        params["createdOnOrAfter"] = created_on_or_after
    data = await client.list_resource("accounting", "inventory-bills", page, page_size, params)
    if isinstance(data, list):
        # Live-verified: this endpoint returns a bare JSON array with no
        # page/hasMore envelope. Wrap it so _fmt emits the pagination footer
        # (hasMore is inferred from whether a full page came back).
        data = {"data": data, "page": page, "pageSize": page_size}
    return _fmt(data)


@mcp.tool()
async def list_journal_entries(
    tenant: str,
    page: int = 1,
    page_size: int = 200,
    created_on_or_after: str | None = None,
) -> str:
    """List GL journal entries posted from ServiceTitan.

    When to use: GL reconciliation against an external accounting system
    (QuickBooks, NetSuite). Bookkeeper-level detail.
    When NOT: for operational P&L questions, use reports or
    `list_invoices` / `list_payments`.

    tenant: name of a configured ServiceTitan tenant (call list_tenants)
    """
    client = _resolve(tenant)
    params: dict = {}
    if created_on_or_after:
        params["createdOnOrAfter"] = created_on_or_after
    data = await client.list_resource("accounting", "journal-entries", page, page_size, params)
    return _fmt(data)


@mcp.tool()
async def list_payment_terms(tenant: str, page: int = 1, page_size: int = 200) -> str:
    """List configured payment terms (Net 30, Due on Receipt, etc.) — static config.

    When to use: resolving paymentTermsId on an invoice.

    tenant: name of a configured ServiceTitan tenant (call list_tenants)
    """
    client = _resolve(tenant)
    data = await client.list_resource("accounting", "payment-terms", page, page_size)
    return _fmt(data)


@mcp.tool()
async def list_tax_zones(tenant: str, page: int = 1, page_size: int = 200) -> str:
    """List configured sales tax zones — static config.

    When to use: resolving a taxZoneId or auditing tax configuration.

    tenant: name of a configured ServiceTitan tenant (call list_tenants)
    """
    client = _resolve(tenant)
    data = await client.list_resource("accounting", "tax-zones", page, page_size)
    return _fmt(data)


# ═══════════════════════════════════════════════════════════════════════
#  SALES & ESTIMATES
# ═══════════════════════════════════════════════════════════════════════

@mcp.tool()
async def list_estimates(
    tenant: str,
    page: int = 1,
    page_size: int = 200,
    job_id: int | None = None,
    status: str | None = None,
    sold_after: str | None = None,
) -> str:
    """List estimates / proposals (pre-sale quotes).

    When to use: "open estimates", "estimates sold this month", or
    estimates for a given job. Status values: Open, Sold, Dismissed.
    `sold_after` (YYYY-MM-DD) is the right filter for close-rate analysis.
    When NOT: once an estimate is `Sold`, the work lives in `list_jobs`
    and the money in `list_invoices`.

    tenant: name of a configured ServiceTitan tenant (call list_tenants)
    """
    client = _resolve(tenant)
    params: dict = {}
    if job_id:
        params["jobId"] = job_id
    if status:
        params["status"] = status
    if sold_after:
        params["soldAfter"] = sold_after
    data = await client.list_resource("sales", "estimates", page, page_size, params)
    return _fmt(data)


@mcp.tool()
async def get_estimate(tenant: str, estimate_id: int) -> str:
    """Get one estimate by ID with line items.

    When to use: you need the proposed line items / options on a quote
    (often multiple Good/Better/Best tiers).
    When NOT: for totals and status, `list_estimates` is enough.

    tenant: name of a configured ServiceTitan tenant (call list_tenants)
    """
    client = _resolve(tenant)
    data = await client.get_resource("sales", "estimates", estimate_id)
    return json.dumps(data, indent=2, default=str)


# ═══════════════════════════════════════════════════════════════════════
#  DISPATCH — Appointments, Technician Shifts, Zones
# ═══════════════════════════════════════════════════════════════════════

@mcp.tool()
async def list_appointment_assignments(
    tenant: str,
    page: int = 1,
    page_size: int = 200,
    starts_on_or_after: str | None = None,
    starts_on_or_before: str | None = None,
    job_id: int | None = None,
    appointment_id: int | None = None,
) -> str:
    """List technician-to-appointment assignments (who is running which slot).

    When to use: dispatcher questions — "who's on this job" (job_id), "who ran
    this visit" (appointment_id). Always pass job_id or appointment_id; the
    unfiltered list is the tenant's whole assignment history.
    When NOT: for the appointment slot itself (time, job, customer), use
    `list_appointments`. For planned shift availability (not actual dispatch),
    use `list_technician_shifts`.

    For "tech's schedule on a date": call `list_appointments` with a start
    window, then this tool per appointment_id. `starts_on_or_after` /
    `starts_on_or_before` are not supported: ServiceTitan's assignments
    endpoint has no start-time filter and silently ignores both
    (live-verified), so passing either raises rather than returning every
    assignment.

    tenant: name of a configured ServiceTitan tenant (call list_tenants)
    """
    if starts_on_or_after or starts_on_or_before:
        raise ValueError(
            "list_appointment_assignments cannot filter by start time: "
            "ServiceTitan ignores startsOnOrAfter/startsOnOrBefore here and "
            "would return every assignment. Find appointments in the window "
            "with list_appointments, then pass appointment_id or job_id."
        )
    client = _resolve(tenant)
    params: dict = {}
    if job_id:
        params["jobId"] = job_id
    if appointment_id:
        params["appointmentIds"] = appointment_id
    data = await client.list_resource("dispatch", "appointment-assignments", page, page_size, params)
    return _fmt(data)


@mcp.tool()
async def list_technician_shifts(
    tenant: str,
    page: int = 1,
    page_size: int = 200,
    starts_on_or_after: str | None = None,
    starts_on_or_before: str | None = None,
    ends_on_or_before: str | None = None,
) -> str:
    """List scheduled shifts (planned availability blocks, not dispatch).

    When to use: capacity planning — "who's working Saturday", shift-fill
    analysis.
    When NOT: for actual on-the-day dispatch, use
    `list_appointment_assignments`. For time-clock actuals, use
    `list_activities` (timesheets).

    Dates: YYYY-MM-DD or a full ISO-8601 timestamp; times are UTC. Window a
    day with starts_on_or_after="2026-11-10" and ends_on_or_before=
    "2026-11-11T12:00:00Z" (shifts that end after midnight UTC, i.e. US
    evenings, need the later end bound). `starts_on_or_before` is not
    supported: ServiceTitan ignores every start upper bound on shifts
    (live-verified), so passing it raises; use `ends_on_or_before`.

    tenant: name of a configured ServiceTitan tenant (call list_tenants)
    """
    if starts_on_or_before:
        raise ValueError(
            "list_technician_shifts cannot bound the shift start from above: "
            "ServiceTitan ignores startsOnOrBefore/startsBefore here and would "
            "return every later shift. Use ends_on_or_before instead."
        )
    client = _resolve(tenant)
    params: dict = {}
    if starts_on_or_after:
        params["startsOnOrAfter"] = starts_on_or_after
    if ends_on_or_before:
        params["endsOnOrBefore"] = ends_on_or_before
    data = await client.list_resource("dispatch", "technician-shifts", page, page_size, params)
    return _fmt(data)


@mcp.tool()
async def get_technician_shift(tenant: str, shift_id: int) -> str:
    """Get one technician shift by numeric ID.

    When to use: you have a shift id (e.g. from `list_technician_shifts`) and
    need its type, window, technician, and timesheet-code linkage.
    When NOT: to enumerate availability, use `list_technician_shifts` with a
    date range.

    tenant: name of a configured ServiceTitan tenant (call list_tenants)
    """
    client = _resolve(tenant)
    data = await client.get_resource("dispatch", "technician-shifts", shift_id)
    return json.dumps(data, indent=2, default=str)


@mcp.tool()
async def list_zones(tenant: str, page: int = 1, page_size: int = 200) -> str:
    """List dispatch zones (geographic service areas) — static config.

    When to use: resolving zoneId from a location or technician record.
    Cache the result.

    tenant: name of a configured ServiceTitan tenant (call list_tenants)
    """
    client = _resolve(tenant)
    data = await client.list_resource("dispatch", "zones", page, page_size)
    return _fmt(data)


@mcp.tool()
async def list_non_job_appointments(
    tenant: str,
    page: int = 1,
    page_size: int = 200,
    starts_on_or_after: str | None = None,
) -> str:
    """List internal time blocks that aren't customer work (training, meetings).

    When to use: understanding why a tech's calendar is "full" without
    billable work, capacity blocked for non-revenue reasons.
    When NOT: for customer-facing appointments, use `list_appointments`.

    tenant: name of a configured ServiceTitan tenant (call list_tenants)
    """
    client = _resolve(tenant)
    params: dict = {}
    if starts_on_or_after:
        params["startsOnOrAfter"] = starts_on_or_after
    data = await client.list_resource("dispatch", "non-job-appointments", page, page_size, params)
    return _fmt(data)


@mcp.tool()
async def get_non_job_appointment(tenant: str, non_job_appointment_id: int) -> str:
    """Get one non-job (internal) appointment by numeric ID.

    When to use: you have an id (e.g. from `list_non_job_appointments`) and need
    the full time-block detail (technician, duration, timesheet code).
    When NOT: for customer-facing appointments, use `get_appointment`.

    tenant: name of a configured ServiceTitan tenant (call list_tenants)
    """
    client = _resolve(tenant)
    data = await client.get_resource("dispatch", "non-job-appointments", non_job_appointment_id)
    return json.dumps(data, indent=2, default=str)


@mcp.tool()
async def list_arrival_windows(tenant: str, page: int = 1, page_size: int = 200) -> str:
    """List arrival windows (bookable time-window templates) — static config.

    When to use: understanding the scheduling windows offered to customers
    (e.g. 9:00–11:30), resolving an arrivalWindow on a booking/appointment, or
    auditing which business units a window applies to. Cache the result.
    When NOT: for an actual scheduled slot, use `list_appointments`.

    tenant: name of a configured ServiceTitan tenant (call list_tenants)
    """
    client = _resolve(tenant)
    data = await client.list_resource("dispatch", "arrival-windows", page, page_size)
    return _fmt(data)


@mcp.tool()
async def list_teams(tenant: str, page: int = 1, page_size: int = 200) -> str:
    """List dispatch teams (technician groupings) — static config.

    When to use: resolving a teamId on a technician/shift record, org-structure
    questions ("which teams exist").

    tenant: name of a configured ServiceTitan tenant (call list_tenants)
    """
    client = _resolve(tenant)
    data = await client.list_resource("dispatch", "teams", page, page_size)
    return _fmt(data)


# Dispatch read endpoints intentionally NOT wrapped (verified against a live tenant):
#   - Real-time GPS / technician locations: `dispatch/.../gps-pings` → 404. The
#     public REST API does not expose raw GPS pings. Don't re-investigate.
#   - Capacity: `dispatch/.../capacity` is POST-only (an availability check that
#     takes a body); a GET 404s. Not a read-list — use the escape hatch with POST
#     if a capacity check is ever needed.


# ═══════════════════════════════════════════════════════════════════════
#  PRICEBOOK — Services, Materials, Equipment, Categories
# ═══════════════════════════════════════════════════════════════════════

@mcp.tool()
async def list_pricebook_services(
    tenant: str,
    page: int = 1,
    page_size: int = 200,
    active_only: bool = True,
) -> str:
    """List pricebook SERVICES (labor / diagnostic line items techs sell).

    When to use: pricebook audit ("what services are we selling"), margin
    analysis, service catalog exports. Services typically have a fixed
    price + billable time component.
    When NOT: for physical parts, use `list_pricebook_materials`; for
    replaceable units (a water heater, a furnace), use
    `list_pricebook_equipment`.

    tenant: name of a configured ServiceTitan tenant (call list_tenants)
    """
    client = _resolve(tenant)
    params: dict = {}
    if active_only:
        params["active"] = "True"
    data = await client.list_resource("pricebook", "services", page, page_size, params)
    return _fmt(data)


@mcp.tool()
async def list_pricebook_materials(
    tenant: str,
    page: int = 1,
    page_size: int = 200,
    active_only: bool = True,
) -> str:
    """List pricebook MATERIALS (consumable parts: pipe, fittings, filters).

    When to use: parts catalog audit, vendor cost reconciliation.
    When NOT: for larger replaceable units (water heaters, HVAC
    equipment), use `list_pricebook_equipment`. For labor / diagnostic
    charges, use `list_pricebook_services`.

    tenant: name of a configured ServiceTitan tenant (call list_tenants)
    """
    client = _resolve(tenant)
    params: dict = {}
    if active_only:
        params["active"] = "True"
    data = await client.list_resource("pricebook", "materials", page, page_size, params)
    return _fmt(data)


@mcp.tool()
async def list_pricebook_equipment(
    tenant: str,
    page: int = 1,
    page_size: int = 200,
    active_only: bool = True,
) -> str:
    """List pricebook EQUIPMENT (big-ticket installable units: AC, furnace, water heater).

    When to use: replacement-project catalog, installation SKU lookup.
    When NOT: for consumable parts, use `list_pricebook_materials`.

    tenant: name of a configured ServiceTitan tenant (call list_tenants)
    """
    client = _resolve(tenant)
    params: dict = {}
    if active_only:
        params["active"] = "True"
    data = await client.list_resource("pricebook", "equipment", page, page_size, params)
    return _fmt(data)


@mcp.tool()
async def list_pricebook_categories(tenant: str, page: int = 1, page_size: int = 200) -> str:
    """List pricebook categories (folder structure in the pricebook) — static config.

    When to use: resolving categoryId to a human name, or browsing the
    catalog hierarchy.

    tenant: name of a configured ServiceTitan tenant (call list_tenants)
    """
    client = _resolve(tenant)
    data = await client.list_resource("pricebook", "categories", page, page_size)
    return _fmt(data)


# ═══════════════════════════════════════════════════════════════════════
#  INVENTORY — Purchase Orders, Warehouses, Vendors, Trucks
# ═══════════════════════════════════════════════════════════════════════

@mcp.tool()
async def list_purchase_orders(
    tenant: str,
    page: int = 1,
    page_size: int = 200,
    status: str | None = None,
) -> str:
    """List purchase orders (POs to vendors for parts/equipment).

    When to use: PO aging, open PO audit. Status values: Pending, Sent,
    PartiallyReceived, Received, Canceled.
    When NOT: for the received bills, use `list_inventory_bills`.

    tenant: name of a configured ServiceTitan tenant (call list_tenants)
    """
    client = _resolve(tenant)
    params: dict = {}
    if status:
        params["status"] = status
    data = await client.list_resource("inventory", "purchase-orders", page, page_size, params)
    return _fmt(data)


@mcp.tool()
async def get_purchase_order(tenant: str, purchase_order_id: int) -> str:
    """Get one purchase order by numeric ID, with line items.

    When to use: you have a PO id (e.g. from `list_purchase_orders`) and need
    its full detail — vendor, ship-to, status, and each line (sku, quantity,
    cost, quantity received).
    When NOT: for the resulting vendor bill, use `list_inventory_bills`.

    tenant: name of a configured ServiceTitan tenant (call list_tenants)
    """
    client = _resolve(tenant)
    data = await client.get_resource("inventory", "purchase-orders", purchase_order_id)
    return json.dumps(data, indent=2, default=str)


@mcp.tool()
async def list_warehouses(tenant: str, page: int = 1, page_size: int = 200) -> str:
    """List inventory warehouses (storage locations) — static config.

    When to use: resolving warehouseId on a PO or stock record.

    tenant: name of a configured ServiceTitan tenant (call list_tenants)
    """
    client = _resolve(tenant)
    data = await client.list_resource("inventory", "warehouses", page, page_size)
    return _fmt(data)


@mcp.tool()
async def list_inventory_vendors(tenant: str, page: int = 1, page_size: int = 200) -> str:
    """List vendors / suppliers — static config.

    When to use: resolving vendorId on a PO or bill.

    tenant: name of a configured ServiceTitan tenant (call list_tenants)
    """
    client = _resolve(tenant)
    data = await client.list_resource("inventory", "vendors", page, page_size)
    return _fmt(data)


@mcp.tool()
async def list_trucks(tenant: str, page: int = 1, page_size: int = 200) -> str:
    """List trucks (mobile warehouses tied to technicians) — static config.

    When to use: fleet / rolling-stock audit, resolving truckId on an
    inventory transfer.

    tenant: name of a configured ServiceTitan tenant (call list_tenants)
    """
    client = _resolve(tenant)
    data = await client.list_resource("inventory", "trucks", page, page_size)
    return _fmt(data)


# Inventory transaction feeds. These records embed a full line-`items` array
# each, so they default to a smaller page_size than the usual 200. All four
# honor createdOnOrAfter and createdBefore (exclusive); they silently ignore
# createdOnOrBefore (live-verified), so the inclusive Python parameter is
# translated by `_created_upper_bound`.

@mcp.tool()
async def list_inventory_adjustments(
    tenant: str,
    page: int = 1,
    page_size: int = 50,
    created_on_or_after: str | None = None,
    created_on_or_before: str | None = None,
    created_before: str | None = None,
    business_unit_id: int | None = None,
    active: bool | None = None,
) -> str:
    """List inventory adjustments (manual stock quantity/value corrections).

    When to use: shrinkage / write-off analysis, reconciling counted vs booked
    stock, auditing who adjusted inventory and why. Each record carries its
    line items, costs, and the accounting batch.
    When NOT: for stock moved between locations use `list_inventory_transfers`;
    for vendor receipts use `list_inventory_receipts`.

    business_unit_id: filter to a single business unit (maps to businessUnitIds).
    Dates: YYYY-MM-DD or a full ISO-8601 timestamp (UTC).
    `created_on_or_after` is inclusive. For the upper bound prefer
    `created_before` (EXCLUSIVE, sent as-is). `created_on_or_before` is kept
    for older callers: ServiceTitan ignores an "on or before" param here, so
    a bare date is sent as `createdBefore` of the next day (the named day
    stays included). Pass only one of the two.

    tenant: name of a configured ServiceTitan tenant (call list_tenants)
    """
    client = _resolve(tenant)
    params: dict = {}
    if created_on_or_after:
        params["createdOnOrAfter"] = created_on_or_after
    _created_upper_bound(params, created_before, created_on_or_before)
    if business_unit_id is not None:
        params["businessUnitIds"] = business_unit_id
    if active is not None:
        params["active"] = active
    data = await client.list_resource("inventory", "adjustments", page, page_size, params)
    return _fmt(data)


@mcp.tool()
async def list_inventory_transfers(
    tenant: str,
    page: int = 1,
    page_size: int = 50,
    created_on_or_after: str | None = None,
    created_on_or_before: str | None = None,
    created_before: str | None = None,
    active: bool | None = None,
) -> str:
    """List inventory transfers (stock moved between locations/trucks).

    When to use: tracking parts requisitioned to a truck/job, transfer aging
    (Pending vs Received), install-requisition audits. Each record carries its
    line items and from/to locations.
    When NOT: for manual quantity corrections use `list_inventory_adjustments`;
    for vendor receipts use `list_inventory_receipts`.

    Dates: YYYY-MM-DD or a full ISO-8601 timestamp (UTC).
    `created_on_or_after` is inclusive. For the upper bound prefer
    `created_before` (EXCLUSIVE, sent as-is). `created_on_or_before` is kept
    for older callers: ServiceTitan ignores an "on or before" param here, so
    a bare date is sent as `createdBefore` of the next day (the named day
    stays included). Pass only one of the two.

    tenant: name of a configured ServiceTitan tenant (call list_tenants)
    """
    client = _resolve(tenant)
    params: dict = {}
    if created_on_or_after:
        params["createdOnOrAfter"] = created_on_or_after
    _created_upper_bound(params, created_before, created_on_or_before)
    if active is not None:
        params["active"] = active
    data = await client.list_resource("inventory", "transfers", page, page_size, params)
    return _fmt(data)


@mcp.tool()
async def list_inventory_receipts(
    tenant: str,
    page: int = 1,
    page_size: int = 50,
    created_on_or_after: str | None = None,
    created_on_or_before: str | None = None,
    created_before: str | None = None,
    business_unit_id: int | None = None,
    active: bool | None = None,
) -> str:
    """List inventory receipts (items received against purchase orders).

    When to use: matching received goods to POs, three-way-match prep,
    receiving-activity audits. Each record carries its line items, the source
    PO, vendor, and amounts.
    When NOT: for the PO itself use `list_purchase_orders`; for the resulting
    vendor bill use `list_inventory_bills`.

    business_unit_id: filter to a single business unit (maps to businessUnitIds).
    Dates: YYYY-MM-DD or a full ISO-8601 timestamp (UTC).
    `created_on_or_after` is inclusive. For the upper bound prefer
    `created_before` (EXCLUSIVE, sent as-is). `created_on_or_before` is kept
    for older callers: ServiceTitan ignores an "on or before" param here, so
    a bare date is sent as `createdBefore` of the next day (the named day
    stays included). Pass only one of the two.

    tenant: name of a configured ServiceTitan tenant (call list_tenants)
    """
    client = _resolve(tenant)
    params: dict = {}
    if created_on_or_after:
        params["createdOnOrAfter"] = created_on_or_after
    _created_upper_bound(params, created_before, created_on_or_before)
    if business_unit_id is not None:
        params["businessUnitIds"] = business_unit_id
    if active is not None:
        params["active"] = active
    data = await client.list_resource("inventory", "receipts", page, page_size, params)
    return _fmt(data)


@mcp.tool()
async def list_inventory_returns(
    tenant: str,
    page: int = 1,
    page_size: int = 50,
    created_on_or_after: str | None = None,
    created_on_or_before: str | None = None,
    created_before: str | None = None,
    active: bool | None = None,
) -> str:
    """List inventory returns (items returned to a vendor for credit).

    When to use: vendor-credit tracking, return aging (Pending vs credit
    received), reconciling returns against the originating PO/receipt. Each
    record carries its line items and return amounts.
    When NOT: for the inbound receipt use `list_inventory_receipts`; for the
    PO use `list_purchase_orders`.

    Dates: YYYY-MM-DD or a full ISO-8601 timestamp (UTC).
    `created_on_or_after` is inclusive. For the upper bound prefer
    `created_before` (EXCLUSIVE, sent as-is). `created_on_or_before` is kept
    for older callers: ServiceTitan ignores an "on or before" param here, so
    a bare date is sent as `createdBefore` of the next day (the named day
    stays included). Pass only one of the two.

    tenant: name of a configured ServiceTitan tenant (call list_tenants)
    """
    client = _resolve(tenant)
    params: dict = {}
    if created_on_or_after:
        params["createdOnOrAfter"] = created_on_or_after
    _created_upper_bound(params, created_before, created_on_or_before)
    if active is not None:
        params["active"] = active
    data = await client.list_resource("inventory", "returns", page, page_size, params)
    return _fmt(data)


# ═══════════════════════════════════════════════════════════════════════
#  CUSTOMER INTERACTIONS — Technician Ratings
# ═══════════════════════════════════════════════════════════════════════

@mcp.tool()
async def list_technician_ratings(
    tenant: str,
    page: int = 1,
    page_size: int = 200,
    technician_id: int | None = None,
    created_on_or_after: str | None = None,
    created_on_or_before: str | None = None,
    created_before: str | None = None,
) -> str:
    """List technician ratings (customer satisfaction scores per tech/job).

    When to use: technician scorecards, CSAT trends, surfacing low-rated jobs
    for follow-up.
    When NOT: for the job itself use `get_job`; for call recordings/leads use
    `list_calls`.

    technician_id: filter to one technician's ratings.
    Dates: YYYY-MM-DD or a full ISO-8601 timestamp (UTC).
    `created_on_or_after` is inclusive. For the upper bound prefer
    `created_before` (EXCLUSIVE, sent as-is). `created_on_or_before` is kept
    for older callers: ServiceTitan ignores an "on or before" param here, so
    a bare date is sent as `createdBefore` of the next day (the named day
    stays included). Pass only one of the two.

    tenant: name of a configured ServiceTitan tenant (call list_tenants)
    """
    client = _resolve(tenant)
    params: dict = {}
    if technician_id is not None:
        params["technicianId"] = technician_id
    if created_on_or_after:
        params["createdOnOrAfter"] = created_on_or_after
    _created_upper_bound(params, created_before, created_on_or_before)
    data = await client.list_resource(
        "customer-interactions", "technician-ratings", page, page_size, params
    )
    return _fmt(data)


# ═══════════════════════════════════════════════════════════════════════
#  MEMBERSHIPS — Recurring Revenue
# ═══════════════════════════════════════════════════════════════════════

@mcp.tool()
async def list_memberships(
    tenant: str,
    page: int = 1,
    page_size: int = 200,
    status: str | None = None,
) -> str:
    """List customer memberships (maintenance agreements tied to a customer).

    When to use: churn / renewal questions, revenue tied to active plans.
    Status values: Active, Expired, Canceled, Deleted, Suspended.
    When NOT: for the membership CATALOG (plan definitions), use
    `list_membership_types`. For the recurring visits scheduled under each
    membership, use `list_recurring_services`.

    tenant: name of a configured ServiceTitan tenant (call list_tenants)
    """
    client = _resolve(tenant)
    params: dict = {}
    if status:
        params["status"] = status
    data = await client.list_resource("memberships", "memberships", page, page_size, params)
    return _fmt(data)


@mcp.tool()
async def get_membership(tenant: str, membership_id: int) -> str:
    """Get one customer membership by numeric ID.

    When to use: you have a membershipId (e.g. from `list_memberships`, a
    recurring service's `membershipId`, or an invoice) and need full agreement
    detail — status, billing frequency, term dates, deferred revenue.
    When NOT: for the plan CATALOG, use `list_membership_types`.

    tenant: name of a configured ServiceTitan tenant (call list_tenants)
    """
    client = _resolve(tenant)
    data = await client.get_resource("memberships", "memberships", membership_id)
    return json.dumps(data, indent=2, default=str)


@mcp.tool()
async def list_membership_types(tenant: str, page: int = 1, page_size: int = 200) -> str:
    """List membership PLAN definitions (Gold, Silver, etc.) — static config.

    When to use: resolving membershipTypeId, auditing what plans exist.
    When NOT: for actual customer memberships, use `list_memberships`.

    tenant: name of a configured ServiceTitan tenant (call list_tenants)
    """
    client = _resolve(tenant)
    data = await client.list_resource("memberships", "membership-types", page, page_size)
    return _fmt(data)


@mcp.tool()
async def list_recurring_services(
    tenant: str,
    page: int = 1,
    page_size: int = 200,
) -> str:
    """List recurring services (tune-ups scheduled under memberships).

    When to use: "upcoming maintenance visits", tune-up schedule planning.
    When NOT: if you want the membership itself, use `list_memberships`.

    tenant: name of a configured ServiceTitan tenant (call list_tenants)
    """
    client = _resolve(tenant)
    data = await client.list_resource("memberships", "recurring-services", page, page_size)
    return _fmt(data)


@mcp.tool()
async def get_recurring_service(tenant: str, recurring_service_id: int) -> str:
    """Get one recurring service by numeric ID.

    When to use: you have a recurring-service id (e.g. from
    `list_recurring_services`) and need its full schedule detail — recurrence
    rule, location, job type, and the `membershipId` it belongs to.
    When NOT: for the parent agreement, use `get_membership`.

    tenant: name of a configured ServiceTitan tenant (call list_tenants)
    """
    client = _resolve(tenant)
    data = await client.get_resource("memberships", "recurring-services", recurring_service_id)
    return json.dumps(data, indent=2, default=str)


# ═══════════════════════════════════════════════════════════════════════
#  SETTINGS — Employees, Technicians, Business Units, Tags
# ═══════════════════════════════════════════════════════════════════════

@mcp.tool()
async def list_employees(
    tenant: str,
    page: int = 1,
    page_size: int = 200,
    active_only: bool = True,
) -> str:
    """List all employees (office staff + techs; superset of technicians).

    When to use: headcount questions, looking up anyone with a ServiceTitan
    login (CSRs, dispatchers, managers).
    When NOT: for field techs specifically (who can be dispatched on jobs),
    use `list_technicians` — it's a filtered subset with tech-only fields
    like skills and licenses.

    tenant: name of a configured ServiceTitan tenant (call list_tenants)
    """
    client = _resolve(tenant)
    params: dict = {}
    if active_only:
        params["active"] = "True"
    data = await client.list_resource("settings", "employees", page, page_size, params)
    return _fmt(data)


@mcp.tool()
async def get_employee(tenant: str, employee_id: int) -> str:
    """Get one employee by ID.

    When to use: you have an employeeId (from a job, payroll row, or
    activity) and need full contact / role / login details.

    tenant: name of a configured ServiceTitan tenant (call list_tenants)
    """
    client = _resolve(tenant)
    data = await client.get_resource("settings", "employees", employee_id)
    return json.dumps(data, indent=2, default=str)


@mcp.tool()
async def list_technicians(
    tenant: str,
    page: int = 1,
    page_size: int = 200,
    active_only: bool = True,
) -> str:
    """List field technicians (subset of employees who run jobs).

    When to use: dispatch / crew questions, "how many active techs",
    technician performance rollups.
    When NOT: for non-tech staff (CSRs, managers), use `list_employees`.

    tenant: name of a configured ServiceTitan tenant (call list_tenants)
    """
    client = _resolve(tenant)
    params: dict = {}
    if active_only:
        params["active"] = "True"
    data = await client.list_resource("settings", "technicians", page, page_size, params)
    return _fmt(data)


@mcp.tool()
async def get_technician(tenant: str, technician_id: int) -> str:
    """Get one technician by numeric ID.

    When to use: you have a technicianId (e.g. from `list_technicians`, an
    appointment assignment, or a job) and need full tech detail — skills,
    licenses, zones, rates, last-known location.
    When NOT: for non-tech staff, use `get_employee`.

    tenant: name of a configured ServiceTitan tenant (call list_tenants)
    """
    client = _resolve(tenant)
    data = await client.get_resource("settings", "technicians", technician_id)
    return json.dumps(data, indent=2, default=str)


@mcp.tool()
async def list_business_units(tenant: str, page: int = 1, page_size: int = 200) -> str:
    """List business units — top-level revenue buckets: HVAC, Plumbing, etc. — static config.

    When to use: almost always needed when slicing revenue or jobs by BU —
    BU ids show up on nearly every job, invoice, and report. Cache the
    mapping (id → name) once per session.

    tenant: name of a configured ServiceTitan tenant (call list_tenants)
    """
    client = _resolve(tenant)
    data = await client.list_resource("settings", "business-units", page, page_size)
    return _fmt(data)


@mcp.tool()
async def list_tag_types(tenant: str, page: int = 1, page_size: int = 200) -> str:
    """List tag-type definitions (color labels applied to customers/jobs/locations) — static config.

    When to use: resolving a tagTypeId to human label for filtering.

    tenant: name of a configured ServiceTitan tenant (call list_tenants)
    """
    client = _resolve(tenant)
    data = await client.list_resource("settings", "tag-types", page, page_size)
    return _fmt(data)


@mcp.tool()
async def list_user_roles(tenant: str, page: int = 1, page_size: int = 200) -> str:
    """List user-role definitions (permission groups) — static config.

    When to use: auditing who has what permission level.

    tenant: name of a configured ServiceTitan tenant (call list_tenants)
    """
    client = _resolve(tenant)
    data = await client.list_resource("settings", "user-roles", page, page_size)
    return _fmt(data)


# ═══════════════════════════════════════════════════════════════════════
#  REPORTING — Dynamic Reports
# ═══════════════════════════════════════════════════════════════════════

@mcp.tool()
async def list_report_categories(tenant: str) -> str:
    """Discover report CATEGORIES (first step in the reporting flow).

    When to use: you don't know which report to run yet. Categories are
    broad groupings (Marketing, Operations, Accounting, etc.). Each has a
    string `id` slug (e.g. "operations").
    Next step: call `list_reports_in_category(category)` with that slug to
    find a specific report.

    Rate-limit note: lives under the reporting quota (~3 req/min in this
    server). Batch reporting work together.

    tenant: name of a configured ServiceTitan tenant (call list_tenants)
    """
    client = _resolve(tenant)
    data = await client.list_resource("reporting", "report-categories", 1, 200)
    return _fmt(data)


@mcp.tool()
async def list_reports_in_category(tenant: str, category: str) -> str:
    """List reports inside one category, along with their parameter schemas.

    PREREQUISITE: call list_report_categories first to get a valid
    category slug. Do NOT guess or invent one — passing an unknown
    category causes a confusing 404 from ServiceTitan.

    When to use: you've found a category and need to know (a) which
    report_id to run and (b) what parameters that report requires.
    Read the `parameters` block carefully — parameter names and value
    types vary per report. If a parameter has an `acceptValues.dynamicSetId`,
    resolve it with `get_report_parameter_values` to get the legal values.

    If you already know the report_id, skip this and call `get_report`
    (category, report_id) — it returns one report's schema directly without
    paging the whole category.

    category: the string slug from `list_report_categories` (e.g.
      "operations", "accounting") — NOT a numeric id.

    tenant: name of a configured ServiceTitan tenant (call list_tenants)
    """
    client = _resolve(tenant)
    path = f"/reporting/v2/tenant/{client.tenant_id}/report-category/{category}/reports"
    data = await client.get(path)
    return _fmt(data)


@mcp.tool()
async def get_report(tenant: str, category: str, report_id: int) -> str:
    """Get one report's parameter schema and output fields by id.

    When to use: you already know the report's `category` slug and
    `report_id` and want its input parameters + output columns directly.
    Cheaper and more targeted than `list_reports_in_category`, which pages
    every report in the category.

    Read the returned `parameters`: each has a `name` (what you pass to
    `run_report`), `dataType`, `isArray`, and `isRequired`. When a
    parameter carries `acceptValues.dynamicSetId` (e.g. a "Filter by" /
    DateType code, or a Business Unit picker), pass that id to
    `get_report_parameter_values` to get the allowed values.

    category: the string slug from `list_report_categories` (e.g.
      "operations") — NOT a numeric id.

    tenant: name of a configured ServiceTitan tenant (call list_tenants)
    """
    client = _resolve(tenant)
    path = (
        f"/reporting/v2/tenant/{client.tenant_id}/report-category/{category}"
        f"/reports/{report_id}"
    )
    data = await client.get(path)
    return _fmt(data)


@mcp.tool()
async def get_report_parameter_values(tenant: str, dynamic_set_id: str) -> str:
    """Resolve a report parameter's allowed values (dynamic value set).

    When to use: a report parameter from `get_report` /
    `list_reports_in_category` has `acceptValues.dynamicSetId` set — that
    means its value is a code drawn from a named set, not free-form. Pass
    that id here to get the `[value, name]` pairs, then supply the chosen
    `value` to `run_report`.

    Example: `dynamic_set_id="job-date-filter-type"` →
      [[0,"Invoice Date"],[1,"Job Completion Date"], …] so a "Filter by" /
      DateType parameter can be set to 0, 1, … correctly.

    These sets are static within a session — resolve once and reuse the
    values across calls rather than re-fetching (reporting quota is tight).

    tenant: name of a configured ServiceTitan tenant (call list_tenants)
    """
    client = _resolve(tenant)
    path = f"/reporting/v2/tenant/{client.tenant_id}/dynamic-value-sets/{dynamic_set_id}"
    data = await client.get(path)
    return _fmt(data)


# ServiceTitan deprecated the synchronous report `/data` endpoint in ST-78
# (2026-07-02). `/data/query` answers inline (200) when the report finishes in
# ~10s, otherwise returns 202 + a token to poll at `data-queries/{token}`.
REPORT_QUERY_TIMEOUT_S = float(os.environ.get("ST_REPORT_QUERY_TIMEOUT_S", "600"))


def _camel_keys(d: dict) -> dict:
    return {(k[:1].lower() + k[1:]) if isinstance(k, str) else k: v for k, v in d.items()}


def _normalize_report_payload(data: dict) -> dict:
    """`/data/query` results are streamed from a blob with PascalCase keys
    (`Data`, `Fields`, `HasMore`, ...). Map them to the camelCase shape the sync
    endpoint returned so callers don't care which path served the data."""
    if not isinstance(data, dict):
        return data
    out = _camel_keys(data)
    fields = out.get("fields")
    if isinstance(fields, list):
        out["fields"] = [_camel_keys(f) if isinstance(f, dict) else f for f in fields]
    return out


async def _fetch_report_page(
    client: ServiceTitanClient,
    category: str,
    report_id: int,
    body: dict,
    page: int,
    page_size: int,
) -> dict:
    """Fetch one page of report data via the async query API.

    Polls until the query completes or REPORT_QUERY_TIMEOUT_S elapses (then
    cancels the query to free the tenant's slot and raises TimeoutError).
    Falls back to the legacy sync `/data` endpoint if `/data/query` 404s.

    Observed live (2026-09): `/data/query` ignores page/pageSize and returns the
    WHOLE result with page=1 — callers must handle that (see run_report).
    """
    base = f"/reporting/v2/tenant/{client.tenant_id}"
    report_path = f"{base}/report-category/{category}/reports/{report_id}"
    query = f"?page={page}&pageSize={page_size}&includeTotal=true"

    try:
        status, data = await client.request_with_status(
            "POST", f"{report_path}/data/query{query}", json_body=body
        )
    except httpx.HTTPStatusError as exc:
        if exc.response.status_code != 404:
            raise
        _log(f"/data/query 404 for report {report_id}; falling back to sync /data")
        return await client.post(f"{report_path}/data{query}", json_body=body)

    if status != 202:
        return _normalize_report_payload(data)

    token = data.get("token")
    if not token:
        raise RuntimeError(f"Report query returned 202 without a token: {data}")

    poll_path = f"{base}/data-queries/{token}"
    deadline = time.monotonic() + REPORT_QUERY_TIMEOUT_S
    finished = False
    attempt = 0
    try:
        while True:
            if time.monotonic() >= deadline:
                raise TimeoutError(
                    f"Report {report_id} (page {page}) did not finish within "
                    f"{REPORT_QUERY_TIMEOUT_S:.0f}s; the query was cancelled. Narrow the "
                    "date range or raise ST_REPORT_QUERY_TIMEOUT_S."
                )
            await asyncio.sleep(min(5 * 2 ** attempt, 30))
            attempt += 1
            status, data = await client.request_with_status("GET", poll_path)
            if status != 202:
                finished = True
                return _normalize_report_payload(data)
    finally:
        if not finished:
            try:
                await client.delete(poll_path)
            except Exception as exc:  # best-effort cleanup
                _log(f"Failed to cancel report query {token}: {exc}")


@mcp.tool()
async def run_report(
    tenant: str,
    report_id: int,
    category: str,
    parameters: dict | None = None,
    page: int = 1,
    page_size: int = 50,
) -> str:
    """Run a configured ServiceTitan report — LAST RESORT, slow + quota-constrained.

    When to use: pre-aggregated analytics that no typed tool can answer
    cheaply (e.g. total revenue by BU and month combined). Reports are
    the right call for exec dashboards.
    When NOT: if the question is "list X with filter Y", use the typed
    list_* tool — far faster and doesn't burn the 5/min reporting quota.

    Required flow:
      1. `list_report_categories` → pick a category (the slug goes in the
         `category` arg).
      2. `list_reports_in_category` → pick a report_id AND read its
         required parameters. (If you already know the report_id, call
         `get_report(category, report_id)` instead — it returns one
         report's schema directly.)
      3. For any parameter whose `acceptValues.dynamicSetId` is set (e.g. a
         "Filter by" / DateType code, or a Business Unit picker), call
         `get_report_parameter_values(dynamicSetId)` to get the legal value.
      4. Call this tool with parameters as a JSON object, e.g.
         `parameters={"DateType":0,"From":"2024-01-01","To":"2024-12-31","BusinessUnitIds":[1,2,3]}`

    Rate limits: reporting has its own bucket (~3 req/min). If you need
    multiple reports, space them out.

    Execution: uses ServiceTitan's async report query API. Small reports
    return immediately; long ones are polled until ready (can take minutes),
    up to ST_REPORT_QUERY_TIMEOUT_S (default 600s), after which the query is
    cancelled and an error is returned.

    tenant: name of a configured ServiceTitan tenant (call list_tenants)
    """
    if parameters is not None and not isinstance(parameters, dict):
        return "Error: 'parameters' must be a JSON object mapping report-param names to values."

    client = _resolve(tenant)

    param_map = parameters or {}
    body: dict = {
        "parameters": [
            {"name": name, "value": value} for name, value in param_map.items()
        ]
    }

    data = await _fetch_report_page(client, category, report_id, body, page, page_size)

    # The async API returns the whole report regardless of page/pageSize;
    # slice locally so inline output stays page-sized.
    rows = data.get("data")
    if isinstance(rows, list) and len(rows) > page_size:
        start = (page - 1) * page_size
        data = {
            **data,
            "data": rows[start:start + page_size],
            "page": page,
            "pageSize": page_size,
            "totalCount": len(rows),
            "hasMore": start + page_size < len(rows),
        }
    return _fmt(data)


@mcp.tool()
async def run_report_to_file(
    tenant: str,
    report_id: int,
    category: str,
    parameters: dict | None = None,
    format: str = "csv",
    output_path: str | None = None,
    output_dir: str | None = None,
    overwrite: bool = False,
    page_size: int = 5000,
) -> str:
    """Run a report and write the COMPLETE result to a file — use for big reports.

    When to use: a report returns more rows than fit in an inline reply (more
    than ~100). This auto-paginates the entire report server-side until
    `hasMore=False`, streams every row to a file, and returns only compact
    metadata (no row data, a small preview). The caller never paginates or
    transcribes rows.
    When NOT: a quick interactive peek at a small report — use `run_report`,
    which returns rows inline.

    Same report identification as `run_report` (`category`, `report_id`,
    `parameters`; see its docstring for the discovery flow). Output target:
      - `output_path`: exact destination file (you choose the name).
      - `output_dir`: directory; the file is auto-named
        `report_<id>_<from>_<to>.<ext>`.
      - neither: the `ST_OUTPUTS_DIR` env dir, else the in-repo
        `report_exports/` default.
    `output_path` and `output_dir` are mutually exclusive. By default this
    errors rather than overwrite an existing file — pass `overwrite=True` to
    replace it.

    `format`: "csv" (default, most portable) or "jsonl" (one JSON object per
    line; preserves null/boolean/numeric types better than CSV).

    Notes: large pulls take real wall-clock time under the ~3/min reporting
    quota (throttling is handled for you, just slow); each page runs as an
    async report query, polled until ready (per-page limit
    ST_REPORT_QUERY_TIMEOUT_S, default 600s). The result is a
    point-in-time snapshot; if the date window includes today the live dataset
    can shift mid-pagination — a `warning` is returned when the streamed row
    count disagrees with the report's reported total.

    tenant: name of a configured ServiceTitan tenant (call list_tenants)
    """
    if parameters is not None and not isinstance(parameters, dict):
        return "Error: 'parameters' must be a JSON object mapping report-param names to values."
    fmt = format.lower().strip()
    if fmt not in ("csv", "jsonl"):
        return "Error: 'format' must be 'csv' or 'jsonl'."

    client = _resolve(tenant)

    try:
        final = resolve_output_path(
            output_path=output_path,
            output_dir=output_dir,
            report_id=report_id,
            parameters=parameters,
            fmt=fmt,
            overwrite=overwrite,
        )
    except (ValueError, FileExistsError) as exc:
        return f"Error: {exc}"

    param_map = parameters or {}
    body: dict = {
        "parameters": [
            {"name": name, "value": value} for name, value in param_map.items()
        ]
    }

    tmp = final.with_name(final.name + ".partial")
    row_count = 0
    pages_fetched = 0
    columns: list[str] = []
    field_names: list[str] = []
    total_count_reported = None
    preview: list[dict] = []

    fh = open(tmp, "w", encoding="utf-8", newline="")
    try:
        writer = ReportFileWriter(fh, fmt)
        page = 1
        while True:
            data = await _fetch_report_page(
                client, category, report_id, body, page, page_size
            )
            if pages_fetched and data.get("page") not in (None, page):
                # Server ignored paging and re-sent page 1 (async query API
                # returns the full result); don't write duplicate rows.
                break
            rows = data.get("data", [])

            if pages_fetched == 0:
                fields = data.get("fields", []) or []
                field_names = [f.get("name") for f in fields]
                columns = [(f.get("label") or f.get("name") or "") for f in fields]
                total_count_reported = data.get("totalCount")
                writer.write_header(fields)

            writer.write_rows(rows)
            row_count += len(rows)
            pages_fetched += 1
            for row in rows:
                if len(preview) >= 5:
                    break
                preview.append(dict(zip(field_names, row)))

            has_more = data.get("hasMore")
            if has_more is None:
                # hasMore is required per ST docs; infer defensively if absent.
                has_more = len(rows) >= page_size > 0
            if not has_more:
                break
            page += 1
        fh.close()
        os.replace(tmp, final)
    except BaseException:
        fh.close()
        try:
            os.remove(tmp)
        except OSError:
            pass
        raise

    meta: dict = {
        "file_path": str(final),
        "format": fmt,
        "row_count": row_count,
        "pages_fetched": pages_fetched,
        "has_more": False,
        "report_id": report_id,
        "category": category,
        "columns": columns,
        "total_count_reported": total_count_reported,
        "preview": preview,
    }
    if total_count_reported is not None and total_count_reported != row_count:
        meta["warning"] = (
            f"Streamed {row_count} rows but the report reported "
            f"totalCount={total_count_reported}. The live dataset may have "
            f"shifted during pagination (point-in-time snapshot)."
        )
    return json.dumps(meta, indent=2, default=str)


# ═══════════════════════════════════════════════════════════════════════
#  PAYROLL
# ═══════════════════════════════════════════════════════════════════════

@mcp.tool()
async def list_payrolls(
    tenant: str,
    page: int = 1,
    page_size: int = 200,
) -> str:
    """List payroll RUNS (each payroll cycle — pay period envelope).

    When to use: entry point to payroll data — find a payrollId, then
    drill into `list_employee_payrolls` or `list_gross_pay_items`.

    tenant: name of a configured ServiceTitan tenant (call list_tenants)
    """
    client = _resolve(tenant)
    data = await client.list_resource("payroll", "payrolls", page, page_size)
    return _fmt(data)


@mcp.tool()
async def list_employee_payrolls(
    tenant: str,
    payroll_id: int,
    page: int = 1,
    page_size: int = 200,
) -> str:
    """Per-employee summary for one payroll run (gross/net, hours, taxes).

    When to use: payroll review at the employee level for a specific
    period. Requires payroll_id from `list_payrolls`.
    When NOT: for the underlying line items (each shift, bonus, tip),
    use `list_gross_pay_items`.

    tenant: name of a configured ServiceTitan tenant (call list_tenants)
    """
    client = _resolve(tenant)
    path = f"/payroll/v2/tenant/{client.tenant_id}/payrolls/{payroll_id}/employee-payrolls"
    data = await client.get(path, params={"page": page, "pageSize": page_size})
    return _fmt(data)


@mcp.tool()
async def list_gross_pay_items(
    tenant: str,
    payroll_id: int,
    employee_id: int | None = None,
    page: int = 1,
    page_size: int = 200,
) -> str:
    """List individual gross-pay line items (shift, bonus, commission, tip).

    When to use: auditing one employee's earnings composition, spiff
    verification, commission calculation.
    Tip: always pass `employee_id` when investigating one person — reduces
    result size considerably.

    tenant: name of a configured ServiceTitan tenant (call list_tenants)
    """
    client = _resolve(tenant)
    # Live-verified: payroll_id was previously never sent; ST filters on
    # `payrollIds`.
    params: dict = {"page": page, "pageSize": page_size, "payrollIds": payroll_id}
    if employee_id:
        params["employeeId"] = employee_id
    path = f"/payroll/v2/tenant/{client.tenant_id}/gross-pay-items"
    data = await client.get(path, params=params)
    return _fmt(data)


# ═══════════════════════════════════════════════════════════════════════
#  TELECOM — Calls
# ═══════════════════════════════════════════════════════════════════════

@mcp.tool()
async def list_calls(
    tenant: str,
    page: int = 1,
    page_size: int = 200,
    created_on_or_after: str | None = None,
    created_on_or_before: str | None = None,
    created_before: str | None = None,
) -> str:
    """List telecom calls (inbound/outbound phone records with recordings).

    When to use: call-center analysis, CSR QA, lead-to-call mapping,
    after-hours missed-call audits. Always pass a date range — call
    volume is typically high.
    When NOT: for the resulting booking, use `list_bookings`.

    Dates: YYYY-MM-DD or a full ISO-8601 timestamp; times are UTC.
    `created_on_or_after` is inclusive. For the upper bound prefer
    `created_before` (EXCLUSIVE, sent as-is). `created_on_or_before` is kept
    for older callers: ServiceTitan ignores an "on or before" param here, so
    a bare date is sent as `createdBefore` of the next day (the named day
    stays included). Pass only one of the two.

    tenant: name of a configured ServiceTitan tenant (call list_tenants)
    """
    if created_before and created_on_or_before:
        raise ValueError(
            "Pass only one of created_before (exclusive) or "
            "created_on_or_before (inclusive); both map to ServiceTitan's "
            "createdBefore."
        )
    client = _resolve(tenant)
    params: dict = {}
    if created_on_or_after:
        params["createdOnOrAfter"] = created_on_or_after
    if created_before:
        params["createdBefore"] = created_before
    elif created_on_or_before:
        # Live-verified: ST silently ignores `createdOnOrBefore`.
        params["createdBefore"] = _on_or_before_as_before(created_on_or_before)
    data = await client.list_resource("telecom", "calls", page, page_size, params)
    return _fmt(data)


@mcp.tool()
async def get_call(tenant: str, call_id: int) -> str:
    """Get one telecom call by numeric ID, with recording/voicemail links.

    When to use: drilling into a single call surfaced by `list_calls` — its
    recording URL, agent, campaign, and tags.
    Note: in `list_calls` rows the meaningful id is `leadCall.id` (the wrapper
    object's own top-level `id` is 0) — pass that value here.

    tenant: name of a configured ServiceTitan tenant (call list_tenants)
    """
    client = _resolve(tenant)
    data = await client.get_resource("telecom", "calls", call_id)
    return json.dumps(data, indent=2, default=str)


@mcp.tool()
async def download_call_recording(
    tenant: str,
    call_ids: list[int],
    kind: str = "recording",
    output_dir: str | None = None,
    timezone: str = "America/Chicago",
    overwrite: bool = False,
) -> str:
    """Download call recordings (or voicemails) to audio files on disk.

    When to use: getting the audio of one or more calls out of ServiceTitan,
    e.g. "download the two most recent calls" (find ids with `list_calls`,
    using each row's `leadCall.id`). Up to 50 ids per run.
    When NOT: to see a call's details or whether it has a recording, use
    `get_call`. The `recordingUrl` that `get_call` returns is a web-app link
    that needs a browser sign-in; this tool goes through the API instead.
    Audio is never returned inline.

    `kind`: "recording" (default) or "voicemail".

    Files are named `{tenant}__call__{call id}__{date}__{direction}__{kind}.{ext}`
    where `date` is the call's received date in `timezone` and `ext` comes from
    the content type (usually mp3). Destination: `output_dir`, else
    `$ST_OUTPUTS_DIR/call_recordings`, else the in-repo
    `report_exports/call_recordings`. A re-run skips files already on disk
    unless `overwrite=True`.

    Returns `files` (path, bytes, content type per call), `skipped`, and
    `errors` (calls that failed, e.g. no recording; the rest still complete).

    tenant: name of a configured ServiceTitan tenant (call list_tenants)
    """
    mode = kind.lower().strip()
    if mode not in CALL_AUDIO_KINDS:
        return f"Error: 'kind' must be one of {list(CALL_AUDIO_KINDS)}."
    ids = list(dict.fromkeys(call_ids or []))
    if not ids:
        return "Error: pass at least one id in 'call_ids'."
    if len(ids) > 50:
        return "Error: at most 50 'call_ids' per run."
    try:
        local_date("2000-01-01T00:00:00Z", timezone)
    except ValueError as exc:
        return f"Error: {exc}"

    client = _resolve(tenant)
    tenant_name = tenant.strip().lower()
    directory = resolve_call_audio_dir(output_dir)

    files: list[dict] = []
    skipped: list[dict] = []
    errors: list[dict] = []

    for call_id in ids:
        tmp = None
        try:
            data = await client.get_resource("telecom", "calls", call_id)
            call = data.get("leadCall") or data
            received = call.get("receivedOn") or call.get("createdOn")
            date = local_date(received, timezone) if received else "nodate"
            stem_name = build_call_audio_stem(
                tenant_name, call_id, date, call.get("direction"), mode
            )
            if not overwrite:
                existing = [
                    p for p in directory.glob(f"{stem_name}.*") if p.suffix != ".partial"
                ]
                if existing:
                    skipped.append({"call_id": call_id, "path": str(existing[0])})
                    continue
            content, content_type = await client.download(
                f"/telecom/v2/tenant/{client.tenant_id}/calls/{call_id}/{mode}"
            )
            final = directory / f"{stem_name}.{ext_from_content_type(content_type)}"
            tmp = final.with_name(final.name + ".partial")
            tmp.write_bytes(content)
            os.replace(tmp, final)
        except Exception as exc:
            if tmp is not None:
                try:
                    os.remove(tmp)
                except OSError:
                    pass
            errors.append({"call_id": call_id, "error": f"{type(exc).__name__}: {exc}"})
            continue
        files.append(
            {
                "call_id": call_id,
                "path": str(final),
                "bytes": len(content),
                "content_type": content_type,
            }
        )

    return json.dumps(
        {
            "directory": str(directory),
            "kind": mode,
            "files_written": len(files),
            "files": files,
            "skipped": skipped,
            "errors": errors,
        },
        indent=2,
    )


# ═══════════════════════════════════════════════════════════════════════
#  FORMS
# ═══════════════════════════════════════════════════════════════════════

@mcp.tool()
async def list_forms(tenant: str, page: int = 1, page_size: int = 200) -> str:
    """List form TEMPLATES (definitions: "Post-Install Checklist", etc.).

    When to use: form-config audit, resolving formId from a submission.
    When NOT: for actual completed forms, use `list_form_submissions`.

    Note: ServiceTitan exposes no single-record GET for forms
    (`GET /forms/.../forms/{id}` 404s), so there is no `get_form` tool.

    tenant: name of a configured ServiceTitan tenant (call list_tenants)
    """
    client = _resolve(tenant)
    data = await client.list_resource("forms", "forms", page, page_size)
    return _fmt(data)


@mcp.tool()
async def list_form_submissions(
    tenant: str,
    page: int = 1,
    page_size: int = 200,
    created_on_or_after: str | None = None,
) -> str:
    """List completed form submissions (techs filling in checklists on jobs).

    When to use: QA review — "did the tech complete the post-install
    form", compliance audits. Filter by date to stay manageable.
    When NOT: for the template definition, use `list_forms`.

    created_on_or_after: YYYY-MM-DD or ISO-8601 (UTC), inclusive. It filters
    on the submission's `submittedOn` date (sent as `submittedOnOrAfter`;
    the endpoint has no created-date filter).

    tenant: name of a configured ServiceTitan tenant (call list_tenants)
    """
    client = _resolve(tenant)
    params: dict = {}
    if created_on_or_after:
        # Live-verified: ST silently ignores `createdOnOrAfter` here.
        params["submittedOnOrAfter"] = created_on_or_after
    data = await client.list_resource("forms", "submissions", page, page_size, params)
    return _fmt(data)


@mcp.tool()
async def list_job_attachments(
    tenant: str, job_id: int, page: int = 1, page_size: int = 200
) -> str:
    """List the files attached to one job (metadata only, no image URLs).

    When to use: seeing what photos and documents exist on a job, or getting
    attachment ids and upload times. Each item has `id`, `fileName`, `title`,
    `createdOn`, `createdById`. The `fileName` prefix says where a file came
    from: `Attaches/` are uploads made on the job (field pro photos among
    them), `Images/` are pricebook/estimate stock images copied at job
    creation, `CapturedDocs/` are generated PDFs such as signed invoices.
    When NOT: to get the actual pixels. The response has no viewable URL; use
    `download_job_photos` to save the files to disk.

    tenant: name of a configured ServiceTitan tenant (call list_tenants)
    """
    client = _resolve(tenant)
    data = await client.list_resource(
        "forms", f"jobs/{job_id}/attachments", page, page_size
    )
    return _fmt(data)


async def _list_all(
    client: ServiceTitanClient,
    category: str,
    resource: str,
    params: dict | None = None,
    page_size: int = 200,
    limit: int | None = None,
) -> tuple[list[dict], bool]:
    """Page a listing to completion. Returns (items, truncated); `truncated`
    is True when `limit` cut the walk short of the full result."""
    items: list[dict] = []
    page = 1
    while True:
        data = await client.list_resource(category, resource, page, page_size, params)
        rows = data.get("data", []) or []
        items.extend(rows)
        has_more = data.get("hasMore")
        if has_more is None:
            has_more = len(rows) >= page_size > 0
        if limit is not None and len(items) >= limit:
            return items[:limit], bool(has_more) or len(items) > limit
        if not has_more or not rows:
            return items, False
        page += 1


async def _id_name_map(
    client: ServiceTitanClient, category: str, resource: str
) -> dict[int, str]:
    rows, _ = await _list_all(client, category, resource, page_size=500)
    return {r["id"]: r.get("name") or "" for r in rows if r.get("id") is not None}


@mcp.tool()
async def download_job_photos(
    tenant: str,
    job_id: int | None = None,
    completed_on_or_after: str | None = None,
    completed_before: str | None = None,
    business_unit_id: int | None = None,
    job_type_id: int | None = None,
    include: str = "field_photos",
    output_dir: str | None = None,
    timezone: str = "America/Chicago",
    overwrite: bool = False,
    max_jobs: int = 200,
) -> str:
    """Download the photos attached to completed jobs into a folder on disk.

    When to use: getting field pro photos (install "after" shots and the
    like) out of ServiceTitan as files. Two modes, pass exactly one:
      - `job_id`: one completed job.
      - `completed_on_or_after` (ISO date/datetime, UTC): every job completed
        from then on, optionally narrowed by `completed_before`,
        `business_unit_id`, and `job_type_id`. Stops at `max_jobs` and
        reports `truncated: true` if more matched.
    When NOT: to see what is attached without downloading, use
    `list_job_attachments`. This tool does not return images inline and does
    not pick a before or after shot; nothing in ServiceTitan marks them.

    `include`: "field_photos" (default: images uploaded on the job),
    "images" (also the pricebook/estimate stock images), or "all" (also PDFs
    and other documents).

    Files are named
    `{tenant}__{business unit}__{job type}__{job number}__{date}__{seq}_{attachment id}.{ext}`
    where `date` is the completed date in `timezone` and `seq` numbers the
    job's selected files in upload order. Names are deterministic, so a
    re-run skips files already on disk unless `overwrite=True`. Destination:
    `output_dir`, else `$ST_OUTPUTS_DIR/job_photos`, else the in-repo
    `report_exports/job_photos`. Each written file also appends a line to
    `manifest.jsonl` there, including the attachment's upload time.

    Returns counts plus `jobs_without_files` (job ids that had nothing
    matching `include`) and `errors` (files that failed; the rest of the run
    still completes).

    tenant: name of a configured ServiceTitan tenant (call list_tenants)
    """
    if (job_id is None) == (completed_on_or_after is None):
        return (
            "Error: pass exactly one of 'job_id' (single job) or "
            "'completed_on_or_after' (batch by completed date)."
        )
    if job_id is not None and (
        completed_before or business_unit_id is not None or job_type_id is not None
    ):
        return (
            "Error: 'completed_before', 'business_unit_id', and 'job_type_id' "
            "apply only to batch mode; omit them when passing 'job_id'."
        )
    mode = include.lower().strip()
    if mode not in INCLUDE_MODES:
        return f"Error: 'include' must be one of {list(INCLUDE_MODES)}."
    if max_jobs < 1:
        return "Error: 'max_jobs' must be at least 1."
    try:
        local_date("2000-01-01T00:00:00Z", timezone)
    except ValueError as exc:
        return f"Error: {exc}"

    client = _resolve(tenant)
    tenant_name = tenant.strip().lower()

    truncated = False
    if job_id is not None:
        job = await client.get_resource("jpm", "jobs", job_id)
        if not job.get("completedOn"):
            return f"Error: job {job_id} is not completed (no completedOn)."
        jobs = [job]
    else:
        params: dict = {
            "jobStatus": "Completed",
            "completedOnOrAfter": completed_on_or_after,
        }
        if completed_before:
            params["completedBefore"] = completed_before
        if business_unit_id is not None:
            params["businessUnitId"] = business_unit_id
        if job_type_id is not None:
            params["jobTypeId"] = job_type_id
        jobs, truncated = await _list_all(
            client, "jpm", "jobs", params, limit=max_jobs
        )

    bu_names = await _id_name_map(client, "settings", "business-units")
    job_type_names = await _id_name_map(client, "jpm", "job-types")

    directory = resolve_photo_dir(output_dir)
    manifest_path = directory / "manifest.jsonl"

    jobs_with_files = 0
    jobs_without_files: list = []
    files_written = 0
    files_skipped = 0
    bytes_written = 0
    errors: list[dict] = []

    for job in jobs:
        jid = job.get("id")
        completed_on = job.get("completedOn")
        if not completed_on:
            errors.append({"job_id": jid, "error": "job has no completedOn"})
            continue
        bu_id = job.get("businessUnitId")
        jt_id = job.get("jobTypeId")
        bu_name = bu_names.get(bu_id) or f"BU{bu_id}"
        job_type_name = job_type_names.get(jt_id) or f"JT{jt_id}"
        date = local_date(completed_on, timezone)

        attachments, _ = await _list_all(
            client, "forms", f"jobs/{jid}/attachments"
        )
        chosen = sorted(
            (a for a in attachments if selected(classify(a.get("fileName")), mode)),
            key=lambda a: (a.get("createdOn") or "", a.get("id") or 0),
        )
        if not chosen:
            jobs_without_files.append(jid)
            continue
        jobs_with_files += 1

        for seq, att in enumerate(chosen, start=1):
            att_id = att.get("id")
            stem = build_stem(
                tenant_name, bu_name, job_type_name,
                job.get("jobNumber") or jid, date, seq, att_id,
            )
            # Extensionless names (some `Images/` files) only get an extension
            # from the download's content type, so match those by stem.
            ext = file_ext(att.get("fileName"))
            if not overwrite:
                if ext:
                    exists = (directory / f"{stem}.{ext}").exists()
                else:
                    exists = any(
                        p.suffix != ".partial" for p in directory.glob(f"{stem}.*")
                    )
                if exists:
                    files_skipped += 1
                    continue

            tmp = None
            try:
                content, content_type = await client.download(
                    f"/forms/v2/tenant/{client.tenant_id}/jobs/attachment/{att_id}"
                )
                final = directory / f"{stem}.{ext or ext_from_content_type(content_type)}"
                tmp = final.with_name(final.name + ".partial")
                tmp.write_bytes(content)
                os.replace(tmp, final)
            except Exception as exc:
                if tmp is not None:
                    try:
                        os.remove(tmp)
                    except OSError:
                        pass
                errors.append(
                    {
                        "job_id": jid,
                        "attachment_id": att_id,
                        "error": f"{type(exc).__name__}: {exc}",
                    }
                )
                continue

            files_written += 1
            bytes_written += len(content)
            with open(manifest_path, "a", encoding="utf-8") as mf:
                mf.write(
                    json.dumps(
                        {
                            "tenant": tenant_name,
                            "job_id": jid,
                            "job_number": job.get("jobNumber"),
                            "business_unit_id": bu_id,
                            "business_unit": bu_name,
                            "job_type_id": jt_id,
                            "job_type": job_type_name,
                            "completed_on": completed_on,
                            "attachment_id": att_id,
                            "attachment_created_on": att.get("createdOn"),
                            "file_name": att.get("fileName"),
                            "title": att.get("title"),
                            "saved_as": final.name,
                            "bytes": len(content),
                        },
                        default=str,
                    )
                    + "\n"
                )

    return json.dumps(
        {
            "output_dir": str(directory),
            "manifest_path": str(manifest_path),
            "include": mode,
            "timezone": timezone,
            "jobs_matched": len(jobs),
            "jobs_with_files": jobs_with_files,
            "jobs_without_files": jobs_without_files,
            "files_written": files_written,
            "files_skipped_existing": files_skipped,
            "bytes_written": bytes_written,
            "errors": errors,
            "truncated": truncated,
        },
        indent=2,
        default=str,
    )


# ═══════════════════════════════════════════════════════════════════════
#  MARKETING — Campaigns
# ═══════════════════════════════════════════════════════════════════════

@mcp.tool()
async def list_campaigns(tenant: str, page: int = 1, page_size: int = 200) -> str:
    """List marketing campaigns (the source attribution for jobs/leads) — static config.

    When to use: resolving campaignId on a job or lead to the channel
    name, or enumerating what channels exist. Small and static — cache it.
    When NOT: for spend data, use `list_campaign_costs`.

    page_size is passed through to ServiceTitan. Trust the `hasMore=…` footer
    over the item count when deciding whether you've seen every campaign.

    tenant: name of a configured ServiceTitan tenant (call list_tenants)
    """
    client = _resolve(tenant)
    data = await client.list_resource("marketing", "campaigns", page, page_size)
    return _fmt(data)


@mcp.tool()
async def list_campaign_costs(
    tenant: str,
    page: int = 1,
    page_size: int = 200,
    campaign_id: int | None = None,
) -> str:
    """List marketing campaign COSTS (spend per campaign per period).

    When to use: CPL / ROAS / marketing-efficiency questions. Pair with
    `list_invoices` filtered by campaign for revenue side.
    Always pass `campaign_id` when investigating one channel.

    tenant: name of a configured ServiceTitan tenant (call list_tenants)
    """
    client = _resolve(tenant)
    params: dict = {}
    if campaign_id:
        params["campaignId"] = campaign_id
    data = await client.list_resource("marketing", "costs", page, page_size, params)
    return _fmt(data)


# ═══════════════════════════════════════════════════════════════════════
#  MARKETING REPUTATION — Reviews
# ═══════════════════════════════════════════════════════════════════════

@mcp.tool()
async def list_reviews(
    tenant: str,
    page: int = 1,
    page_size: int = 200,
    from_date: str | None = None,
    to_date: str | None = None,
    created_on_or_after: str | None = None,
    created_before: str | None = None,
    from_rating: float | None = None,
    to_rating: float | None = None,
    technician_ids: list[int] | None = None,
    campaign_ids: list[int] | None = None,
    location_ids: list[int] | None = None,
    sources: list[str] | None = None,
) -> str:
    """List online customer reviews (Google etc.) from Marketing Reputation.

    Each row has the rating, review text, platform, publish date, the
    business's reply, and — when ServiceTitan matched the review to a job —
    jobId, technicianId/technicianFullName, businessUnitId and customerId.
    Many older reviews are unmatched (those fields are null).

    When to use: technician coaching (reviews per tech, low-rating audits),
    campaign or location review analysis, review-volume trends.
    When NOT: for post-job survey scores, use `list_technician_ratings`.

    from_date / to_date: review publish window (ISO 8601 date-time).
    created_on_or_after / created_before: when the review was imported into
        ServiceTitan (not when it was published).
    from_rating / to_rating: inclusive star-rating bounds, e.g. 1 and 2
        for negative reviews.
    technician_ids / campaign_ids / location_ids: match any of the IDs.
        Unmatched reviews are excluded once one of these is set.
    sources: review platforms, e.g. ["Google"].

    tenant: name of a configured ServiceTitan tenant (call list_tenants)
    """
    client = _resolve(tenant)
    params: dict = {}
    if from_date:
        params["fromDate"] = from_date
    if to_date:
        params["toDate"] = to_date
    if created_on_or_after:
        params["createdOnOrAfter"] = created_on_or_after
    if created_before:
        params["createdBefore"] = created_before
    if from_rating is not None:
        params["fromRating"] = from_rating
    if to_rating is not None:
        params["toRating"] = to_rating
    # Array params must be repeated keys (?technicianIds=1&technicianIds=2);
    # ServiceTitan rejects a comma-joined value with a 400. httpx repeats
    # the key for list values.
    if technician_ids:
        params["technicianIds"] = list(technician_ids)
    if campaign_ids:
        params["campaignIds"] = list(campaign_ids)
    if location_ids:
        params["locationIds"] = list(location_ids)
    if sources:
        params["sources"] = list(sources)
    data = await client.list_resource(
        "marketingreputation", "reviews", page, page_size, params
    )
    return _fmt(data)


# ═══════════════════════════════════════════════════════════════════════
#  EQUIPMENT SYSTEMS
# ═══════════════════════════════════════════════════════════════════════

@mcp.tool()
async def list_installed_equipment(
    tenant: str,
    page: int = 1,
    page_size: int = 200,
    location_id: int | None = None,
    location_ids: list[int] | None = None,
) -> str:
    """List equipment installed at customer locations (serial numbers, install dates).

    When to use: "what equipment is at this customer's home", warranty
    lookups, replacement-age targeting. Always filter by location when
    you can: `location_id` for one location, `location_ids` for many.
    `location_ids` fetches equipment for a whole batch of locations in one
    call, so do NOT call this once per location. Both may be passed; they
    are combined. Each row carries its `locationId`, so results can be
    grouped back per location.
    When NOT: for pricebook definitions (what we sell), use
    `list_pricebook_equipment`.

    tenant: name of a configured ServiceTitan tenant (call list_tenants)
    """
    client = _resolve(tenant)
    params: dict = {}
    # ServiceTitan honors only the plural `locationIds` (comma-separated);
    # a singular `locationId` is silently ignored and returns every row.
    ids: list[int] = []
    for i in ([location_id] if location_id else []) + list(location_ids or []):
        if i not in ids:
            ids.append(i)
    if ids:
        params["locationIds"] = ",".join(str(i) for i in ids)
    data = await client.list_resource("equipmentsystems", "installed-equipment", page, page_size, params)
    return _fmt(data)


# ═══════════════════════════════════════════════════════════════════════
#  TASK MANAGEMENT
# ═══════════════════════════════════════════════════════════════════════

@mcp.tool()
async def list_tasks(
    tenant: str,
    page: int = 1,
    page_size: int = 200,
) -> str:
    """List internal tasks (the follow-up/todo module, not field jobs).

    When to use: office follow-up audit — "callbacks owed", "open
    complaints to resolve".
    When NOT: for actual field work, use `list_jobs`. These are separate
    entities with a separate lifecycle.

    tenant: name of a configured ServiceTitan tenant (call list_tenants)
    """
    client = _resolve(tenant)
    data = await client.list_resource("taskmanagement", "tasks", page, page_size)
    return _fmt(data)


# ═══════════════════════════════════════════════════════════════════════
#  TIMESHEETS
# ═══════════════════════════════════════════════════════════════════════

@mcp.tool()
async def list_activities(
    tenant: str,
    page: int = 1,
    page_size: int = 200,
    starts_on_or_after: str | None = None,
) -> str:
    """List tech timesheet activities (drive time, job time, breaks — actual clock).

    When to use: labor cost analysis, tech productivity (wrench time /
    drive time ratio), timesheet audits.
    When NOT: for the SCHEDULED shifts, use `list_technician_shifts`.
    For payroll-level aggregates, use `list_gross_pay_items`.

    tenant: name of a configured ServiceTitan tenant (call list_tenants)
    """
    client = _resolve(tenant)
    params: dict = {}
    if starts_on_or_after:
        params["startsOnOrAfter"] = starts_on_or_after
    data = await client.list_resource("timesheets", "activities", page, page_size, params)
    return _fmt(data)


@mcp.tool()
async def list_activity_categories(tenant: str, page: int = 1, page_size: int = 200) -> str:
    """List timesheet activity categories (Drive, Job, Break, Training) — static config.

    When to use: resolving activityCategoryId to a human label.

    tenant: name of a configured ServiceTitan tenant (call list_tenants)
    """
    client = _resolve(tenant)
    data = await client.list_resource("timesheets", "activity-categories", page, page_size)
    return _fmt(data)


# ═══════════════════════════════════════════════════════════════════════
#  BUNDLED LOOKUPS
# ═══════════════════════════════════════════════════════════════════════

# Static-config lookup tables, keyed by short kind name → (category, resource)
# tuples accepted by client.list_resource. Keep in sync with bullet #6 of the
# server instructions and the static-config tool docstrings.
_LOOKUP_KINDS: dict[str, tuple[str, str]] = {
    "business_units": ("settings", "business-units"),
    "job_types": ("jpm", "job-types"),
    "zones": ("dispatch", "zones"),
    "warehouses": ("inventory", "warehouses"),
    "payment_types": ("accounting", "payment-types"),
    "tax_zones": ("accounting", "tax-zones"),
    "payment_terms": ("accounting", "payment-terms"),
    "membership_types": ("memberships", "membership-types"),
    "tag_types": ("settings", "tag-types"),
    "activity_categories": ("timesheets", "activity-categories"),
    "pricebook_categories": ("pricebook", "categories"),
    "inventory_vendors": ("inventory", "vendors"),
    "trucks": ("inventory", "trucks"),
    "user_roles": ("settings", "user-roles"),
    "campaigns": ("marketing", "campaigns"),
    "call_reasons": ("jbce", "call-reasons"),
}

# Per-(tenant, kind) cache for the lookup resource. These tables are static
# config — re-fetching them on every read defeats the whole point of exposing
# them as resources. Tests reach into this dict directly to assert cache
# behavior; keep its shape stable.
_RESOURCE_CACHE_TTL_SECONDS = 3600
_resource_cache: dict[tuple[str, str], tuple[float, str]] = {}


def _resource_cache_get(tenant: str, kind: str) -> str | None:
    entry = _resource_cache.get((tenant, kind))
    if entry is None:
        return None
    expires_at, payload = entry
    if time.monotonic() >= expires_at:
        _resource_cache.pop((tenant, kind), None)
        return None
    return payload


def _resource_cache_put(tenant: str, kind: str, payload: str) -> None:
    _resource_cache[(tenant, kind)] = (
        time.monotonic() + _RESOURCE_CACHE_TTL_SECONDS,
        payload,
    )


@mcp.tool()
async def get_lookup_tables(
    tenant: str,
    kinds: list[str] | None = None,
    page_size: int = 200,
) -> str:
    """Fetch multiple static lookup tables in one round trip — static config.

    When to use: at the start of a session when you need to resolve IDs
    across several lookup tables (business unit, job type, zone, etc.).
    Replaces 5–10 sequential `list_*` calls with a single fan-out. Cache
    the result and reuse the IDs for the rest of the conversation — these
    tables rarely change.
    When NOT: when you only need one specific table — call the matching
    `list_*` tool directly. When you need filters (e.g. campaigns by date)
    — this tool always pulls the first `page_size` rows unfiltered.

    kinds: subset of {business_units, job_types, zones, warehouses,
        payment_types, tax_zones, payment_terms, membership_types,
        tag_types, activity_categories, pricebook_categories,
        inventory_vendors, trucks, user_roles, campaigns, call_reasons}.
        Defaults to the full set when omitted. call_reasons are the
        Job Booking reasons a CSR picks for a call that did not book.

    tenant: name of a configured ServiceTitan tenant (call list_tenants)
    """
    client = _resolve(tenant)
    requested = list(kinds) if kinds else list(_LOOKUP_KINDS)
    unknown = [k for k in requested if k not in _LOOKUP_KINDS]
    if unknown:
        return json.dumps(
            {
                "error": f"unknown kinds: {unknown}",
                "valid_kinds": sorted(_LOOKUP_KINDS),
            },
            indent=2,
        )

    async def _fetch(kind: str) -> tuple[str, dict | Exception]:
        category, resource = _LOOKUP_KINDS[kind]
        try:
            data = await client.list_resource(category, resource, 1, page_size)
            return kind, data
        except Exception as exc:
            return kind, exc

    results = await asyncio.gather(*(_fetch(k) for k in requested))

    out: dict = {}
    for kind, data in results:
        if isinstance(data, Exception):
            out[kind] = {"error": f"{type(data).__name__}: {data}"}
            continue
        items = data.get("data", []) if isinstance(data, dict) else []
        total = data.get("totalCount") if isinstance(data, dict) else None
        out[kind] = {
            "count": len(items),
            "totalCount": total if total is not None else "unknown",
            "items": items,
        }
    out["_meta"] = {
        "kinds_fetched": requested,
        "note": (
            f"Bundled {len(requested)} lookup table(s) in one call. These "
            "tables are static config — cache these IDs for the rest of "
            "the conversation instead of re-fetching."
        ),
    }
    return json.dumps(out, indent=2, default=str)


@mcp.resource(
    "servicetitan://tenants",
    name="ServiceTitan tenants",
    description="Configured tenant names — names only, no IDs or secrets.",
    mime_type="application/json",
)
def resource_tenants() -> str:
    """Static blob of configured tenant names.

    Mirrors `list_tenants` so clients that auto-prefetch resources avoid
    spending the bootstrap tool call.
    """
    return json.dumps({"tenants": tenant_names()}, indent=2)


@mcp.resource(
    "servicetitan://lookups/{tenant}/{kind}",
    name="ServiceTitan static lookup table",
    description=(
        "One static-config lookup table for a tenant. `kind` is one of: "
        "business_units, job_types, zones, warehouses, payment_types, "
        "tax_zones, payment_terms, membership_types, tag_types, "
        "activity_categories, pricebook_categories, inventory_vendors, "
        "trucks, user_roles, campaigns, call_reasons. Cached server-side "
        "per (tenant, "
        "kind) for one hour."
    ),
    mime_type="application/json",
)
async def resource_lookup(tenant: str, kind: str) -> str:
    """Read one static lookup table for `tenant`.

    On cache hit, returns the cached JSON without touching the API. On
    miss, fetches via `client.list_resource(...)` with the same per-tenant
    rate-limit machinery the tools use, caches the result, and returns it.
    """
    tenant_key = tenant.strip().lower()
    if kind not in _LOOKUP_KINDS:
        return json.dumps(
            {
                "error": f"unknown kind: {kind!r}",
                "valid_kinds": sorted(_LOOKUP_KINDS),
            },
            indent=2,
        )

    cached = _resource_cache_get(tenant_key, kind)
    if cached is not None:
        return cached

    client = _resolve(tenant_key)
    category, resource = _LOOKUP_KINDS[kind]
    data = await client.list_resource(category, resource, 1, 200)
    items = data.get("data", []) if isinstance(data, dict) else []
    payload = json.dumps(
        {"tenant": tenant_key, "kind": kind, "items": items},
        indent=2,
        default=str,
    )
    _resource_cache_put(tenant_key, kind, payload)
    return payload


# ═══════════════════════════════════════════════════════════════════════
#  GENERIC / POWER-USER
# ═══════════════════════════════════════════════════════════════════════

@mcp.tool()
async def export_feed(
    tenant: str,
    category: str,
    feed: str,
    from_token: str | None = None,
    include_recent_changes: bool = False,
) -> str:
    """Bulk-export an entire ServiceTitan feed via continuation tokens (cheap on quota).

    When to use: syncing or scanning an ENTIRE table (every customer/job/invoice),
    a full initial pull, or catching incremental changes since a date. Export
    feeds hit the MAIN API (30 rps) — far cheaper than reporting and cheaper than
    deep page-walking a list_* tool.
    When NOT: for a filtered slice ("jobs for customer X") use the typed list_*
    tool — export feeds do not filter, they stream the whole feed. For
    pre-aggregated analytics use run_report. For a whole-feed or since-a-date
    pull of more than a page or two, use export_feed_to_file, which walks every
    page to a file and returns only metadata.

    PAGING (different from list_* tools): omit from_token to start at the
    beginning, or pass a date "YYYY-MM-DD". Each response footer shows
    continueFrom; if hasMore=True call again IMMEDIATELY with that token as
    from_token. hasMore=False = caught up — STOP; wait 5–10 min for later changes.

    category + feed: API module slug and feed path within it. Available feeds:
        crm: bookings, customers, customers/contacts, leads, locations, locations/contacts
        jpm: jobs, appointments, projects, job-canceled-logs, job-notes,
             project-notes, job-history
        accounting: invoices, invoice-items, payments, inventory-bills
        sales: estimates
        memberships: memberships, membership-types, recurring-services,
             recurring-service-types, recurring-service-events,
             invoice-templates, membership-status-changes
        payroll: jobs/splits, jobs/timesheets, payroll-adjustments, activity-codes,
             timesheet-codes, gross-pay-items, payroll-settings
        pricebook: categories, services, materials, equipment
        inventory: adjustments, purchase-orders, receipts, returns, transfers
        settings: employees, technicians, business-units, tag-types
        dispatch: appointment-assignments
        customer-interactions: technician-ratings
        service-agreements: service-agreements
        equipmentsystems: installed-equipment, equipment-systems
        timesheets: activities, activity-categories, activity-types
        telecom: calls
    from_token: continueFrom token from a prior response, OR a start date
        "YYYY-MM-DD". Omit to start from the beginning.
    include_recent_changes: true delivers recent changes faster but may duplicate
        items across calls — dedupe by record id if set.

    tenant: name of a configured ServiceTitan tenant (call list_tenants)
    """
    client = _resolve(tenant)
    data = await client.export_resource(
        category, feed, from_token, include_recent_changes
    )
    return _fmt_export(data)


@mcp.tool()
async def export_feed_to_file(
    tenant: str,
    category: str,
    feed: str,
    from_token: str | None = None,
    format: str = "jsonl",
    fields: list[str] | None = None,
    output_path: str | None = None,
    output_dir: str | None = None,
    overwrite: bool = False,
    include_recent_changes: bool = False,
    max_pages: int | None = None,
) -> str:
    """Walk an ENTIRE export feed to a file and return only metadata.

    When to use: a whole-feed pull or a since-a-date pull ("every job changed
    since 2026-01-01"), or anything over a page or two of export_feed. This
    follows continueFrom tokens server-side until hasMore=False, streams every
    record to a file, and returns compact metadata with a 3-record preview. The
    caller never walks tokens or sees the rows in context.
    When NOT: a quick peek at one page of a feed, use export_feed. A filtered
    slice ("jobs for customer X"), use the typed list_* tool; feeds do not
    filter. Pre-aggregated analytics, use run_report.

    category + feed: same catalog as export_feed (see its docstring for the
        full list), e.g. jpm/jobs, crm/customers, crm/customers/contacts,
        crm/locations, memberships/memberships,
        memberships/membership-status-changes.
    from_token: a start date "YYYY-MM-DD", or the continue_from token a prior
        call returned (to resume or to pick up later changes). Omit to start
        at the beginning of the feed.
    format: "jsonl" (default; one record per line, as returned) or "csv"
        (only with `fields`; nested values become compact JSON text).
    fields: optional list of keys to keep, dotted paths allowed for nested
        objects ("address.zip"). A missing key gives null (JSONL) or an empty
        cell (CSV). Output keys and CSV headers are the paths as given.
    Output target: `output_path` (exact file) or `output_dir` (auto-named
        `feed_<category>_<feed>_<start>.<ext>`, where start is the date,
        `full`, or `resume`); neither = the ST_OUTPUTS_DIR env dir, else the
        in-repo `report_exports/`. Mutually exclusive. Errors rather than
        overwrite an existing file unless overwrite=True.
    include_recent_changes: faster delivery of recent changes, but records may
        repeat across pages; dedupe by id if set.
    max_pages: stop after this many pages (continue_from lets you resume).

    Result: file_path, format, row_count, pages_fetched, continue_from,
    caught_up, stopped_reason ("caught_up", "max_pages", or
    "token_did_not_advance" if a page said hasMore=True without a new token),
    columns, preview.

    tenant: name of a configured ServiceTitan tenant (call list_tenants)
    """
    fmt = (format or "").lower().strip()
    if fmt not in FEED_FORMATS:
        return f"Error: 'format' must be one of {', '.join(FEED_FORMATS)}."
    if fields is not None and (
        not isinstance(fields, list)
        or not all(isinstance(f, str) and f for f in fields)
    ):
        return "Error: 'fields' must be a list of non-empty key names (dotted paths allowed)."
    if fmt == "csv" and not fields:
        return (
            "Error: format='csv' needs `fields`. Export records are nested "
            "objects with no fixed column set; choose the columns, or use "
            "format='jsonl'."
        )
    if max_pages is not None and max_pages < 1:
        return "Error: 'max_pages' must be at least 1."

    client = _resolve(tenant)

    try:
        final = resolve_feed_output_path(
            output_path=output_path,
            output_dir=output_dir,
            category=category,
            feed=feed,
            from_token=from_token,
            fmt=fmt,
            overwrite=overwrite,
        )
    except (ValueError, FileExistsError) as exc:
        return f"Error: {exc}"

    tmp = final.with_name(final.name + ".partial")
    row_count = 0
    pages_fetched = 0
    columns: list[str] = list(fields) if fields else []
    preview: list = []
    token = from_token or None
    continue_from = token
    stopped_reason = "caught_up"

    fh = open(tmp, "w", encoding="utf-8", newline="")
    try:
        writer = FeedFileWriter(fh, fmt, fields)
        while True:
            data = await client.export_resource(
                category, feed, token, include_recent_changes
            )
            if not isinstance(data, dict):
                data = {}
            records = data.get("data") or []
            selected = writer.write_records(records)
            row_count += len(records)
            pages_fetched += 1
            if not columns and records and isinstance(records[0], dict):
                columns = list(records[0].keys())
            for rec in selected:
                if len(preview) >= 3:
                    break
                preview.append(rec)

            has_more = bool(data.get("hasMore", False))
            next_token = data.get("continueFrom")
            if next_token:
                continue_from = next_token
            if not has_more:
                stopped_reason = "caught_up"
                break
            if not next_token or next_token == token:
                stopped_reason = "token_did_not_advance"
                break
            token = next_token
            if max_pages is not None and pages_fetched >= max_pages:
                stopped_reason = "max_pages"
                break
        fh.close()
        os.replace(tmp, final)
    except BaseException:
        fh.close()
        try:
            os.remove(tmp)
        except OSError:
            pass
        raise

    meta = {
        "file_path": str(final),
        "format": fmt,
        "row_count": row_count,
        "pages_fetched": pages_fetched,
        "continue_from": continue_from,
        "caught_up": stopped_reason == "caught_up",
        "stopped_reason": stopped_reason,
        "columns": columns,
        "preview": preview,
    }
    return json.dumps(meta, separators=(",", ":"), default=str)


@mcp.tool()
async def servicetitan_api_call(
    tenant: str,
    method: str,
    path: str,
    query_params: dict | None = None,
    body: dict | list | None = None,
) -> str:
    """ESCAPE HATCH: raw HTTP call to any ServiceTitan API endpoint.

    When to use: the typed tools above don't cover what you need —
    unusual search params, POST/PATCH/PUT writes, or endpoints from the
    ST docs that aren't wrapped here (e.g. `/crm/v2/tenant/{tenant_id}/
    customers/{id}/contacts`, scheduling booking conversions, etc.).
    When NOT: for anything a typed tool already covers — typed tools
    validate params, return clean JSON, and the docstring tells the LLM
    when to use them. Reach for this only after checking.

    Args:
      method: GET | POST | PATCH | PUT
      path: full API path starting with /. Use the literal string
            `{tenant_id}` as a placeholder — it's substituted at runtime.
            Example: `/crm/v2/tenant/{tenant_id}/customers?phone=555-0100`
      query_params: JSON object of query params, e.g. `{"pageSize":100}`
      body: JSON object (or array) for POST/PATCH/PUT request body

    Still goes through the same rate-limit + retry layer as typed tools
    (including the reporting bucket for `/reporting/*` paths).

    tenant: name of a configured ServiceTitan tenant (call list_tenants)
    """
    if query_params is not None and not isinstance(query_params, dict):
        return "Error: 'query_params' must be a JSON object."
    if body is not None and not isinstance(body, (dict, list)):
        return "Error: 'body' must be a JSON object or array."

    client = _resolve(tenant)
    resolved_path = path.replace("{tenant_id}", client.tenant_id)

    method_upper = method.upper()
    if method_upper == "GET":
        data = await client.get(resolved_path, params=query_params)
    elif method_upper == "POST":
        data = await client.post(resolved_path, json_body=body, params=query_params)
    elif method_upper == "PATCH":
        data = await client.patch(resolved_path, json_body=body, params=query_params)
    elif method_upper == "PUT":
        data = await client.put(resolved_path, json_body=body, params=query_params)
    else:
        return f"Unsupported method: {method}. Use GET, POST, PATCH, or PUT."
    return _fmt(data)


# ═══════════════════════════════════════════════════════════════════════
#  ENTRYPOINT
# ═══════════════════════════════════════════════════════════════════════

def main():
    """Run the MCP server. Transport comes from MCP_TRANSPORT (default stdio).

    Set MCP_TRANSPORT=sse (or streamable-http) for HTTP deployments, as the
    Dockerfile does. An unknown value is rejected by FastMCP.run.
    """
    transport = os.environ.get("MCP_TRANSPORT", "").strip().lower() or "stdio"
    mcp.run(transport=transport)


if __name__ == "__main__":
    main()
