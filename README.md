<div align="center">

<img src="src/backlog_brain/web/favicon.svg" width="72" height="72" alt="Kipple logo">

# Kipple

### Read later, *now*.

Kipple gathers everything you saved for later into one private library on your own computer:
YouTube Watch Later, Chrome bookmarks, X bookmarks, Claude chats and any link. It reads each
one, writes you a short card, sorts everything into topics, and tells you what's worth your
time. Claude can then search it for you.

![License: AGPL-3.0](https://img.shields.io/badge/license-AGPL--3.0-blue)
![Python 3.12](https://img.shields.io/badge/python-3.12-3776AB?logo=python&logoColor=white)
![Postgres + pgvector](https://img.shields.io/badge/postgres-pgvector-4169E1?logo=postgresql&logoColor=white)
![MCP server](https://img.shields.io/badge/MCP-Claude%20Code-D97757)
![Chrome extension](https://img.shields.io/badge/Chrome-extension-4285F4?logo=googlechrome&logoColor=white)
![Local first](https://img.shields.io/badge/local--first-no%20telemetry-CBF35C)

[Quick start](#quick-start) · [How it works](#how-it-works) ·
[Save from anywhere](#3-save-from-anywhere-chrome-extension) ·
[Ask Claude](#4-ask-claude-about-your-library) · [Privacy](#privacy) · [Roadmap](#roadmap)

</div>

<p align="center">
  <img src="docs/images/tour.gif" width="880" alt="A tour of Kipple: the home page, a topic with its brief, and a search">
  <br>
  <sub>Shown with made-up demo data. Your own library never leaves your computer.</sub>
</p>

> **kipple** /ˈkɪp.əl/ — Philip K. Dick's word for the useless things that pile up by themselves:
> junk mail, old matchbooks, yesterday's paper. *"Kipple drives out nonkipple."* Kipple turns
> yours back into something worth reading.

## Why

Saving takes one click. Coming back takes forever. Watch Later passes 300 videos, the "Read
later" folder hasn't been opened since the day it was made, and half your Claude chats were
"I'll come back to this".

Kipple turns that pile into something you can use:

- **A card for every save:** what it is, its key point, who it's for, and how long it takes.
- **Topics**, so 150 loose saves become a handful of piles you can choose from.
- **A brief per topic:** what the items say together, where they disagree, which to read in
  full and which you can skip.
- **Search by meaning**, not just by words, on a local web page or straight from Claude.

## Features

| | |
|---|---|
| 📥 **One library** | Import YouTube Watch Later (Google Takeout), Chrome bookmarks, X bookmarks, Claude chats (data export) or any list of links. Running an import again is safe: nothing is duplicated. |
| 🔖 **Save from anywhere** | A Chrome extension saves the page, video or post you're on, or a whole claude.ai chat, with one click or <kbd>Alt</kbd>+<kbd>Shift</kbd>+<kbd>S</kbd>. Saves made while Kipple is off wait and go through later. |
| 🧠 **Read for you** | A background worker reads articles, YouTube captions and X posts. Claude Haiku then writes each card: a summary, tags, reading time and a guess at why you saved it. |
| 🗂️ **Topics** | Local embeddings (BGE-small) and HDBSCAN group similar saves, and Haiku names each group. A topic keeps its identity as your library grows. |
| 📝 **Topic briefs** | A page per topic covering the big picture, key ideas, where sources agree and differ, what to read in full and what to skip. A free open model on Groq writes it from the cards alone. |
| 🤖 **Ask Claude** | An MCP server lets Claude Code search your library, open a topic's brief, mark things done, and handle "save this chat to Kipple". |
| 🔒 **Yours** | The library lives in your own Postgres. There's no account and no telemetry. The only text that leaves your computer is what goes to the AI models you configure (see [Privacy](#privacy)). |
| ✏️ **Tunable** | The prompts are plain Markdown files in [`prompts/`](prompts/). Change the wording, then re-run. |

<table>
  <tr>
    <td width="50%"><img src="docs/images/topics.png" alt="Topics: saves grouped by what they are about, with what's left to read in each"></td>
    <td width="50%"><img src="docs/images/brief.png" alt="A topic's cards next to its brief, which cites the cards by number"></td>
  </tr>
  <tr>
    <td align="center"><sub>Saves sorted into topics, with time left in each</sub></td>
    <td align="center"><sub>A topic's cards next to its brief</sub></td>
  </tr>
</table>

## Quick start

You need [Docker](https://www.docker.com/), Python 3.12 with [uv](https://docs.astral.sh/uv/),
and an [Anthropic API key](https://console.anthropic.com/) for the cards. A
[Groq API key](https://console.groq.com/keys) for topic briefs is optional and free.

```bash
git clone https://github.com/Shaik-Muj/Kipple.git
cd Kipple
cp .env.example .env          # add ANTHROPIC_API_KEY (and GROQ_API_KEY for briefs)
docker compose up -d          # Postgres 16 + pgvector on 127.0.0.1:5433
uv sync
uv run alembic upgrade head
uv run kipple serve          # then open http://127.0.0.1:8000
```

> On Windows PowerShell, use `Copy-Item .env.example .env` for the third line.

### 1. Bring in your backlog

| What | Where to get it | Command |
|---|---|---|
| Claude chats | claude.ai → Settings → Privacy → Export data | `uv run kipple import claude conversations.zip` |
| Chrome bookmarks | Bookmark manager → ⋮ → Export bookmarks | `uv run kipple import chrome bookmarks.html --folder "Read later"` |
| YouTube Watch Later | [Google Takeout](https://takeout.google.com/) → YouTube → playlists | `uv run kipple import youtube "Watch later-videos.csv"` |
| X bookmarks, or any links | a CSV or text file with one link per row | `uv run kipple import urls bookmarks.csv --source x` |

`uv run kipple stats` shows what came in.

### 2. Let Kipple read it

```bash
uv run kipple worker --once   # read, summarise and embed everything new
uv run kipple cluster         # sort into topics (add --dry-run for a free preview)
uv run kipple briefs          # write a brief for each topic
```

YouTube refuses captions to anyone who downloads them too fast. So Kipple reads videos slowly,
about one every 30 seconds with regular pauses. If YouTube blocks it anyway, Kipple stops and
waits rather than trying to get around the block.

### 3. Save from anywhere (Chrome extension)

1. Open `chrome://extensions` and turn on **Developer mode**.
2. Click **Load unpacked** and choose the [`extension/`](extension/) folder.
3. Pin **Save to Kipple** to the toolbar.

On any page, click the button or press <kbd>Alt</kbd>+<kbd>Shift</kbd>+<kbd>S</kbd>, add a note
if you want, and press Enter. You can also right-click a link and choose "Save link to Kipple".
On a claude.ai chat, the whole conversation is saved. More details are in
[extension/README.md](extension/README.md).

### 4. Ask Claude about your library

```bash
claude mcp add kipple -- uv run --directory /path/to/Kipple kipple mcp
```

Claude Code starts Kipple by itself when it needs it. Try asking:

- *"What have I saved about RAG?"*
- *"Show me the brief for my AI agents topic."*
- *"What's the shortest thing I haven't watched yet about interviews?"*
- *"Save this chat to Kipple."*

| Tool | What it does |
|---|---|
| `search_backlog` | Search by meaning and by words, filtered by source or by done / to do |
| `list_clusters` | Your topics, with how much is left in each |
| `get_brief` | A topic's brief, citing the items it draws on |
| `get_item` | One item in full, a part at a time |
| `mark_status` | Mark something done, or to do again |
| `add_to_backlog` | Save a link, or the current chat as a note |

## How it works

```mermaid
flowchart LR
    subgraph In["Ways in"]
        IMP["Importers<br/>Claude · Chrome · YouTube · X · links"]
        EXT["Chrome extension"]
        MCPIN["Claude Code<br/>'save this'"]
        WEB["Web page<br/>'save a link'"]
    end
    IMP --> CAP["capture()<br/>the one write path"]
    EXT --> CAP
    MCPIN --> CAP
    WEB --> CAP
    CAP --> DB[("Postgres + pgvector<br/>items · events · jobs")]
    DB --> WK["Worker<br/>fetch → Haiku card → embed"]
    WK --> DB
    DB --> TOP["Topics<br/>HDBSCAN + Haiku names"]
    TOP --> BR["Briefs<br/>gpt-oss-120b on Groq"]
    DB --> PAGE["Local web page"]
    DB --> MCP["MCP server → Claude Code"]
```

A few choices that keep it simple and safe:

- **One write path.** Every save, whether from an importer, the page, the extension or Claude,
  goes through `capture()`. Saving the same link again never creates a duplicate.
- **Postgres does it all:** storage, vectors (pgvector), full-text search, an append-only event
  log and the job queue. There's no Redis and no separate vector database.
- **Network only in the worker.** Saving is instant and works offline. Pages are read later, and
  links that point into your own network are refused.
- **Small models, cached answers.** Haiku writes cards at low effort, a free open model writes
  briefs, and embeddings run locally. Every AI answer is cached, so re-running costs nothing for
  content that hasn't changed.

Every design decision, with its reason, is in [docs/SPEC.md](docs/SPEC.md).

## Privacy

| Where | What |
|---|---|
| Your computer | Everything: your saves, cards, topics and briefs, in a Postgres database in Docker |
| Anthropic (Claude Haiku) | The text of each item, to write its card; and the titles and summaries of a topic's items, to name it |
| Groq | A topic's cards only (title, summary, tags), to write its brief |
| The web | The pages you saved, fetched by your own computer |
| Nobody else | No account, no analytics, no telemetry |

The Chrome extension can read a page only when you click its button, and it talks only to
`127.0.0.1`. From a claude.ai chat it keeps only the messages: never tool results or the text of
attached files.

## Development

```bash
uv run pytest              # all tests (database tests need `docker compose up -d`)
uv run pytest -m "not db"  # quick unit tests only
uv run ruff check .        # lint
node --test "tests/js/*.test.mjs"   # the extension's tests
```

```
src/backlog_brain/   capture, importers, worker, topics, briefs, search, API, MCP server, web page
extension/           the Chrome extension (Manifest V3, plain JS, no build step)
prompts/             the prompts, as editable Markdown
migrations/          database migrations (Alembic)
docs/SPEC.md         the plan and every decision
```

## Roadmap

- [x] Import from Claude, Chrome, YouTube, X and plain link lists
- [x] Cards by Claude Haiku, local embeddings, search by meaning
- [x] Topics and topic briefs
- [x] Local web page
- [x] MCP server for Claude Code
- [x] Chrome extension, including whole claude.ai chats
- [x] One card per thing: saves of the same link become one, short links and redirects included
- [ ] Gentle reminders about old saves, and a weekly "what I learned" note
- [ ] A hosted version: sign in with Google, use it on your phone, save from claude.ai directly

## Contributing

Issues and pull requests are welcome. Please read [docs/SPEC.md](docs/SPEC.md) first, keep
`uv run ruff check .` clean, and add tests. Tests never call the network or an AI model.

## License

Kipple is free software under the [GNU Affero General Public License v3.0](LICENSE). You can
use it, change it and host it for yourself. If you run a changed version as a service for other
people, you must share your changes under the same licence. The bundled fonts keep their own
SIL Open Font License.

## Thanks

Built on [trafilatura](https://github.com/adbar/trafilatura),
[youtube-transcript-api](https://github.com/jdepoix/youtube-transcript-api),
[sentence-transformers](https://www.sbert.net/) with
[BAAI/bge-small-en-v1.5](https://huggingface.co/BAAI/bge-small-en-v1.5),
[scikit-learn](https://scikit-learn.org/), [pgvector](https://github.com/pgvector/pgvector),
[FastAPI](https://fastapi.tiangolo.com/) and the
[MCP Python SDK](https://github.com/modelcontextprotocol/python-sdk). The fonts, Bricolage
Grotesque and JetBrains Mono, are used under the SIL Open Font License.
