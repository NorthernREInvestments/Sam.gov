"""Quote-worthy qualification — separate from research-completeness.

Research can finish every checklist cell and still be NO-GO / HOLD.
``completion_audit`` previously treated Verified/NA cells as GO and never
re-ran owner gates (IDIQ, construction vs line items, repair, past
performance, JCP/FAT, chemicals, set-aside programs).

Quote-worthy still does **not** require a firm supplier quote. It does require
a product buy with firm (not estimated/IDIQ) quantities that M3 can actually
bid.
"""

from __future__ import annotations

import json
import re
from typing import Any

from m3.models import Opportunity

# --- Quantity / vehicle -------------------------------------------------------
# Do not match SF-30 "BPA NO." or FAR clause menus (52.204-15 … Indefinite-Delivery).
_IDIQ_RE = re.compile(
    r"(?i)("
    r"\bIDIQ\b|\bID/IQ\b|"
    r"indefinite[\s-]+delivery[\s,/-]+indefinite[\s-]+quantity|"
    r"indefinite[\s-]+quantity\s+contract|"
    r"blanket\s+purchase\s+agreement|"
    r"basic\s+ordering\s+agreement|"
    r"\brequirements\s+contract\b|"
    r"guaranteed\s+minimum|"
    r"minimum\s+guarantee|"
    r"estimated\s+(?:quantities|quantity)|"
    r"quantities?\s+are\s+(?:estimates?|not\s+guaranteed)|"
    r"not\s+guaranteed\s+purchases?"
    r")"
)
# --- Whole-contract construction ---------------------------------------------
_CONSTRUCTION_RE = re.compile(
    r"(?i)("
    r"\bgeneral\s+construction\b|"
    r"\bthroughout\s+the\s+construction\s+period\b|"
    r"office\s+of\s+construction|"
    r"\bconstruction\s+progress\s+schedule\b|"
    r"\bperformance\s+(?:and|&)\s+payment\s+bonds?\b.{0,80}construction|"
    r"\bsuicide\s+risk\s+mitigation\s+fence\b|"
    r"\bsite[\s-]?work\b.{0,40}\bconstruction\b"
    r")"
)

# --- Repair *services* (not repair kits / spare parts) -----------------------
_REPAIR_SERVICE_RE = re.compile(
    r"(?i)("
    r"only\s+a\s+firm[\s-]?fixed[\s-]?price.{0,60}repair|"
    r"for\s+the\s+repair\s+of\s+the\s+subject|"
    r"\bfms\s+repair\b|"
    r"quotes?\s+limited\s+to.{0,40}repair|"
    r"this\s+solicitation\s+is.{0,80}repair\s+of|"
    r"\brepair\s+services?\s+requirement\b|"
    r"\brepair\s+of\s+the\s+(?:nsn|item|end\s+item)\b"
    r")"
)
_REPAIR_KIT_OK_RE = re.compile(
    r"(?i)\b(repair\s+kit|valve\s+repair|spare\s+parts?|replacement\s+parts?)\b"
)

# --- Mandatory past experience M3 cannot satisfy by default ------------------
_PAST_PERF_RE = re.compile(
    r"(?i)("
    r"(?:at\s+least|minimum\s+of|no\s+fewer\s+than)\s+"
    r"(?:two|three|four|five|2|3|\(\s*3\s*\)|\(\s*2\s*\))\s+"
    r"(?:similar|comparable|relevant|like)\s+contracts?|"
    r"experience\s+in\s+at\s+least\s+(?:two|three|2|3|\(\s*3\s*\))\s+"
    r"contracts?\s+of\s+similar|"
    r"contracts?\s+of\s+similar\s+or\s+superior\s+characteristics|"
    r"similar\s+contracts?\s+(?:exceeding|over|valued\s+(?:at\s+)?more\s+than)\s+\$|"
    r"value\s+greater\s+than\s+USD\s*\$?\s*\d{2},000|"
    r"offeror\s+must\s+(?:have|demonstrate|submit).{0,80}(?:similar|past\s+performance)"
    r")"
)

