# Agent entrypoint

Read this file first. It applies to every agent (Claude, Codex, ChatGPT or any other) working in this repository, and it works without conversation history. `CLAUDE.md` imports it.

## Read before you act

1. The parent epic, [#1](https://github.com/glamcoder/heren11-analytics/issues/1), and the issue you are working on, including its comments.
2. The accepted decision records in [`docs/decisions/`](docs/decisions/). Where an older instruction conflicts with an accepted ADR, the ADR wins (see the register in [`docs/decisions/README.md`](docs/decisions/README.md)).
3. The collaboration protocol, [`docs/agent-collaboration.md`](docs/agent-collaboration.md): roles, claiming, branches, review and merge.
4. The contracts and skills for the area you touch:

| Area | Read |
|---|---|
| Nevobo sync, league analytics | `README.md`, `scripts/sync.py`, `scripts/analyze.py` |
| Recording exports and analytics | `.claude/skills/volleyball-match-analysis/SKILL.md`, `docs/recording-data-contract.md`, `docs/player-analytics-standard.md`, `scripts/analyze_recordings.py` |
| Precomputed authoring bundle (recording evidence for a report week) | `docs/authoring-bundle.md`, `scripts/authoring_bundle.py` |
| Weekly intelligence | `.claude/skills/weekly-championship-intelligence/SKILL.md`, `docs/briefing-agent-contract.md` |
| Match reviews, briefings | `docs/match-review-contract.md`, `.claude/skills/post-match-review/`, `.claude/skills/pre-game-briefing/` |
| HS11 rotations and playing conventions | `docs/hs11-rotation-reference.md` |
| Rotation pilot (pending approval) | `docs/rotation-pilot.md`, `scripts/rotation_pilot.py` |
| Report language and amateur audience | `docs/report-language-policy.md` |
| Report quality and layout | `docs/authoring-rule-map.md`, `docs/report-depth-standard.md`, `docs/report-style-guide.md`, `docs/report-kit.md` |
| Website | `scripts/build_site.py`, `site/` |
| Reconciliation, readiness | `docs/reconciliation.md`, `docs/data-freshness.md` |
| Recording publication atomicity | `docs/data-freshness.md`, `scripts/publish_recording.sh`, `scripts/check_publication_atomicity.py`, `scripts/hooks/pre-push` |
| Remote archive finalization (PR candidates) | `docs/remote-archive-finalization.md`, `scripts/archive_candidate.py` |
| Privacy | `docs/public-data-policy.md`, `scripts/check_public_privacy.py` |
| Independent review | `docs/codex-review.md`, `scripts/agent/codex_review.py` |
| Local task dispatcher | `docs/local-dispatcher.md`, `scripts/agent/dispatch.py` |

## Non-negotiable boundaries

- **Public repository.** Every tracked file, issue, PR, commit message and review log is public. Never write player names, name-to-number mappings, health or injury details, private notes, credentials, raw footage, identifiable images or private logs there. Do not copy a sensitive detail into an issue to describe an exposure. Private material stays in ignored paths (`recordings/video/`, `recordings/work/`).
- **Evidence.** Nevobo is authoritative for official results. The scoreboard API and video overlay are one observational source. Never change official scores, fabricate rallies or bridge gaps. Preserve raw evidence and provenance; derived artifacts may be regenerated.
- **Git.** Work on a scoped branch or worktree, one writer per issue or overlapping file set. Never force-push `main`, rewrite history or change repository visibility. Leave unrelated local changes intact.
- **No unbounded automation.** No autonomous merges outside the recorded merge policy, no agent-to-agent loops, no credential or billing changes, no automatic external posting.
- **Delivery is web-only.** No PDF generation.

## Commands

Requires Python 3.11 or newer (CI uses the `ubuntu-latest` Python 3); some reconciliation tests fail on 3.9.

```sh
python3 -m unittest discover -s scripts -p 'test_*.py'   # full regression suite
python3 scripts/build_site.py                             # build _site/ from verified archives
```

## Reporting work

Claim an issue before starting and hand off with the comment format in `docs/agent-collaboration.md`. Report checks you ran and their actual results, not intentions. Escalate unresolved correctness, privacy or policy questions on the issue instead of deciding them silently.
