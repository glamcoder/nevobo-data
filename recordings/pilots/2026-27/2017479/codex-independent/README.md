# Match 2017479 — independent Codex pilot evidence

Owner-requested review candidate for issue #44 and future #9 player analytics.
This is deliberately separate from recordings/matches and the production archive.
It is not an accepted recording export, production player sidecar, or authorization
to publish player statistics on the website. No pipeline or schemas changed.

## Provenance

- Season 2026-27, Nevobo match 2017479, Spaarnestad HS11 vs Croonenburg HS2, 4 December 2026.
- Official result 1–3 (21–25, 19–25, 25–21, 9–25).
- Corrected recording export revision 3347b3c; analytics source revision
  0449aacc42513b6cf2d659b6b1ad308974a09e96. PR base
  13c3ee8447ac04186b9dbc56b286f5c34980146d changes only the match review.
- Actual candidate availability 2026-12-11T18:51:25.053386+00:00.
- Original blind benchmark revision 2b62ee8cdeede3ea8854b093aceacc5e3d2120f1.
  Frozen original JSONL SHA-256 2e8500ee892d78bdfa03ace528136fc80825de769315967ecaba039b7facf724.
  The tracked projection preserves structured original observations and hypotheses,
  including an incorrect initial rally F winner; do not treat it as the corrected
  scored input. The unmodified original remains local.
- Video references are non-identifying part1 and relative seconds; no source video
  or original filename is included.

## Files and scope

- player-actions.json: exact validated match-wide player-action pilot input.
- anchors.json: exact validated team rotation pilot input.
- raw-rally-index.json: structured independent review record for every approved
  rally, with original machine-readable timing and action evidence. Private
  free-text notes and local file paths have been omitted.
- blind-benchmark.jsonl: structured projection of the original blind benchmark,
  before reconciliation; not an additional set of scored actions.
- coverage-confidence.json: review and confidence coverage; not a performance claim.

All opponent actor and destination identities are null. HS11 numbers are
match-scoped pseudonyms covered by the owner's standing consent and explicit
11 December 2026 request to commit this pilot evidence for further analysis.
Private notes, footage, identifiable images, names, comparisons with private
annotations and personal information are excluded. This narrow candidate PR
does not amend the general publication policy or bypass the pending #9 contract.

170/170 rally intervals examined, 946 candidate contact/block records, 12 complete
and 158 partial reviews; three reviewed rows have no compatible actions. Five
verified lineup snapshots only. Participant completeness is false. Most rotations
are inferred; two opening serving sides rely on indirect visible evidence.
The complete short-rally sample is purposively selected, so individual rates
are not representative. No claim of a full contact census, independent rotation
acceptance, or synchronized YouTube timeline.

Pending review: S1 r13 technical mapping withheld; S1 r37 observed reception
ending differs from the low-confidence approved technical classification.
Neither changes official winners or scores. Official recording exports and
all archives remain unchanged.

## Reproduction

From repository root, use existing deterministic calculators. Outputs should stay
local until reviewed for production publication:

```sh
p=recordings/pilots/2026-27/2017479/codex-independent
s=recordings/matches/2026-27/2017479
m=data/analytics/video/matches/2017479.json
python3 scripts/player_analytics.py --actions "$p/player-actions.json" \
  --rallies "$s/rallies.csv" --manifest "$s/manifest.json" --match "$m"
python3 scripts/rotation_pilot.py --rallies "$s/rallies.csv" \
  --anchors "$p/anchors.json" --match-json "$m" --out /tmp/2017479-rotation-candidate.json
```

Use the pinned source revision if the approved input hashes change; do not
rebind stale annotations without reconciliation. Rollback is a normal revert of
this candidate-only commit. Public Git history is durable.

## File checksums (SHA-256)
53e12cc124b41d86ff6512951aee43f457610fe0b7165c8062a7b6b8b8ce61e0  anchors.json
8f2be89b76e3ae414ae200675f549f6828277666fb2333b4cd471fb3612c2880  blind-benchmark.jsonl
5bdf7228b79f874449aa97da3aab99e3436ba23ff75fac70881037ac8a475fbe  coverage-confidence.json
883d1b3ecebead2c6a0279e8cee6ac482d9c42b95a8b7486fda77bc8f0411a6a  player-actions.json
e6846d5fb67ffc0467e077a314b85de47cbb7e88d66fdcb7e9ccac7d27ab369a  raw-rally-index.json