# --- Export-controlled TDP / JCP --------------------------------------------
_JCP_RE = re.compile(
    r"(?i)("
    r"\bDD\s*2345\b|"
    r"joint\s+certification\s+program|"
    r"export[\s-]?controlled\s+TDP|"
    r"militarily\s+critical\s+technical\s+data"
    r")"
)

# --- Chemicals beyond the word "chemical" -----------------------------------
_CHEMICAL_PRODUCT_RE = re.compile(
    r"(?i)("
    r"\bsealing\s+(?:compounds?|cmpd\.?|comp\.?)\b|"
    r"\bsealants?\b|"
    r"\bpolysulfide\b|"
    r"\bPR-?1664[A-Z]?\b|"
    r"\bPR-?2414[A-Z]?\b|"
    r"\baerospace\s+sealant\b|"
    r"\badhesive\s+compounds?\b|"
    r"\bgoo\s+gone\b|"
    r"\badhesive\s+removers?\b|"
    r"\bsolvent\s+cleaners?\b"
    r")"
)


def _raw(opp: Any) -> dict[str, Any]:
    return dict(getattr(opp, "raw_evidence", None) or {}) if isinstance(getattr(opp, "raw_evidence", None), dict) else {}


def qualification_corpus(opp: Any) -> str:
    """Text OpenAI + free extract already stored — no extra paid calls."""
    raw = _raw(opp)
    dual = raw.get("dual_pass") if isinstance(raw.get("dual_pass"), dict) else {}
    dc = raw.get("doc_capture") if isinstance(raw.get("doc_capture"), dict) else {}
    parts: list[str] = [
        str(getattr(opp, "title", "") or ""),
        str(getattr(opp, "display_title", "") or ""),
        # Do not put sticky set_aside first — form/PDF evidence must win over
        # WOSB form titles / wrong listing labels. Sticky value is a fallback only.
        str(raw.get("what_they_want") or ""),
        str(dc.get("extracted_text") or "")[:80000],
        str(raw.get("package_text") or "")[:40000],
    ]
    for key in ("pdf_form_fields", "form_fields", "extracted_fields"):
        blob = raw.get(key) or dual.get(key) or dc.get(key)
        if blob:
            try:
                parts.append(json.dumps(blob, default=str)[:8000])
            except Exception:
                parts.append(str(blob)[:4000])
    # Sticky listing label last so SF-18 / checkbox marks dominate extract_set_aside_decision.
    parts.append(str(getattr(opp, "set_aside", "") or ""))
    parts.append(str(raw.get("set_aside") or ""))
    for line in dual.get("line_items") or []:
        if isinstance(line, dict):
            parts.append(str(line.get("description") or line.get("item") or "")[:300])
    award = dual.get("award_basis") if isinstance(dual.get("award_basis"), dict) else {}
    parts.append(str(award.get("evidence") or ""))
    parts.append(str(award.get("type") or ""))
    crit = dual.get("critical_requirements")
    if crit:
        try:
            parts.append(json.dumps(crit, default=str)[:20000])
        except Exception:
            parts.append(str(crit)[:8000])
    # Dual-pass extracts are truncated; mandatory experience/JCP often sit later.
    joined = "\n".join(p for p in parts if p)
    if len(joined) < 120000:
        joined = joined + "\n" + _durable_pdf_text(opp, limit_chars=120000 - len(joined))
    return joined


