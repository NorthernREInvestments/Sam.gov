"""Contract-first and catalog-first discovery — one canonical opportunity record.

Both paths feed the same free-source / readiness / financing / bidding pipeline.
No parallel opportunity systems.
"""

from __future__ import annotations

from typing import Any

from sqlalchemy.orm import Session

from m3.models import CatalogProduct, Opportunity
from m3.services import exact_mpn_matches


def contract_first_normalize(item: dict[str, Any]) -> dict[str, Any]:
    """Ensure a contract-sourced listing carries dual-discovery provenance."""
    out = dict(item)
    evidence = dict(out.get("evidence") or {})
    evidence["discovery_mode"] = "contract_first"
    out["evidence"] = evidence
    out.setdefault("discovery_stage", out.get("discovery_stage") or "contract_first")
    return out


def catalog_product_to_match_hint(product: CatalogProduct) -> dict[str, Any]:
    return {
        "catalog_product_id": str(product.id),
        "supplier_id": str(product.supplier_id) if product.supplier_id else None,
        "manufacturer": product.manufacturer,
        "brand": product.brand,
        "mpn": product.mpn,
        "supplier_sku": product.supplier_sku,
        "description": product.description,
        "published_price": product.published_price,
        "price_basis": product.price_basis,
        "availability": product.availability,
        "unit_of_measure": product.unit_of_measure,
        "package_qty": product.package_qty,
        "extraction_uncertain": bool(product.extraction_uncertain),
        "evidence_class": "catalog_list_price",
        "note": (
            "Catalog published price is preliminary commercial evidence for "
            "quote-worthy outreach — not firm bid pricing."
        ),
    }


def match_catalog_to_opportunity_fields(
    db: Session,
    *,
    mpn: str | None = None,
    nsn: str | None = None,
    description_tokens: list[str] | None = None,
    limit: int = 25,
) -> dict[str, Any]:
    """Catalog-first: find products that may justify pursuing / sourcing a contract."""
    matches: list[dict[str, Any]] = []
    if mpn:
        for p in exact_mpn_matches(db, mpn)[:limit]:
            matches.append(catalog_product_to_match_hint(p))

    if nsn and len(matches) < limit:
        q = (
            db.query(CatalogProduct)
            .filter(CatalogProduct.raw["nsn"].astext == str(nsn).strip())
            .limit(limit - len(matches))
            .all()
        )
        for p in q:
            matches.append(catalog_product_to_match_hint(p))

    if description_tokens and len(matches) < limit:
        # Conservative ILIKE on description — not a fuzzy invent-match
        token = next((t for t in description_tokens if t and len(t) >= 4), None)
        if token:
            q = (
                db.query(CatalogProduct)
                .filter(CatalogProduct.description.ilike(f"%{token[:40]}%"))
                .limit(limit - len(matches))
                .all()
            )
            for p in q:
                hint = catalog_product_to_match_hint(p)
                hint["match_basis"] = "description_token"
                matches.append(hint)

    return {
        "ok": True,
        "discovery_mode": "catalog_first",
        "match_count": len(matches),
        "matches": matches,
        "feeds_canonical_opportunity": True,
        "firm_pricing": False,
    }


def attach_catalog_matches_to_item(
    db: Session, item: dict[str, Any]
) -> dict[str, Any]:
    """Enrich a contract-first item with catalog matches for Sam sourcing."""
    out = contract_first_normalize(item)
    mpn = out.get("mpn") or (out.get("evidence") or {}).get("mpn")
    nsn = out.get("nsn")
    tokens = []
    title = out.get("title") or ""
    if title:
        tokens = [w for w in str(title).split() if len(w) >= 4][:3]
    result = match_catalog_to_opportunity_fields(
        db, mpn=mpn, nsn=nsn, description_tokens=tokens
    )
    evidence = dict(out.get("evidence") or {})
    evidence["catalog_matches"] = result
    out["evidence"] = evidence
    if result["match_count"]:
        out["catalog_match_count"] = result["match_count"]
        # Preliminary commercial evidence can support quote-worthy outreach
        out["preliminary_catalog_pricing"] = True
    return out


def catalog_first_opportunity_candidates(
    db: Session,
    *,
    supplier_id: str | None = None,
    limit: int = 50,
) -> dict[str, Any]:
    """Catalog-first scan: products we stock/can source → find related open opps.

    Returns match pairs; does not create duplicate opportunity systems.
    """
    q = db.query(CatalogProduct)
    if supplier_id:
        q = q.filter(CatalogProduct.supplier_id == supplier_id)
    products = q.order_by(CatalogProduct.row_index.desc()).limit(limit).all()

    pairs: list[dict[str, Any]] = []
    for p in products:
        if not (p.mpn or "").strip():
            continue
        opps = (
            db.query(Opportunity)
            .filter(
                Opportunity.status.in_(["saved", "pursuing", "open", "active"]),
            )
            .limit(200)
            .all()
        )
        # Match when opportunity text/meta mentions MPN
        mpn_l = (p.mpn or "").strip().lower()
        for o in opps:
            blob = " ".join(
                [
                    str(o.title or ""),
                    str(o.display_title or ""),
                    str(o.product_category or ""),
                    str(o.solicitation_number or ""),
                ]
            ).lower()
            if mpn_l and mpn_l in blob:
                pairs.append(
                    {
                        "discovery_mode": "catalog_first",
                        "catalog_product": catalog_product_to_match_hint(p),
                        "opportunity_id": str(o.id),
                        "opportunity_title": o.display_title or o.title,
                        "readiness_stage": getattr(o, "readiness_stage", None),
                    }
                )
    return {
        "ok": True,
        "discovery_mode": "catalog_first",
        "pair_count": len(pairs),
        "pairs": pairs,
        "note": "Pairs feed Sam sourcing workspace; same Opportunity rows as contract-first.",
    }
