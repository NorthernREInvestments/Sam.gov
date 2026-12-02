"""Executable M3 tools for the owner AI command center.

Deterministic handlers — OpenAI may choose tools; Python executes them.
Temporary session criteria never mutate company-wide policy.
"""

from __future__ import annotations

import re
from typing import Any

from sqlalchemy import or_
from sqlalchemy.orm import Session

from m3.models import Opportunity, Supplier
from m3.ops.pricing import evaluate_bid_economics
from m3.ops.readiness import evaluate_readiness
from m3.policy.qualification import policy_snapshot
from m3.research.dual_discovery import match_catalog_to_opportunity_fields
from m3.research.historical_intelligence import research_historical_for_item
from m3.research.openai_tools import TOOL_REGISTRY, assert_tool_allowed, operating_instructions
from m3.services import exact_mpn_matches


PROHIBITED_COMMAND_CENTER_ACTIONS = frozenset(
    {
        "submit_bid",
        "auto_submit",
        "sign_bid",
        "accept_award",
        "place_supplier_order",
        "commit_financing",
        "authorize_payment",
        "modify_company_policy",
        "unlock_nextbid",
        "increase_openai_budget",
        "deploy",
    }
)


def command_center_tool_catalog() -> list[dict[str, Any]]:
    """Tools the command center can invoke (subset + local DB tools)."""
    local = [
        {
            "name": "search_saved_opportunities",
            "provides": "Search saved/pursuing Opportunity records",
            "when": "Owner asks to find existing opportunities",
        },
        {
            "name": "search_supplier_catalog",
            "provides": "MPN/description catalog search",
            "when": "Catalog-first or supplier pricing research",
        },
        {
            "name": "research_historical_awards",
            "provides": "Multi-angle historical award / market context evidence + pricing profile",
            "when": "Competition, unstated contract value, or preliminary commercial evidence",
        },
        {
            "name": "max_supplier_cost",
            "provides": "Maximum acceptable landed and merchandise cost for Sam sourcing",
            "when": "Owner asks what Sam can pay suppliers",
        },
        {
            "name": "multi_angle_historical",
            "provides": "Live multi-angle USAspending historical research (no paid web_search)",
            "when": "Owner asks to research historical pricing from additional angles",
        },
        {
            "name": "dual_pass_review",
            "provides": "Exhaustive first + independent second pass on provided page text",
            "when": "Owner asks to read and independently verify a solicitation",
        },
        {
            "name": "evaluate_profitability",
            "provides": "Deterministic margin / financing economics (canonical 6% preliminary financing)",
            "when": "Profitability questions",
        },
        {
            "name": "review_solicitation",
            "provides": "Opportunity readiness + solicitation summary links",
            "when": "Review requirements for a known opportunity",
        },
        {
            "name": "prepare_draft_bid_package",
            "provides": "Assemble draft bid package checklist (never submits)",
            "when": "Owner asks to prepare a bid package draft",
        },
        {
            "name": "set_session_search_criteria",
            "provides": "Temporary conversational filters for this chat only",
            "when": "Adjust search without changing company policy",
        },
        {
            "name": "show_policy",
            "provides": "Read-only company qualification policy snapshot",
            "when": "Owner asks what rules apply",
        },
        {
            "name": "list_command_tools",
            "provides": "Catalog of callable tools",
            "when": "Owner asks what the assistant can do",
        },
    ]
    # Include registry tools as metadata (execution still gated)
    return local + [
        {"name": t["name"], "provides": t.get("provides"), "when": t.get("when"), "registry": True}
        for t in TOOL_REGISTRY
    ]


def _links_for_opportunity(opp: Opportunity) -> dict[str, str]:
    oid = str(opp.id)
    return {
        "opportunity": f"/opportunities/{oid}",
        "fulfillment": f"/ops/opportunities/{oid}/fulfillment",
        "bid_package": f"/ops/opportunities/{oid}/bid-package",
    }


