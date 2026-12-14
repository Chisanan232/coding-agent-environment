---
name: purpose-led-copywriting
description: Write, refine or review public product and company copy, brand positioning, taglines, websites, product catalogues, landing pages and README introductions. Preserve the product's reason to exist, express it memorably, explain its value plainly, and keep capability and release claims evidence-bound.
metadata:
  version: "1"
---

# Purpose-led copywriting

Poetic, not vague. Philosophical, not difficult. Technically grounded, not a specification dump. Commercially meaningful, never exaggerated.

## 1. Establish the product's identity before writing

Read the current owner-approved product thesis/north star, positioning decisions, product-owned README and relevant release evidence. Inspect the actual surface and the approved copy it replaces. Resolve differences between intent, implemented capabilities, tagged versions and publicly available offerings. Do not silently treat an outdated page, a development manifest or a marketing claim as authoritative release evidence.

Privately answer: What fundamental problem makes this product necessary? What changes for the intended user? Which concept does it own that a neighboring product does not? Which capabilities and limitations are substantiated? What public information may be disclosed? If a core identity is genuinely unresolved, mark the conflict for the owner; do not invent a new positioning.

## 2. Four layers, in order

| Layer | Purpose | Recommended compact treatment |
|---|---|---|
| Philosophy | Express the defining idea, not a list of features. | One memorable line; a metaphor may reinforce the product's identity. |
| Purpose | Explain why the product should exist even if its implementation changes. | One or two plain sentences about a human or business problem. |
| Value | Explain who benefits and what they can actually do differently. | One short audience phrase and a concrete benefit or mechanism. |
| Reality | State what the current offering actually supports. | Accurate maturity/version and material scope limits adjacent to the claim. |

These are meaning layers, not mandatory visible headings. Adapt to the surface and preserve useful existing layout. A company hero can combine philosophy and value; a product card can expand purpose and reality in its existing detail area. For Atlas-like fields, map tagline to Philosophy, why to Purpose, who/problem to Value, availability/versionStatus to Reality. Keep focus chips semantic, short and distinguishable.

Do not substitute a feature for the reason to exist: permissions and audit logs can be means to governance, not the mission itself. The first sentence should still make sense if a specific feature is later replaced. Equally, do not turn a future mission into a claim that the capability is already shipped.

## 3. Voice and portfolio coherence

Use a distinctive, restrained and confident voice. Use the owner's approved metaphors and names where they carry meaning. Preserve strong existing taglines instead of forcing uniform syntax across unrelated products. Technical nouns are welcome when essential (e.g. governance, evidence, authorization); explain them in ordinary language rather than erasing the concept. Avoid feature inventories, generic AI hype, unnecessary superlatives, repetitive disclaimers, and metaphors that obscure the actual product.

Ask one fundamental question per product. A family of related products may share principles but must not collapse into interchangeable descriptions or imply hard dependencies that do not exist. For company copy, explain the shared purpose at company altitude; do not make one product's current feature set the company's entire identity.

Use progressive disclosure: a reader should grasp the central value within roughly 10–30 seconds (a design target, not a measured outcome). Keep the first screen short. Put implementation detail in product documentation, not marketing summaries. Essential qualifiers travel with the claim wherever it appears, including mobile, social metadata and excerpts.

## 4. Truth and public-surface boundary

Separate intent, verified current behavior, maturity, tagged release and availability. Preview, research, source-only and invite-only are not GA. Do not infer protection, enforcement, savings, reliability, measured outcomes, installability or platform support from ambition, tests or version numbers. Use bounded language and link to the product's verified source of truth; if material evidence is missing, narrow the claim or explicitly mark it unverified. Never bury a material qualifier behind a link or decorative hover. Do not expose private products, repositories, credentials, unreleased features or internal evidence on public surfaces. A preview URL or client-side flag is not a publication gate.

Read project-specific approval, privacy, and release rules. This instruction-only skill does not authorize changes, publishing, deployment, or bypassing review. Use evidence-first-briefing for persistent engineering records; use creative-frontend-engineering for visual implementation and acceptance-validation for rendered QA. Keep product-specific facts and owner-approved examples in their owning repository, not this portable generic skill.

## 5. Review workflow

1. Identify the existing brand voice and the product's single defining idea; write a short internal evidence map (claim, source/revision, maturity, boundary).
2. Draft the four layers; compare to the old wording and adjacent products. Keep good wording unless a real discrepancy warrants change.
3. Read it as a new user: can they explain why the product exists, who it is for, and what it helps them do without knowing the architecture?
4. Review each material claim against actual release evidence and public authorization. Check directness, distinctive identity, factual scope and concision. A beautiful but unsupported claim is a blocking defect.
5. Inspect the actual surface at desktop and compact widths. Check wrapping, clipped content, accessible names, selection/hover synchronization, metadata and links. Preserve approved layout/art/interaction unless a change is explicitly requested.
6. Deliver the semantic delta, before/after for meaningful wording, source references, exact revision, test evidence and remaining uncertainty. Do not claim rendered review or live link verification from static tests. Follow existing PR and publication gates.

## 6. Evaluation examples (synthetic, not product claims)

- Feature-led: "Policy checks, permissions and logs." Purpose-led: "Autonomy needs governance." Then explain how the supported actions are evaluated against policy and recorded; specify the actual inspection boundary.
- Too abstract: "Unlock limitless intelligence." Replace with a defining principle and a concrete user problem; never claim unlimited capability.
- Overclaim: "Stops every unauthorized action." If only a routed path is inspected, state that scope in the same sentence. Do not use a footnote to rescue an absolute headline.
- Wrong product boundary: an evidence verifier should explain how claims are checked against observed execution; an authorization tool should explain who may act. Neither needs to pretend to be the other's governance layer.
- Maturity drift: a candidate tag is not a stable release; a local prototype is not a hosted service. Keep the correct label and do not invent a public install link.

Acceptance: every material claim supported and scoped, public identity authorized, core idea distinguishable, explanation intelligible to a first-time reader, strong approved copy preserved, and no visual regression asserted without rendered evidence. Treat wording quality as a reasoned review, not a fake numerical score.
