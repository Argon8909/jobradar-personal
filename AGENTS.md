# AGENTS.md — JobRadar

## Scope and authority
These instructions apply throughout the repository. JobRadar uses adapted Spec-Driven Development (SDD). Confluence is the authoritative source of product requirements and approved design decisions; GitHub contains code, tests and pinned specification snapshots. Do not treat this file as a product specification.

Methodology (Confluence, initial revision 1):
- [SDD development regulation](https://arkadijgoncarov.atlassian.net/wiki/spaces/JOBRADAR/pages/6946818)
- [Documentation rules](https://arkadijgoncarov.atlassian.net/wiki/spaces/JOBRADAR/pages/6848537)
- [Release specification template](https://arkadijgoncarov.atlassian.net/wiki/spaces/JOBRADAR/pages/6946848)
- [Audit, testing and acceptance](https://arkadijgoncarov.atlassian.net/wiki/spaces/JOBRADAR/pages/6946870)

Read the applicable release documents, referenced requirements and approved snapshot before implementation. Consult docs/reference/sources.json for page IDs and revisions. If a necessary source is missing, inaccessible, stale or contradictory, report the gap; do not infer approval or silently substitute another revision. An exploratory concept or backlog item is not authorization to implement.

## Branch and scope
- Verify the current branch, base commit and working tree before changing files. Work only in the requested branch and scope. Preserve unrelated user changes.
- jobradar-v0.2: stabilize, audit, fix defects and prepare acceptance of the approved v0.2 scope. Do not retroactively require a new documentation format or introduce v0.3 features.
- jobradar-v0.3: design only until the owner approves the release scope and authorizes implementation. Before implementation, synchronize with the accepted v0.2 baseline (or another explicitly agreed baseline), preserving v0.3 documentation. Do not perform that synchronization without authorization.
- Do not merge, rewrite history, force-push, or modify other branches unless explicitly requested.

## Before implementing
1. Identify applicable FR, BR, NFR, release restrictions, acceptance criteria (AC) and their approved revisions.
2. Check Definition of Ready: scope, behavior, dependencies, necessary design, verifiable AC and pinned specification; resolve blocking gaps before dependent work.
3. For nontrivial changes, decompose into bounded tasks with IDs, requirement/AC references, dependencies, expected outcomes and verification methods. Keep the plan proportionate to the task.
4. Audit or design requests are read-only unless the user explicitly authorizes modifications.

## Implementation boundaries
- Codex may choose reversible internal implementation details and fix defects within approved behavior, architecture and contracts.
- Changes to business logic, release scope, approved architecture, external contracts or agreed data model require owner approval. Report conflicts with evidence, affected IDs, options and consequences; stop dependent work, continue independent authorized work where safe.
- Preserve existing functionality outside the approved change. Do not invent business rules, silently reduce acceptance criteria or implement deferred features.
- Respect the existing Python modular monolith, Flask, Playwright, SQLite and DeepSeek design unless an approved specification says otherwise. Do not introduce new infrastructure solely as a convenience.
- Preserve data integrity and compatibility; evaluate migrations on a copy, not the user's working database.

## Documentation
- FR = what the product does; BR = behavior rules; NFR = quality requirements. Keep these independent of releases. Release documents reference those IDs and describe scope, differences, partial coverage, constraints and acceptance criteria.
- Preserve numbering, links, structure and historical decisions; avoid duplicate requirements. Do not mark draft decisions as approved or implemented requirements as automatically approved.
- Update product specifications in Confluence only after authorization; snapshots are not independent product specs. Preserve approved source revisions and record any authorized changes in docs/reference/sources.json and relevant release materials.
- Maintain traceability: requirement / covered portion -> AC -> task -> test or other evidence -> actual result. Reuse existing release artifacts instead of unnecessary new registers.

## Testing and verification
- Read README.md, pyproject.toml and the current branch's test instructions before selecting commands. Use the existing unittest infrastructure.
- Run relevant unit, integration, browser and regression tests; before declaring technical completion run the full applicable regression suite. Typical commands where directories exist: python -m unittest discover -s tests/v01 -q; python -m unittest discover -s tests/v02 -q; python -m unittest discover -s tests/browser -q; python -m unittest discover -s tests -q.
- Add regression tests for reproducible defects where feasible. Do not delete, weaken or skip tests merely to obtain a passing result. Report unavailable dependencies, skipped tests and failures explicitly.
- Use temporary databases and controlled test fixtures. Automated tests must not make live HH.ru or paid DeepSeek requests by default.
- Verify LLM contracts, tool arguments, permissions, confirmation, context, limits, retries and failure handling independently of model wording. Mocked responses do not prove live model quality or real source compatibility.
- Real integration and local acceptance checks require the owner's authorization, agreed limits and a safe test environment; do not use production credentials or alter working data without permission. Do not bypass CAPTCHA or source restrictions.
- Never expose or commit .env files, API keys, cookies, browser profiles, personal data or unsanitized diagnostic logs. The repository is public.

## Completion and reporting
For each authorized implementation, report the branch and exact commit (if committed), specification revision or snapshot, completed tasks and requirement/AC coverage, changed files, commands and actual test results, defects, limitations and unverified checks. Distinguish evidence independently observed from prior reports. Audit the implementation against the approved specification, not merely the task plan. Do not claim completion where mandatory technical checks have failed or were not run.

Technical completion is not product acceptance. The owner alone accepts a specific commit after all mandatory acceptance criteria, including applicable real integration checks, have passed and residual nonblocking defects are explicitly agreed. Record acceptance only after explicit confirmation. No silent waivers.

## OpenSpec and agent roles

The alternative OpenSpec development branch uses the project-level OpenSpec configuration and installed skills. Existing branch-specific restrictions above remain applicable to their respective branches. In the OpenSpec branch, stabilize the approved baseline; do not assume future features or a proposed technical specification are approved. Use Confluence as the authority, and pinned OpenSpec artifacts as implementation specifications. If approval, source revisions, scope or acceptance criteria cannot be verified, report the blocker.

Before starting a task, identify the role requested by the owner and read the matching instructions:
- Developer: [docs/agents/developer.md](docs/agents/developer.md)
- Reviewer: [docs/agents/reviewer.md](docs/agents/reviewer.md)
- Tester: [docs/agents/tester.md](docs/agents/tester.md)

If the role is not specified and cannot be determined unambiguously, ask before making changes. Audit, exploration and review do not authorize implementation. Role files supplement these shared rules; they cannot override approved requirements or safety restrictions.

For each OpenSpec change: audit and prepare the proposal, design, delta specifications and tasks; obtain owner approval before implementation; Developer implements and reports; Reviewer independently reviews the actual diff and approved specifications; Tester independently checks behavior and records evidence; defects return to Developer and the revised commit is checked again. Reviewer and Tester may be combined in a session separate from Developer. Do not equate role files or a successful validation command with actual independent review. The owner alone accepts a specific verified revision. Archive only after independent review, required testing and explicit owner acceptance. Do not silently waive blocking or mandatory checks.

Write new documentation, OpenSpec artifacts and role reports in Russian. Do not expose secrets or private information in repository artifacts. 