def execute_tool(
    db: Session,
    *,
    tool_name: str,
    arguments: dict[str, Any] | None,
    session_criteria: dict[str, Any] | None = None,
    actor_id: Any = None,
) -> dict[str, Any]:
    """Run one authorized tool. Returns structured result + citations/links."""
    name = (tool_name or "").strip()
    args = dict(arguments or {})
    criteria = dict(session_criteria or {})

    if name in PROHIBITED_COMMAND_CENTER_ACTIONS:
        return {
            "ok": False,
            "tool": name,
            "error": "prohibited_action",
            "note": "Automated bidding, commitments, and policy mutation are forbidden.",
        }

    gate = assert_tool_allowed(name) if name in {t["name"] for t in TOOL_REGISTRY} else {"ok": True}
    if not gate.get("ok") and name in {t["name"] for t in TOOL_REGISTRY}:
        # Local aliases may not be in registry; registry tools still gated
        if name not in {
            "search_saved_opportunities",
            "search_supplier_catalog",
            "research_historical_awards",
            "max_supplier_cost",
            "multi_angle_historical",
            "dual_pass_review",
            "evaluate_profitability",
            "review_solicitation",
            "prepare_draft_bid_package",
            "set_session_search_criteria",
            "show_policy",
            "list_command_tools",
            "catalog_match",
            "pricing_engine",
            "historical_usaspending",
            "qualification_policy",
            "readiness_engine",
            "bid_package_builder",
            "company_profile",
            "financing_workflow",
        }:
            return {"ok": False, "tool": name, "error": gate.get("reason")}

    if name == "list_command_tools":
        return {"ok": True, "tool": name, "tools": command_center_tool_catalog()}

    if name == "show_policy" or name == "qualification_policy":
        from m3.policy.owner_settings import load_owner_settings

        return {
            "ok": True,
            "tool": name,
            "policy": policy_snapshot(),
            "owner_settings": load_owner_settings(),
            "operating_instructions": operating_instructions(),
            "notes": [
                "Read-only. Session criteria do not modify this without explicit owner approval.",
                "OpenAI may recommend configuration changes but cannot authorize them.",
                "Competitive intelligence and reseller-accessibility priorities are in operating_instructions.",
            ],
            "session_criteria_active": bool(criteria),
        }

    if name == "set_session_search_criteria":
        # Merge temporary criteria only — caller persists on session
        allowed_keys = {
            "keywords",
            "source_key",
            "min_committed_award",
            "buyer",
            "mpn",
            "nsn",
            "geo_state",
            "status",
        }
        updates = {k: args[k] for k in allowed_keys if k in args}
        if args.get("clear"):
            merged = {}
        else:
            merged = {**criteria, **updates}
        return {
            "ok": True,
            "tool": name,
            "session_criteria": merged,
            "policy_modified": False,
            "note": "Temporary criteria apply only to this conversation.",
        }

    if name in {"search_saved_opportunities", "free_state_local_portals"}:
        q = (args.get("query") or args.get("keywords") or criteria.get("keywords") or "").strip()
        limit = min(int(args.get("limit") or 25), 50)
        query = db.query(Opportunity)
        statuses = criteria.get("status") or args.get("status") or ["saved", "pursuing", "open", "active"]
        if isinstance(statuses, str):
            statuses = [statuses]
        query = query.filter(Opportunity.status.in_(list(statuses)))
        if criteria.get("source_key") or args.get("source_key"):
            query = query.filter(
                Opportunity.source_key == (args.get("source_key") or criteria.get("source_key"))
            )
        if criteria.get("geo_state") or args.get("geo_state"):
            query = query.filter(
                Opportunity.geo_state == (args.get("geo_state") or criteria.get("geo_state"))
            )
        min_award = args.get("min_committed_award", criteria.get("min_committed_award"))
        if min_award is not None:
            try:
                query = query.filter(Opportunity.committed_award_value > float(min_award))
            except (TypeError, ValueError):
                pass
        if q:
            like = f"%{q}%"
            query = query.filter(
                or_(
                    Opportunity.title.ilike(like),
                    Opportunity.display_title.ilike(like),
                    Opportunity.solicitation_number.ilike(like),
                    Opportunity.buyer_name.ilike(like),
                )
            )
        rows = query.order_by(Opportunity.updated_at.desc()).limit(limit).all()
        items = []
        for o in rows:
            items.append(
                {
                    "id": str(o.id),
                    "title": o.display_title or o.title,
                    "solicitation_number": o.solicitation_number,
                    "buyer_name": o.buyer_name,
                    "status": o.status,
                    "source_key": o.source_key,
                    "committed_award_value": o.committed_award_value,
                    "readiness_stage": o.readiness_stage,
                    "financing_checkpoint_status": getattr(o, "financing_checkpoint_status", None),
                    "links": _links_for_opportunity(o),
                }
            )
        return {
            "ok": True,
            "tool": name,
            "count": len(items),
            "items": items,
            "independent_of_auto_discovery": True,
            "citations": [{"type": "opportunity", "id": i["id"], "url": i["links"]["opportunity"]} for i in items],
        }

    if name in {"search_supplier_catalog", "catalog_match"}:
        mpn = args.get("mpn") or criteria.get("mpn")
        nsn = args.get("nsn") or criteria.get("nsn")
        tokens = args.get("keywords") or criteria.get("keywords")
        if isinstance(tokens, str):
            tokens = [t for t in tokens.split() if len(t) >= 3][:5]
        result = match_catalog_to_opportunity_fields(
            db, mpn=mpn, nsn=nsn, description_tokens=tokens or None, limit=int(args.get("limit") or 25)
        )
        # Also exact MPN path for citations
        exact = []
        if mpn:
            for p in exact_mpn_matches(db, str(mpn))[:10]:
                exact.append(
                    {
                        "catalog_product_id": str(p.id),
                        "mpn": p.mpn,
                        "description": p.description,
                        "published_price": p.published_price,
                        "supplier_id": str(p.supplier_id) if p.supplier_id else None,
                        "link": f"/ops/suppliers/{p.supplier_id}" if p.supplier_id else None,
                    }
                )
        result["exact_mpn"] = exact
        result["tool"] = name
        result["firm_pricing"] = False
        return result

    if name in {"research_historical_awards", "historical_usaspending"}:
        item = {
            "title": args.get("title") or args.get("query") or criteria.get("keywords"),
            "nsn": args.get("nsn") or criteria.get("nsn"),
            "mpn": args.get("mpn") or criteria.get("mpn"),
            "body_text": args.get("description") or "",
            "buyer": args.get("buyer") or args.get("agency"),
            "quantity": args.get("quantity") or args.get("firm_quantity"),
        }
        live = bool(args.get("live_usaspending"))
        hist = research_historical_for_item(
            item,
            live_usaspending=live,
            fixture_awards=args.get("fixture_awards"),
            commercial_prices=args.get("commercial_prices"),
            limit=int(args.get("limit") or 10),
            proposed_bid_value=args.get("proposed_bid_value"),
        )
        hist["tool"] = name
        hist["supports_bid_ready_pricing"] = False
        return hist

    if name == "max_supplier_cost":
        from m3.research.historical_pricing_profile import max_supplier_merchandise_cost

        bid = args.get("proposed_bid_value") or args.get("revenue")
        if bid is None:
            return {"ok": False, "tool": name, "error": "proposed_bid_value_required"}
        return {
            "ok": True,
            "tool": name,
            **max_supplier_merchandise_cost(
                proposed_bid_value=float(bid),
                other_fulfillment_costs=float(args.get("other_fulfillment_costs") or 0),
                margin=args.get("margin"),
            ),
        }

    if name == "multi_angle_historical":
        from m3.research.historical_multi_angle import run_multi_angle_historical

        item = {
            "title": args.get("title") or args.get("query") or criteria.get("keywords"),
            "nsn": args.get("nsn") or criteria.get("nsn"),
            "mpn": args.get("mpn") or criteria.get("mpn"),
            "manufacturer": args.get("manufacturer"),
            "buyer": args.get("buyer") or args.get("agency"),
            "quantity": args.get("quantity"),
            "proposed_bid_value": args.get("proposed_bid_value"),
            "commercial_prices": args.get("commercial_prices"),
        }
        hist = run_multi_angle_historical(item, limit_per_angle=int(args.get("limit") or 6))
        hist["tool"] = name
        return hist

    if name == "dual_pass_review":
        from m3.research.dual_pass_analysis import run_dual_pass_on_text_pages

        pages = args.get("pages_text") or {}
        if isinstance(pages, list):
            pages = {i + 1: t for i, t in enumerate(pages)}
        pages = {int(k): str(v) for k, v in pages.items()}
        if not pages:
            return {"ok": False, "tool": name, "error": "pages_text_required"}
        return run_dual_pass_on_text_pages(
            identity_key=str(args.get("identity_key") or args.get("solicitation_number") or "cc-dual"),
            solicitation_number=args.get("solicitation_number"),
            document_name=str(args.get("document_name") or "solicitation"),
            pages_text=pages,
            db=db,
            user_id=actor_id,
            max_segments=args.get("max_segments"),
        )

    if name in {"evaluate_profitability", "pricing_engine"}:
        econ = evaluate_bid_economics(
            proposed_bid_value=args.get("proposed_bid_value") or args.get("revenue"),
            product_cost=args.get("product_cost") or args.get("landed_cost"),
            freight=args.get("freight"),
            financing_fees=args.get("financing_fees"),
            owner_cash_required=args.get("owner_cash_required", 0),
        )
        return {
            "ok": True,
            "tool": name,
            "economics": econ,
            "calculation_authority": "m3.ops.pricing",
            "guaranteed_funding": False,
            "guaranteed_lender_pricing": False,
        }

    if name in {"review_solicitation", "readiness_engine"}:
        oid = args.get("opportunity_id")
        if not oid:
            return {"ok": False, "tool": name, "error": "opportunity_id_required"}
        opp = db.query(Opportunity).filter(Opportunity.id == oid).one_or_none()
        if not opp:
            return {"ok": False, "tool": name, "error": "opportunity_not_found"}
        ready = evaluate_readiness(
            product_verified=True,
            solicitation_complete=bool(opp.solicitation_number),
            eligibility_verified=None,
            open_live=opp.status in {"saved", "pursuing", "open", "active"},
            committed_award_value=opp.committed_award_value,
            has_firm_supplier_quote=False,
            quote_expired=False,
            availability_confirmed=False,
            delivery_feasible=False,
            proposed_bid_value=opp.proposed_bid_value,
            landed_cost=None,
            financing_fees=None,
            owner_cash_required=0,
            financing_confirmed=False,
            compliance_complete=False,
            bid_docs_complete=False,
            owner_approved_current_version=False,
            submitted=False,
            financing_lane_id=opp.financing_lane_id or "initial_trade_finance",
            financing_checkpoint_status=getattr(opp, "financing_checkpoint_status", None),
        )
        return {
            "ok": True,
            "tool": name,
            "opportunity": {
                "id": str(opp.id),
                "title": opp.display_title or opp.title,
                "solicitation_number": opp.solicitation_number,
                "official_url": opp.official_url,
            },
            "readiness": ready,
            "links": _links_for_opportunity(opp),
            "citations": [{"type": "opportunity", "id": str(opp.id), "url": opp.official_url}],
            "final_financing_required_for_bid_ready": False,
        }

    if name in {"prepare_draft_bid_package", "bid_package_builder"}:
        oid = args.get("opportunity_id")
        if not oid:
            return {"ok": False, "tool": name, "error": "opportunity_id_required"}
        opp = db.query(Opportunity).filter(Opportunity.id == oid).one_or_none()
        if not opp:
            return {"ok": False, "tool": name, "error": "opportunity_not_found"}
        from m3.ops import bid_packages as bp

        assembled = bp.assemble_snapshot(
            db,
            opportunity=opp,
            proposed_bid_value=args.get("proposed_bid_value") or opp.proposed_bid_value,
            financing_fees=args.get("financing_fees"),
            financing_confirmed=False,
            solicitation_complete=bool(args.get("solicitation_complete")),
            owner_reviewed_binding_award_risk=bool(args.get("owner_reviewed_binding_award_risk")),
        )
        return {
            "ok": True,
            "tool": name,
            "completeness_label": assembled["checklist"].get("completeness_label"),
            "checklist": assembled["checklist"],
            "readiness": assembled["readiness"],
            "links": _links_for_opportunity(opp),
            "auto_submit": False,
            "note": "Draft only. Owner must review, sign, and submit externally.",
        }

    if name == "company_profile":
        from m3.ops.company_profile import m3_profile

        return {"ok": True, "tool": name, "profile": m3_profile(db), "link": "/ops/company-profile"}

    if name == "financing_workflow":
        from m3.policy.financing_workflow import financing_workflow_snapshot

        return {"ok": True, "tool": name, "workflow": financing_workflow_snapshot()}

    if name in {"sam_gov_search", "dla_public_rfq_index", "nextbid_cached"}:
        return {
            "ok": False,
            "tool": name,
            "error": "live_source_pull_requires_schedule_or_owner_activation",
            "hint": (
                "Use search_saved_opportunities for targeted chat searches of existing records. "
                "Live SAM/DLA/NextBid pulls remain on their gated acquisition paths."
            ),
            "independent_of_auto_discovery": True,
        }

    if name == "document_analysis":
        return {
            "ok": False,
            "tool": name,
            "error": "live_openai_document_analysis_requires_owner_authorization",
            "note": "Offline command center can still review solicitations via review_solicitation.",
        }

    return {"ok": False, "tool": name, "error": "unknown_or_unsupported_tool", "arguments": args}


