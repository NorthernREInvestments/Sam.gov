# M3 SUPPLY — MASTER PROCUREMENT STRATEGY, AUTOMATION AND QUALIFICATION DIRECTIVE

**Status:** Governing strategy (adopted 2026-12-04)  
**Canonical companion:** `M3_PROCUREMENT_ENGINE_MASTER_DIRECTIVE.md` (engineering constraints)  
**Owner overrides that supersede GPT wording in this document:**

- **Threshold:** `$10,000 and up, no top limit` (owner, 2026-12-03). Exactly `$10,000` qualifies. There is **no** separate `$100,000` pursuit gate. Where §8 below still mentions a `$100,000` primary pursuit target, treat that as **historical GPT wording** — superseded. Prefer larger contracts operationally when they fit, but do not hard-gate or starve `$10k+` opportunities for a second threshold.
- NextBid remains emergency-locked until owner unlocks.
- DIBBS remains disabled until registration/access are complete.
- Do not raise SAM/OpenAI spending ceilings without owner authorization.
- No automatic bid submission / financing applications / POs without explicit authorization.

---

## 1. Understand the Overall Business Objective

M3 Supply is not building a contract search engine. We are building a continuously operating procurement research, qualification, sourcing, and bidding system designed to identify government contracts that M3 can realistically win, finance, fulfill, and profit from.

The software must operate as the research and operational backbone of the company.

Our long-term competitive advantage should come from:

- Identifying favorable opportunities faster.
- Conducting more thorough research than competing resellers.
- Understanding historical government purchasing behavior.
- Identifying products with demonstrated independent reseller success.
- Obtaining competitive supplier pricing.
- Reducing manual research and bid preparation time.
- Increasing qualified bidding volume without sacrificing quality.
- Making informed pricing decisions based on actual evidence.
- Continuously improving through real bidding and award results.

Our initial operating objective is 10–20 genuinely qualified bids per day, with a targeted 5–10% win rate.

These are operating targets, not guaranteed outcomes. The software must help us measure and work toward these targets rather than assume they have already been achieved.

We are willing to give ourselves adequate preparation time to establish a reliable operation. Do not prioritize artificial urgency, arbitrary processing volume, or immediate bidding at the expense of successful contract fulfillment.

---

## 2. Preserve the Existing Production Improvements

Preserve where they function correctly:

- Completion-first processing.
- Focus batches of 25 opportunities.
- Up to 12 processing steps per selected opportunity (per-visit ceiling).
- Five-minute processing cycles.
- Continuous seven-day operation.
- Continued free processing when paid API budgets are exhausted.
- Centralized actionable Hunt list.
- Separate research, supplier quote, and bid-ready statuses.
- Automated SAM.gov discovery disabled.
- Existing SAM.gov attachment and investigation capabilities retained.
- Existing paid integrations preserved (locked where required).
- `$10,000 and up` threshold, no top limit (owner override of earlier dual-threshold wording).

Do not unnecessarily rebuild the architecture, create redundant systems, duplicate existing functionality, or introduce new regressions.

Passing tests and successful deployment do not establish actual business productivity. Validate real production behavior and actual completed opportunity packages.

---

## 3. Universal Opportunity Intake Across ALL Sources

Every procurement source must feed into one centralized opportunity intake, qualification, research, and pursuit system.

This explicitly includes:

- SAM.gov manual bulk file uploads.
- Existing SAM.gov API functionality.
- NextBid and all existing paid procurement integrations.
- BidNet.
- DIBBS when registration and access become available.
- Existing free state procurement sources.
- Existing free local procurement sources.
- Government purchasing portals.
- Manually uploaded solicitation documents.
- Future procurement sources.

Do not exclude the services we are already paying for.

The source determines how information is acquired. It must not determine how the opportunity is evaluated.

Every opportunity must undergo the same business qualification standards regardless of its origin.

Requirements:

