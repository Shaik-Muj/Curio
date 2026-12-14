# Save to Kipple (Chrome extension)

One button to save what you are looking at into Kipple: any web page, a YouTube video, an X post,
or a whole claude.ai chat. It sends to Kipple running on this computer; nothing goes anywhere else.

## Install (once)

1. Open `chrome://extensions` in Chrome.
2. Turn on **Developer mode** (top right).
3. Click **Load unpacked** and choose this `extension` folder.
4. Optional: pin it (the puzzle-piece icon in the toolbar, then the pin next to "Save to Kipple").

After editing the files here, press the reload arrow on the extension's card.

## Use

- **Toolbar button** or **Alt+Shift+S**: a small box opens with the title and "why I saved it"
  (optional). Press Enter to save.
- **Right-click** a link: "Save link to Kipple". Right-click a page: "Save this page to Kipple".
- On a **claude.ai chat** the whole chat is saved, the same way as from a Claude data export, so a
  later export doesn't make a duplicate.

Kipple must be running to receive saves: `uv run kipple serve` (and Docker for its database).
If it isn't, saves wait inside the extension (the badge counts them) and are sent by themselves
once it is. The shortcut can be changed at `chrome://extensions/shortcuts`.

## Privacy

The extension can read a page only when you press its button or use its menu. It talks only to
`http://127.0.0.1` (Kipple on this computer). From a claude.ai chat it keeps only the messages'
text, not tool results or the contents of attached files.

To read a chat it uses the same address claude.ai's own page uses. That address is not an official
API, so if claude.ai changes it, the extension falls back to the text on the screen.