def plan_tools_from_message(message: str, *, session_criteria: dict[str, Any] | None = None) -> list[dict[str, Any]]:
    """Offline / heuristic planner — selects real tools from natural language.

    Live OpenAI planning is layered on top when authorized; this path always
    produces executable tool calls so the center is not recommendation-only.
    """
    text = (message or "").strip()
    low = text.lower()
    plans: list[dict[str, Any]] = []
    criteria = dict(session_criteria or {})

    # Session criteria adjustments
    m = re.search(r"(?:only|filter|limit).{0,20}(?:over|above|>)\s*\$?\s*([\d,]+)", low)
    if m or "session criteria" in low or "adjust search" in low:
        args: dict[str, Any] = {}
        if m:
            args["min_committed_award"] = float(m.group(1).replace(",", ""))
        kw = re.search(r"(?:keywords?|search for)\s+['\"]?([^'\"\n]+)['\"]?", text, re.I)
        if kw:
            args["keywords"] = kw.group(1).strip()
        if args:
            plans.append({"tool": "set_session_search_criteria", "arguments": args})

    if any(w in low for w in ("what can you", "list tools", "help", "capabilities")):
        plans.append({"tool": "list_command_tools", "arguments": {}})

    if any(w in low for w in ("policy", "qualification", "350", "gross margin", "financing lane")):
        plans.append({"tool": "show_policy", "arguments": {}})

    if any(w in low for w in ("catalog", "mpn", "sku", "supplier catalog")):
        mpn = None
        mm = re.search(r"\bmpn[:\s]+([A-Za-z0-9\-_./]+)", text, re.I)
        if mm:
            mpn = mm.group(1)
        plans.append(
            {
                "tool": "search_supplier_catalog",
                "arguments": {
                    "mpn": mpn,
                    "keywords": criteria.get("keywords") or text[:80],
                },
            }
        )

    if any(w in low for w in ("historical", "usaspending", "prior award", "competitor", "competition")):
        plans.append(
            {
                "tool": "research_historical_awards",
                "arguments": {"query": text[:120], "live_usaspending": False},
            }
        )

    if any(w in low for w in ("profit", "margin", "landed cost", "pricing", "economics")):
        # Try to pull numbers from message
        nums = [float(x.replace(",", "")) for x in re.findall(r"\$?\s*([\d,]+\.?\d*)", text)]
        args = {"owner_cash_required": 0}
        if len(nums) >= 2:
            args["proposed_bid_value"] = max(nums[0], nums[1])
            args["product_cost"] = min(nums[0], nums[1])
        elif len(nums) == 1:
            args["proposed_bid_value"] = nums[0]
        plans.append({"tool": "evaluate_profitability", "arguments": args})

    oid = None
    um = re.search(
        r"(?:opportunity|opp)(?:\s+id)?[:\s]+([0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12})",
        text,
        re.I,
    )
    if um:
        oid = um.group(1)

    if any(w in low for w in ("bid package", "draft bid", "prepare bid")):
        plans.append(
            {
                "tool": "prepare_draft_bid_package",
                "arguments": {"opportunity_id": oid} if oid else {},
            }
        )
    elif any(w in low for w in ("review solicitation", "requirements", "readiness")) and oid:
        plans.append({"tool": "review_solicitation", "arguments": {"opportunity_id": oid}})

    if any(w in low for w in ("find opportunity", "search opportunity", "search opportunities", "look for", "discover")):
        plans.append(
            {
                "tool": "search_saved_opportunities",
                "arguments": {
                    "query": criteria.get("keywords")
                    or re.sub(r"(?i)find|search|opportunities?|look for|discover", "", text).strip()[:120]
                },
            }
        )

    if any(w in low for w in ("company profile", "cage", "who are we")):
        plans.append({"tool": "company_profile", "arguments": {}})

    if "financ" in low and "workflow" in low or "pre-award" in low or "post-award" in low:
        plans.append({"tool": "financing_workflow", "arguments": {}})

    # Default: search opportunities if nothing matched but looks like a research ask
    if not plans and len(text) >= 4:
        plans.append({"tool": "search_saved_opportunities", "arguments": {"query": text[:120]}})

    return plans


