---
title: Lessons
tags: [server, generation, review]
sources: [server/app/lab.py, prompts/lessons, server/app/pipeline/generation.py, server/app/lessons.py, server/app/api/review.py, server/app/review.py, server/app/db/migrations/0021_lessons.sql, server/web/static/app.js]
updated: 2026-12-06
---

# Lessons

`server/app/lessons.py`: the corrections and rejections **the user chose** to show to the model. A lesson belongs to a
profile; its next generations see its active lessons ([Generation](generation.md)). Nothing is learned without the
user's choice. Decision: [`design.md` §7](../../design.md#7-generation-pipeline).

## The table (`0021_lessons.sql`)
`profile_id` (`ON DELETE CASCADE`), `draft_id` (`ON DELETE SET NULL`, unique: one lesson per card), `kind` (`edit` |
`reject`), `note_type`, `before_json` (the card as the model wrote it), `after_json` (as corrected; null for a
rejection), `reason` (≤ 300 characters, may be empty), `active`, `created_at`. The cards are **copied**: a lesson
outlives its card and its document.

## Making one — `from_draft(conn, draft_id, reason, now)`
- From the card's state now: `edited` with fields different from `original_fields_json` → `edit`; `rejected` →
  `reject`; otherwise 422. Made again for the same card, it is updated (and active again).
- **Profile**: the one in the context of the job that wrote the card (a part may be generated with another profile),
  else the document's; none → 422.
- `follow_draft`, called by `review.apply` after every decision: a card that has a lesson keeps it in step (edited
  again: the new "after"; rejected after an edit: a rejection, same reason), or loses it when it is no longer edited nor
  rejected (kept as is, back to review). Bulk actions go through `apply` too.

## In the prompt
- `_base_context` puts `lessons.for_prompt(conn, profile_id)` in the job context: the profile's active lessons, the
  `MAX_SHOWN` (10) most recent, **oldest first**, each field cut at 300 characters. They stay there, for the record, and a
  lesson made meanwhile does not change a generation already queued.
- `lessons_rule(stage, shown)` (generation.py), in the system prompt after the profile's instructions and examples, before
  the closing line (the fixed part, for the prompt cache): the latest `prompts/lessons/<version>.md`, its lines about
  the kinds not shown left out, then one line per lesson:
  `- Corrected (Basic): {"Front": …} → {"Front": …}. Why: trop longue.` or `- Rejected (Basic): {…}. Why: hors sujet.`
- The **selection of facts** (`facts` stage) sees the rejections only: the corrections are about how a card is written.
- A profile without active lessons: the request does not change.
- `run_direct(..., lessons_shown)` for trials.

Tried on a passage of 6 facts with 3 lessons (a question shortened to "Marshal stack: purpose?", an acronym card and a
unit card rejected). Without them: 16–17 cards, questions of 48–50 characters. With a first wording ("follow them for
every card"): 9–11 cards of 28–36 characters, but some too short to make sense alone ("Platform?"). With the final
wording ("go no further than the learner did; every other rule still holds"): 10 and 16 cards of 22–33 characters, in
the learner's form ("Ball call: content? (3)"). No acronym card nor unit card with the lessons, but none either in the
two runs without them: this trial does not test the rejections.

## API
| Method | Path | Does |
|---|---|---|
| POST | `/api/drafts/{id}/lesson` | `{reason?}` → the lesson; 422 if the card is not edited nor rejected, or has no profile |
| DELETE | `/api/drafts/{id}/lesson` | 204, whether there was one or not |
| GET | `/api/profiles/{id}/lessons` | `{lessons: [{id, profile_id, draft_id, kind, note_type, before, after, reason, active, created_at}], reasons, max}`, most recent first |
| PATCH | `/api/lessons/{id}` | `{active?, reason?}` |
| DELETE | `/api/lessons/{id}` | 204 |

A card (`review.to_dict`) carries `lesson: {id, reason}` or null.

## In the UI
- **Edit form** (review and document view): "Apprendre de cette correction", unchecked unless the card already has a
  lesson, with an optional reason (suggestions: `LESSON_REASONS`); unchecking it drops the lesson.
- **After a rejection** in the review: a banner above the next card asks why, in one tap (`lessonChips`: trop évidente,
  hors sujet, fausse, mal formulée, trop longue, autre…); "Annuler" drops it. Ignoring it makes no lesson. In the document
  view, a rejected card offers "En faire une leçon".
- **Profile editor** (`lessonsPanel`, apart from the form, saved at once): each lesson with its before/after, reason and
  date; "Montrer au modèle" switches it on or off, with what the model sees ("vue par le modèle", "trop ancienne",
  "désactivée"); "Supprimer".
- **Laboratory**: a profile variant comes with its lessons, a draft with those of its profile (as once adopted); with
  some, "…, sans ses leçons" / "…, sans les leçons" is offered too, to compare the two blind ([Laboratory](laboratory.md)).
- **Duplicating a profile** copies its lessons (on or off, without their card: `copy_to`); the two then live apart.
