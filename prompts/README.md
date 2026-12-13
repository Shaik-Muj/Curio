# Prompts

These are the prompts sent to the models: `enrich_*` by the worker for every saved item and
`cluster_*` by `backlog cluster` for every topic group that needs a name (both to Claude Haiku),
and `brief_*` by `backlog briefs` for every topic's brief (to Groq's gpt-oss-120b). Edit them
freely; they are read fresh on every run.

| File | What it is |
|---|---|
| `enrich_system.md` | The instructions: who the cards are for, and how to fill each field |
| `enrich_user.md` | The per-item message, built from the placeholders below |
| `cluster_system.md` | How to name a topic group |
| `cluster_user.md` | The per-group message: `$count`, `$current_name`, `$taken_names`, `$members` |
| `brief_system.md` | How to write a topic's brief: what each part holds and how to cite items |
| `brief_user.md` | The per-topic message: `$label`, `$description`, `$count`, `$shown`, `$items` |

The answer's *shape* is fixed in code (`backlog_brain/llm.py`): class `Enrichment` (3 summary
lines, tags, est_minutes and why_saved_guess), class `ClusterName` (label and description) and
class `BriefAnswer` (overview, key ideas, agreements, disagreements, read in full, skip, each
citing item numbers). So you never need to describe JSON here; tune the wording, tone and rules
instead.

After editing `brief_*`, `uv run backlog briefs --all` rewrites every topic's brief (free; the
old versions are kept). A topic whose items and prompts did not change is skipped.

## Placeholders in `enrich_user.md`

Write `$name`. Write `$$` for a literal dollar sign.

| Placeholder | Filled with |
|---|---|
| `$source` | claude, x, youtube, chrome or manual |
| `$url` | the original URL you saved |
| `$title` | the item's title, or "(no title)" |
| `$saved_at` | the date you saved it |
| `$user_note` | your own note (why_saved), or "(none)" |
| `$metadata` | extra lines from the fetcher, e.g. "- Channel: ..." and "- Length: 45 min" |
| `$content_description` | what the content is: article text, video transcript, X post, chat transcript, or "not available" |
| `$content` | the content itself (cut at ENRICH_MAX_CHARS characters, and marked if cut) |

## Tuning loop

```powershell
# 1. edit a prompt file, then re-run one item right away and look at the card:
uv run backlog enrich --item 3
# 2. happy with it? redo every item with the new prompt:
uv run backlog enrich --all
uv run backlog worker --once
```

Results are cached by everything that goes into the request: model, settings, both rendered
prompts and the content. Re-running an item with unchanged prompts and content costs nothing.
Any edit here makes the next run of each item a fresh (billed) call; Haiku 5.5 costs a fraction
of a cent per item.