def _durable_pdf_text(opp: Any, *, limit_chars: int = 80000) -> str:
    try:
        from pathlib import Path

        from m3.research.document_integrity import opportunity_has_durable_document_bytes
        from pypdf import PdfReader

        watch = (
            _PAST_PERF_RE,
            _IDIQ_RE,
            _JCP_RE,
            _CONSTRUCTION_RE,
            _REPAIR_SERVICE_RE,
            _CHEMICAL_PRODUCT_RE,
        )
        durable = opportunity_has_durable_document_bytes(opp)
        bits: list[str] = []
        n = 0
        for raw_path in durable.get("sample_paths") or []:
            p = Path(str(raw_path))
            if not p.is_file() or p.suffix.lower() != ".pdf":
                continue
            try:
                raw_bytes = p.read_bytes()
                try:
                    from m3.research.documents import extract_pdf_form_fields

                    ff = extract_pdf_form_fields(raw_bytes)
                    if ff.get("lines"):
                        bits.append("--- PDF_FORM_FIELDS ---\n" + "\n".join(ff["lines"][:80]))
                        n += sum(len(x) for x in ff["lines"][:80])
                except Exception:
                    pass
                reader = PdfReader(str(p))
                for i, pg in enumerate(reader.pages):
                    t = pg.extract_text() or ""
                    if not t.strip():
                        continue
                    keep = i < 8 or any(rx.search(t) for rx in watch)
                    if keep:
                        bits.append(t)
                        n += len(t)
                    if n >= limit_chars:
                        break
            except Exception:
                continue
            if n >= limit_chars:
                break
        return "\n".join(bits)[:limit_chars]
    except Exception:
        return ""


def _hit(rx: re.Pattern[str], text: str) -> str | None:
    m = rx.search(text or "")
    if not m:
        return None
    return re.sub(r"\s+", " ", m.group(0))[:220]