def summarize_tool_results(message: str, results: list[dict[str, Any]]) -> str:
    """Human-readable progress summary after tool execution (no invented facts)."""
    lines = [f"Processed request with {len(results)} tool call(s)."]
    for r in results:
        tool = r.get("tool")
        if not r.get("ok", True) and r.get("error"):
            lines.append(f"- {tool}: blocked/error — {r.get('error')}")
            continue
        if tool == "search_saved_opportunities":
            lines.append(f"- Opportunities found: {r.get('count', 0)}")
        elif tool == "search_supplier_catalog":
            lines.append(f"- Catalog matches: {r.get('match_count', 0)}")
        elif tool == "research_historical_awards":
            lines.append(
                f"- Historical rows: {len(r.get('awards') or [])} "
                f"(bid-ready pricing: {r.get('supports_bid_ready_pricing')})"
            )
        elif tool == "evaluate_profitability":
            econ = r.get("economics") or {}
            gm = (econ.get("gross_margin") or {}).get("margin")
            lines.append(f"- Economics computed (authority=m3.ops.pricing); margin={gm}")
        elif tool == "prepare_draft_bid_package":
            lines.append(
                f"- Draft bid package: {r.get('completeness_label')} (auto_submit=false)"
            )
        elif tool == "set_session_search_criteria":
            lines.append("- Session search criteria updated (policy unchanged)")
        elif tool == "show_policy":
            lines.append("- Returned read-only policy snapshot")
        else:
            lines.append(f"- {tool}: ok={r.get('ok', True)}")
    lines.append("No automated bid submission or contractual commitment was made.")
    return "\n".join(lines)