- Normalize incoming opportunity data.
- Deduplicate across all procurement sources.
- Preserve all relevant source references.
- Identify amendments and material changes.
- Combine complementary information from multiple sources.
- Prevent duplicate research and unnecessary API spending.
- Maintain one centralized opportunity record.
- Maintain one centralized pursuit workflow.

Finding the same contract through SAM.gov, NextBid, and another procurement portal must not cause three independent research processes.

Use paid integrations intelligently. Measure the value they provide and preserve existing emergency locks until explicitly authorized to change them.

NextBid remains emergency-locked at present. Do not remove that integration or silently reactivate it.

DIBBS remains disabled until registration and access requirements are satisfied.

---

## 4. SAM.gov Discovery — Current Temporary Operating Strategy

Automated SAM.gov discovery is currently disabled.

The owner will manually download and upload SAM.gov opportunity files until the software demonstrates that it can consistently process the existing opportunity backlog.

The software must use these uploaded files for discovery and initial screening.

Preserve SAM.gov API functionality for:

- Solicitation attachment retrieval.
- Missing opportunity information.
- Targeted investigation.
- Other necessary authorized research.

Preserve the currently established daily limits (900 attachment / 100 investigation) unless explicitly instructed otherwise.

Do not increase existing SAM.gov or OpenAI spending limits.

Do not automatically reactivate SAM.gov discovery.

Before recommending reactivation, demonstrate that M3 can:

- Process daily uploaded opportunity files reliably.
- Complete actionable research faster than new work accumulates.
- Keep the actionable backlog under control.
- Produce sufficient qualified opportunities.
- Operate within existing resource and spending limitations.

Manual uploads are intended to conserve API resources for deeper research rather than initial discovery.

---

## 5. Completion-First, Depth-First Research

The software must prioritize completing opportunities rather than advancing thousands of opportunities through isolated research stages.

We do not want 5,000 partially researched contracts.

We would rather have 20 thoroughly researched opportunities that are genuinely worth pursuing and require only the remaining manual business decisions.

Perform inexpensive initial screening across the available inventory.

After identifying promising opportunities:

1. Select the strongest available candidates.
2. Advance each through every practical automated research step.
3. Complete its research package.
4. Determine whether it is worth human review.
5. Move qualifying opportunities into Worth Reviewing.
6. Continue with the next opportunity.

Limited parallel processing is acceptable when it improves actual throughput.

However, the existing focus batch of 25 must not become another version of advancing large numbers of contracts without completing them.

Prioritize finishing active research before opening unnecessary new research tasks.

If an opportunity is genuinely blocked by an unavailable document, exhausted API allowance, or external dependency, preserve its progress and continue working on other opportunities.

Do not allow a single blocked opportunity to stop productive work.

Immediately stop expensive research when definitive evidence establishes that an opportunity is unsuitable.

---

## 6. CRITICAL CORRECTION — Research Complete Is Not Documents Read

Reading the solicitation is only one component of completing research.

An opportunity must not be marked research-complete merely because the solicitation and attachments have been analyzed.

**Documents Read:** Solicitation documentation has been retrieved and analyzed.

**Research Complete:** All practical automated research has been exhausted (see checklist below). Exhausted does not mean every fact was obtained — missing items must be recorded with sources checked, why unavailable, material impact, and whether manual work can resolve them.

**Worth Reviewing:** Research is complete, and sufficient evidence exists to justify deeper human evaluation.

**Bid Ready:** All material requirements, purchasing costs, supplier commitments, financing, pricing, and owner approval path are confirmed per readiness policy (final post-award financing is not a bid-ready gate; fulfillment funding must not be materially uncertain).

These statuses must never be treated as interchangeable.

Research-complete checklist (practical automated research):