def evaluate_quote_ready_qualification(opp: Any) -> dict[str, Any]:
    """Return ok/holds/nogo. HOLD and NO-GO both block Quote Ready."""
    raw = _raw(opp)
    text = qualification_corpus(opp)
    nogo: list[dict[str, str]] = []
    holds: list[dict[str, str]] = []

    # Chemicals (owner: M3 does not supply chemicals / sealants).
    try:
        from m3.research.product_discovery_config import excluded_scope_reason

        scope = excluded_scope_reason(text[:12000]) or excluded_scope_reason(
            f"{getattr(opp, 'title', '')} {getattr(opp, 'display_title', '')}"
        )
        if scope:
            nogo.append({"code": "excluded_scope", "detail": str(scope)[:180], "snippet": ""})
    except Exception:
        pass
    chem = _hit(_CHEMICAL_PRODUCT_RE, text)
    if chem:
        nogo.append({"code": "chemical_commodity", "detail": "sealant_or_chemical_compound", "snippet": chem})
    try:
        from m3.research.product_discovery_config import overseas_shipping_reject_reason

        ov = overseas_shipping_reject_reason(text[:25000])
        if ov:
            nogo.append({"code": "overseas_shipping", "detail": str(ov)[:180], "snippet": str(ov)[:180]})
    except Exception:
        pass

    # Construction / whole-contract work vs a material CLIN.
    cons = _hit(_CONSTRUCTION_RE, text)
    dual = raw.get("dual_pass") if isinstance(raw.get("dual_pass"), dict) else {}
    lines = [l for l in (dual.get("line_items") or []) if isinstance(l, dict)]
    lump_construction = any(
        re.search(r"(?i)general\s+construction", str(l.get("description") or ""))
        and re.search(r"(?i)lump", str(l.get("uom") or l.get("unit") or l.get("quantity") or ""))
        for l in lines
    ) or any(re.search(r"(?i)^general\s+construction", str(l.get("description") or "")) for l in lines)
    if cons or lump_construction:
        nogo.append(
            {
                "code": "construction_not_product",
                "detail": "whole_contract_construction_not_standalone_material",
                "snippet": cons or "general_construction_line",
            }
        )

    # Repair *services* (ammunition feeder repair etc.) — not spare-part kits.
    repair = _hit(_REPAIR_SERVICE_RE, text)
    if repair and not _REPAIR_KIT_OK_RE.search(repair):
        nogo.append({"code": "repair_services", "detail": "solicitation_is_repair_work", "snippet": repair})

    # IDIQ / estimated / guaranteed-minimum-only.
    idiq = _hit(_IDIQ_RE, text)
    award = dual.get("award_basis") if isinstance(dual.get("award_basis"), dict) else {}
    try:
        from m3.research.research_complete import normalize_award_type

        if normalize_award_type(award.get("type")) == "indefinite_delivery":
            idiq = idiq or "award_basis:indefinite_delivery"
    except Exception:
        pass
    if idiq:
        nogo.append(
            {
                "code": "idiq_not_pursued",
                "detail": "estimated_or_indefinite_quantity_not_firm_buy",
                "snippet": str(idiq)[:220],
            }
        )

    # Mandatory similar-contract past performance M3 cannot satisfy.
    pp = _hit(_PAST_PERF_RE, text)
    if pp:
        nogo.append(
            {
                "code": "mandatory_past_performance",
                "detail": "similar_contract_experience_required",
                "snippet": pp,
            }
        )

    # Set-aside: resolve from durable text (checkboxes), not sticky wrong labels.
    # Owner policy (disposition Stage A): unrestricted / no set-aside is not pursued.
    # Missing selection evidence is never a pass.
    try:
        from m3.research.extract_fields import extract_set_aside_decision
        from m3.research.research_complete import set_aside_eligibility

        sa = extract_set_aside_decision(text)
        sticky = getattr(opp, "set_aside", None) or raw.get("set_aside")
        if sa.get("status") == "unrestricted":
            nogo.append(
                {
                    "code": "unrestricted_competition",
                    "detail": "no_set_aside_not_pursued",
                    "snippet": str(sa.get("evidence") or "")[:180],
                }
            )
        elif sa.get("status") in {"small_business", "program"} and sa.get("set_aside"):
            elig = set_aside_eligibility(sa.get("set_aside"))
            if elig.get("status") != "pass":
                nogo.append(
                    {
                        "code": "set_aside_ineligible",
                        "detail": str(elig.get("required_program") or elig.get("detail") or "set_aside")[:180],
                        "snippet": str(sa.get("evidence") or sa.get("set_aside") or "")[:120],
                    }
                )
        elif sa.get("status") in {"unknown", None} or not sa.get("set_aside"):
            # Fall back to sticky listing only when it is an explicit unrestricted
            # or clearly selected program — never invent a pass from silence.
            if sticky and re.search(
                r"(?i)^(?:unrestricted|full\s+and\s+open|none|no\s+set)", str(sticky)
            ):
                nogo.append(
                    {
                        "code": "unrestricted_competition",
                        "detail": "no_set_aside_not_pursued",
                        "snippet": str(sticky)[:120],
                    }
                )
            elif sticky:
                elig = set_aside_eligibility(sticky)
                if elig.get("status") != "pass":
                    nogo.append(
                        {
                            "code": "set_aside_ineligible",
                            "detail": str(
                                elig.get("required_program") or elig.get("detail") or "set_aside"
                            )[:180],
                            "snippet": str(sticky)[:120],
                        }
                    )
            else:
                nogo.append(
                    {
                        "code": "set_aside_ineligible",
                        "detail": "set_aside_unknown_missing_evidence",
                        "snippet": str(sa.get("evidence") or "missing_selection_evidence")[:120],
                    }
                )
    except Exception:
        pass

    # Specialized inspection / FAT → HOLD (not Quote Ready).
    try:
        from m3.research.eligibility_rank import detect_specialized_inspection

        insp = detect_specialized_inspection(
            f"{getattr(opp, 'title', '')} {getattr(opp, 'display_title', '')}",
            text[:20000],
        )
        if insp.get("hold"):
            holds.append(
                {
                    "code": "specialized_inspection_hold",
                    "detail": str(insp.get("matched") or insp.get("reason") or "FAT")[:180],
                    "snippet": str(insp.get("matched") or "")[:180],
                }
            )
    except Exception:
        pass
    crit = dual.get("critical_requirements") if isinstance(dual.get("critical_requirements"), dict) else {}
    if crit.get("first_article"):
        holds.append(
            {
                "code": "first_article_hold",
                "detail": "dual_pass_first_article",
                "snippet": str(crit.get("first_article"))[:180],
            }
        )

    jcp = _hit(_JCP_RE, text)
    if jcp or (isinstance(crit.get("registration_certification"), list) and any(
        re.search(r"(?i)DD\s*2345|\bJCP\b|export\s+controlled", str(x))
        for x in crit.get("registration_certification") or []
    )):
        holds.append({"code": "export_controlled_jcp", "detail": "dd2345_or_export_tdp", "snippet": jcp or "DD2345"})

    # Deduplicate codes
    def _uniq(rows: list[dict[str, str]]) -> list[dict[str, str]]:
        seen: set[str] = set()
        out: list[dict[str, str]] = []
        for r in rows:
            k = r.get("code") or ""
            if k in seen:
                continue
            seen.add(k)
            out.append(r)
        return out

    nogo, holds = _uniq(nogo), _uniq(holds)
    return {
        "ok": not nogo and not holds,
        "nogo": nogo,
        "holds": holds,
        "corpus_chars": len(text),
    }


