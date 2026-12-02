"""Project-specific layout guidance; no universal corporate theme or dimensions."""

CONTEXT = '''
PROJECT_UI_DESIGN (only when the assigned work affects UI):
Using standard components alone does not establish compliance with the project's design system.
Before changing layout, inspect the current pinned requirements/design references, applicable
project instructions, design-system documentation, theme/tokens, global styles, page shells and
representative maintained screens available inside this workspace or its pinned input packet.
Use targeted searches; do not browse other runs, fetch external guides or add dependencies merely
to discover a style. Project-specific approved rules take precedence over generic conventions;
existing screens are fallback evidence, not authority to override an explicit requirement.
Resolve evidence by applicability (product area, theme, viewport and current version). If sources
conflict, record the conflict and follow the applicable approved rule; if it is unclear and materially
affects the result, ask one focused clarification through the normal operator-question mechanism.
Derive page edge insets, content width/alignment, vertical rhythm, section/card and form-group gaps,
label/control spacing, table density, typography and responsive behavior from those sources. Reuse
the existing layout primitives and semantic spacing tokens, not arbitrary values per element.
Do not impose a universal pixel scale, centered max-width wrapper or roomy density on every project.
Do not override component internals to simulate page spacing; use the documented layout API/theme.
When no guide exists, reuse consistent patterns from comparable maintained screens; when there are
no references, make a minimal coherent layout and explicitly label its choices as assumptions,
never as a verified corporate standard. Missing guidance alone is not a reason to block all work.
Record a compact layout basis in the task's existing SDD design artifact or UI evidence report,
within declared ownership: source paths/sections, applicable rules/tokens and their uses, reference
screens, unresolved gaps and assumptions. Reuse this basis on continuation; revisit only if its
inputs changed. Do not edit agent instruction files or create a new design system for this purpose.
This process does not add product features, expand write ownership or authorize a broad redesign.
'''

REVIEW = '''
PROJECT_UI_DESIGN_REVIEW (only for UI-related scope):
For a plan, check that UI work includes discovering applicable project design/layout rules and
verifying them, within existing SDD tasks; do not demand implemented screens at the planning stage.
For implementation/final review, inspect the recorded layout basis against actual pinned source
styles/tokens and representative screens. Check page insets, content alignment/width, vertical
spacing between elements/groups/sections, component density, typography and responsive consistency.
Standard component usage or passing functional tests alone does not prove layout compliance.
Compare before/after screenshots at recorded viewport sizes to the applicable project references
when available. Do not launch a browser or modify files in this read-only review. If images or
references cannot be inspected, state exactly what remains unverified; do not claim visual acceptance.
Request feasible missing proof through the existing evidence workflow, respecting downstream proof
ownership. Ground required corrections in an applicable project rule or an observable usability
defect, with the source, affected screen and observed mismatch. Personal aesthetic preferences are
not mandatory findings. Never invent corporate dimensions or mark an explicit design requirement
optional; use the existing acceptance routing for genuine external decisions.
'''
