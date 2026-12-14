# samples/ (private, gitignored)

Put real exports here for manual end-to-end runs. Nothing in this folder except this README is
tracked by git.

| Folder | What to drop in | Command |
|---|---|---|
| `claude/` | `conversations.json` (+ `projects.json` if present) from Claude → Settings → Privacy → Export data | `uv run kipple import claude samples/claude/conversations.json` (pending) |
| `chrome/` | Chrome → Bookmarks manager → ⋮ → Export bookmarks (`bookmarks_*.html`) | `uv run kipple import chrome samples/chrome/bookmarks.html` |
| `youtube/` | Google Takeout → YouTube → playlists → `Watch later-videos.csv` (or legacy `Watch later.csv`) | `uv run kipple import youtube "samples/youtube/Watch later-videos.csv"` |
| `x/` | any `.txt`/`.csv` of tweet URLs | `uv run kipple import urls samples/x/bookmarks.csv --source x` |