- Complete solicitation retrieval.
- Attachment and amendment retrieval.
- Full solicitation analysis.
- Eligibility verification.
- Exact product identification.
- Quantity verification.
- Specification and compliance analysis.
- Delivery and fulfillment requirements.
- Historical award research.
- Historical winning prices.
- Historical winning companies.
- Independent reseller participation.
- Available competitive bidding information.
- Product sourcing research.
- Publicly available product pricing.
- Supplier identification.
- Available supplier catalog matching.
- Estimated purchasing costs.
- Estimated contract value.
- Estimated profitability.
- Preliminary financing feasibility.
- Remaining risks and unanswered questions.
- Supporting evidence and source links.

Never fabricate missing information. Never represent unsuccessful research as successful. Never repeatedly research the same unresolved issue without a meaningful reason.

---

## 7–23. Selection Strategy, Catalogs, Profitability, Financing, Worth Reviewing, Automation, Ranking, Metrics, Weekend Objective

Full narrative sections from the owner-adopted GPT strategy prompt of 2026-12-04 remain in force except where owner overrides above apply. Key operational points:

### Selection strategy (summary)

Favor independent reseller success, recurring purchasing, verified historical pricing, accessible competition, obtainable products, and real eligibility. Do not invent win probabilities. Distinguish manufacturers vs distributors vs independent resellers vs unknown.

### Value

Do not confuse estimated contract value with confirmed award value, guaranteed revenue, funded amount, cost, profit, or IDIQ ceiling. Prefer opportunities that also have sourcing, eligibility, profitability, financing, and competitive characteristics.

### Deadlines

Prefer best actionable opportunities with adequate prep time — not merely nearest deadlines. Guidance windows (not hard rejection rules): under 3 days only if achievable; 3–7 selective; 7–14 favorable; 14–30 preferred for complex/large; beyond 30 for pipeline.

### Suppliers / catalogs

Lack of catalogs must not stop other research. Sam is expected to import ~4 catalogs (Grainger, TD SYNNEX, Wynn Depot, fourth TBD — do not invent). Capture available fields only. Exact MPN matches preferred; rematch/reassess affected opportunities on catalog import without re-running all expensive steps.

### Profitability & financing

Distinguish preliminary estimates from confirmed math. Flag required supplier price for viability. Distinguish potential / preliminary / conditional / confirmed financing. Never bid-ready with materially uncertain fulfillment funding. Prefer ~6% financing cost of funded amount as a target, not an assumed universal rate.

### Worth Reviewing

Primary destination after exhausted automated research **and** sufficient commercial evidence. Must carry a consolidated research package (opportunity, qualification, historical, supplier/product, financial, remaining manual actions, evidence/uncertainty). Do not dump every research-complete row in; keep the queue valuable.

### Automation boundary

Software does everything practical; humans review, obtain firm quotes, confirm financing/credit, price, approve, submit. Prepare RFQs and draft bid packages. Never auto-submit binding commitments.

### Continuous operation & cost control

24/7 when productive authorized work exists; switch work types when budgets block a path; idle when nothing productive remains. Preserve spending caps. Deduplicate, cache, reuse, prefer deterministic extraction. Track cost and value per completed actionable package.

### Ranking & improvement

Multi-factor explainable ranking — not single-variable. Track real bid outcomes to improve selection; significant strategy changes require owner review.

### Success metrics

Completed research packages, Worth Reviewing adds, supplier quote cycle, submitted bids, win rate, realized profit — not discovery counts or stage-advances. Do not inflate research-complete or Worth Reviewing by lowering standards.

### Weekend objective (immediate)

End-to-end operational workflow before Monday: correct research-complete, auto Worth Reviewing with real packages, catalog ingestion + rematch, profitability + financing dependency accuracy, RFQ prep, spending controls, production validation. Prepare opportunities Sam can discuss with financing companies and suppliers — without assuming financing approval.

### Final principle

Completion over volume. Verified evidence over assumptions. Actionable opportunities over raw discovery statistics. Maximum practical automation before manual intervention. One centralized system across every source. Build a scalable profitable procurement company — not indefinite software occupation.
