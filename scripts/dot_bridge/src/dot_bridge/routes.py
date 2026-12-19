# SPDX-License-Identifier: 0BSD
"""Dispatch metadata shared by HTTP handlers and the reference."""

from typing import NamedTuple


class Route(NamedTuple):
    method: str
    path: str
    handler: str
    behavior: str
    access: str = "principal"


ROUTES = (
    Route("GET", "/healthz", "health", "Public liveness, managed and challenge fields conditional", "public"),
    Route("GET", "/readyz", "_handle_ready", "Local readiness snapshot", "principal"),
    Route("GET", "/mcp", "probe", "Probe only. 405 with Allow POST, DELETE or 404 for an unknown session", "principal"),
    Route("POST", "/mcp", "_handle_mcp", "JSON-RPC, optional session and SSE progress", "principal"),
    Route("DELETE", "/mcp", "_delete_session", "End matching session with 202 or fail with 404", "principal"),
    Route("GET", "/v1/models", "_handle_v1_models", "Catalog", "principal"),
    Route("GET", "/v1/codex/models", "_handle_v1_codex_models", "Native picker", "principal"),
    Route("GET", "/v1/codex/models/all", "_handle_v1_codex_models", "Force hidden models visible", "principal"),
    Route("GET", "/v1/codex/usage", "_handle_v1_codex_usage", "Codex usage view", "principal"),
    Route("GET", "/v1/analytics", "_handle_v1_analytics", "Ledger rollup", "principal"),
    Route("GET", "/v1/quota", "_handle_v1_quota", "Quota snapshot", "principal"),
    Route("GET", "/v1/projects", "_handle_v1_projects_list", "Session list", "principal"),
    Route("GET", "/v1/projects/{id}", "_handle_v1_project_status", "Project status", "principal"),
    Route("POST", "/v1/projects/fanout", "_handle_v1_projects_fanout", "Fanout", "principal"),
    Route("POST", "/v1/projects/{id}/turns", "_handle_v1_project_turn", "Project turn", "principal"),
    Route("POST", "/v1/chat/completions", "_handle_chat_completions", "Chat JSON or stream", "principal"),
    Route("POST", "/v1/files", "_handle_files", "Upload multipart user_data or vision", "authenticated"),
    Route("GET", "/v1/files/{id}", "_handle_files", "Scoped metadata", "authenticated"),
    Route("GET", "/v1/files/{id}/content", "_handle_files", "Download original bytes", "authenticated"),
    Route("DELETE", "/v1/files/{id}", "_handle_files", "Revoke file", "authenticated"),
    Route(
        "POST", "/v1/messages", "_handle_messages", "Messages JSON or SSE, including ?beta=true", "Bearer or x-api-key"
    ),
    Route(
        "POST",
        "/v1/messages/count_tokens",
        "_handle_messages",
        "Estimated input count, no submission",
        "Bearer or x-api-key",
    ),
    Route("POST", "/v1/responses", "_handle_responses", "Responses JSON or stream", "principal"),
    Route(
        "ANY",
        "/backend-api/*",
        "relay",
        "Optional loopback relay before method lookup. Reject CONNECT and upgrades.",
        "ChatGPT Desktop",
    ),
    Route(
        "GET",
        "/backend-api/wham/usage",
        "usage",
        "Add the Dot estimate when the signed-in relay is available.",
        "ChatGPT Desktop",
    ),
)
DISPATCH = {(r.method, r.path): r.handler for r in ROUTES}
TEMPLATES = {r.handler: r.path for r in ROUTES}