def apply_qualification_stage(opp: Opportunity, qual: dict[str, Any] | None = None) -> dict[str, Any]:
    """Demote sticky Quote Ready when qualification fails. Never invent GO."""
    from sqlalchemy.orm.attributes import flag_modified

    from m3.research.workflow import (
        STAGE_ON_HOLD,
        STAGE_READY_FOR_FINANCING,
        STAGE_READY_FOR_QUOTE,
        STAGE_REJECTED,
        STAGE_AWAITING_QUOTES,
        set_workflow_stage,
    )

    qual = qual or evaluate_quote_ready_qualification(opp)
    raw = _raw(opp)
    wf = raw.get("workflow") if isinstance(raw.get("workflow"), dict) else {}
    stage = str(wf.get("stage") or "")
    qr_stages = {STAGE_READY_FOR_QUOTE, STAGE_AWAITING_QUOTES, STAGE_READY_FOR_FINANCING}

    if qual.get("ok"):
        return qual

    raw["quote_ready"] = False
    raw["go_supplier_ready"] = False
    raw["quote_ready_qualification"] = {
        "ok": False,
        "nogo": qual.get("nogo") or [],
        "holds": qual.get("holds") or [],
    }
    opp.raw_evidence = raw
    try:
        flag_modified(opp, "raw_evidence")
    except Exception:
        pass

    if stage in qr_stages:
        if qual.get("holds") and not qual.get("nogo"):
            set_workflow_stage(opp, STAGE_ON_HOLD, reason="qualification_hold", actor="quote_ready_qualification", force=True)
        else:
            set_workflow_stage(opp, STAGE_REJECTED, reason="qualification_nogo", actor="quote_ready_qualification", force=True)
    return qual


def reaudit_quote_ready_queue(db: Any, *, limit: int = 200) -> dict[str, Any]:
    """Re-run qualification on sticky Quote Ready rows after gate changes."""
    from sqlalchemy import or_, text

    from m3.research.research_checklist import completion_audit

    rows = (
        db.query(Opportunity)
        .filter(
            or_(
                text(
                    "raw_evidence->'workflow'->>'stage' IN "
                    "('ready_for_quote','awaiting_quotes','ready_for_financing')"
                ),
                text("(raw_evidence->>'quote_ready') = 'true'"),
            )
        )
        .limit(limit)
        .all()
    )
    kept, dropped = [], []
    for opp in rows:
        audit = completion_audit(opp, persist=True)
        q = (audit.get("audit") or {}).get("qualification") or evaluate_quote_ready_qualification(opp)
        rec = {
            "sn": opp.solicitation_number,
            "ok": bool(audit.get("ok")),
            "nogo": [x.get("code") for x in (q.get("nogo") or [])] if isinstance(q, dict) else [],
            "holds": [x.get("code") for x in (q.get("holds") or [])] if isinstance(q, dict) else [],
        }
        (kept if rec["ok"] else dropped).append(rec)
        db.add(opp)
    db.commit()
    return {"scanned": len(rows), "kept": kept, "dropped": dropped}
