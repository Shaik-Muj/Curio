// Shared by the popup and the background worker of "Save to Kipple" (SPEC D46, D47).
// Kipple itself decides what kind of save a link is; the kinds here only label the popup.

export const KIPPLE = 'http://127.0.0.1:8000';
export const SAVE_URL = `${KIPPLE}/api/save`;

const CHAT_RE =
  /^https:\/\/claude\.ai\/chat\/([0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12})(?:[/?#]|$)/;
const VIDEO_ID = /^[\w-]{11}$/;

export const KINDS = {
  claude: { kind: 'claude', label: 'Claude chat' },
  youtube: { kind: 'youtube', label: 'YouTube video' },
  x: { kind: 'x', label: 'X post' },
  page: { kind: 'page', label: 'Web page' },
};

// What each site adds to its tab titles; "(3) " in front is YouTube's notification count.
const SUFFIXES = { youtube: ' - YouTube', x: ' / X', claude: ' - Claude' };

/** The chat's id when `url` is a claude.ai chat, else null. */
export function claudeChatId(url) {
  const match = CHAT_RE.exec(url || '');
  return match ? match[1] : null;
}

/** What kind of page this is, or null when it isn't a web page (chrome://, file://, ...). */
export function kindOf(url) {
  let u;
  try {
    u = new URL(url);
  } catch {
    return null;
  }
  if (u.protocol !== 'http:' && u.protocol !== 'https:') return null;
  if (claudeChatId(url)) return KINDS.claude;
  const host = u.hostname.toLowerCase().replace(/^(www|m|music|mobile)\./, '');
  const segs = u.pathname.split('/').filter(Boolean);
  if (host === 'youtube.com') {
    if (segs.length === 1 && segs[0] === 'watch' && u.searchParams.get('v')) return KINDS.youtube;
    if (segs.length >= 2 && ['shorts', 'live', 'embed'].includes(segs[0]) && VIDEO_ID.test(segs[1])) {
      return KINDS.youtube;
    }
  }
  if (host === 'youtu.be' && segs.length >= 1 && VIDEO_ID.test(segs[0])) return KINDS.youtube;
  if ((host === 'x.com' || host === 'twitter.com') && segs.length >= 3) {
    if (['status', 'statuses'].includes(segs[1]) && /^\d+$/.test(segs[2])) return KINDS.x;
  }
  return KINDS.page;
}

/** The tab's title without what the site adds to it. */
export function displayTitle(title, kind) {
  let text = (title || '').replace(/\s+/g, ' ').trim();
  const suffix = SUFFIXES[kind];
  if (suffix) {
    text = text.replace(/^\(\d+\+?\)\s+/, '');
    if (text.endsWith(suffix) && text.length > suffix.length) text = text.slice(0, -suffix.length).trim();
  }
  return text;
}

/**
 * On a claude.ai chat, read the chat from the page the user is looking at; {} elsewhere.
 * Returns { chat, page_text, read_error } (see readClaudeChat).
 */
export async function readTab(tab, scripting) {
  const chatId = claudeChatId(tab && tab.url);
  if (!chatId) return {};
  try {
    const [frame] = await scripting.executeScript({
      target: { tabId: tab.id },
      func: readClaudeChat,
      args: [chatId],
    });
    const found = frame && frame.result;
    if (!found) return { read_error: 'the page did not answer' };
    return { chat: found.chat, page_text: found.pageText, read_error: found.error };
  } catch (error) {
    return { read_error: String((error && error.message) || error) };
  }
}

/**
 * Runs inside the claude.ai tab (so it must not use anything outside itself). Loads the chat
 * the way claude.ai's own page does, with the user's session; this address is not an official
 * API and may change (D47). Keeps only what Kipple's Claude importer reads: never tool outputs
 * or the text of attached files. If the chat can't be loaded, returns the text on the screen,
 * which may miss messages claude.ai hasn't drawn.
 */
export async function readClaudeChat(chatId) {
  const LIMIT = 2_000_000;
  const getJson = async (path) => {
    const response = await fetch(location.origin + path, {
      credentials: 'include',
      headers: { accept: 'application/json' },
    });
    if (!response.ok) throw new Error(`claude.ai answered ${response.status}`);
    return response.json();
  };
  const isObject = (value) => value !== null && typeof value === 'object';
  const blocks = (content) =>
    Array.isArray(content)
      ? content.filter(isObject).map((block) => {
          const kept = { type: block.type };
          if (block.type === 'text' && typeof block.text === 'string') kept.text = block.text;
          if (block.type === 'tool_use' && typeof block.name === 'string') kept.name = block.name;
          return kept;
        })
      : undefined;
  const trim = (chat) => ({
    uuid: chat.uuid,
    name: chat.name,
    created_at: chat.created_at,
    updated_at: chat.updated_at,
    current_leaf_message_uuid: chat.current_leaf_message_uuid,
    chat_messages: (Array.isArray(chat.chat_messages) ? chat.chat_messages : [])
      .filter(isObject)
      .map((m) => ({
        uuid: m.uuid,
        parent_message_uuid: m.parent_message_uuid,
        sender: m.sender,
        created_at: m.created_at,
        text: typeof m.text === 'string' ? m.text : undefined,
        content: blocks(m.content),
        attachments: (Array.isArray(m.attachments) ? m.attachments : [])
          .filter((a) => isObject(a) && a.file_name)
          .map((a) => ({ file_name: String(a.file_name) })),
      })),
  });
  const screenText = () => {
    const root = document.querySelector('main') || document.body;
    const text = ((root && root.innerText) || '').trim();
    return text ? text.slice(0, LIMIT) : null;
  };
  const tried = new Set();
  const fromOrg = async (org) => {
    if (!org || tried.has(org)) return null;
    tried.add(org);
    try {
      const chat = await getJson(
        `/api/organizations/${encodeURIComponent(org)}/chat_conversations/${chatId}` +
          '?tree=True&rendering_mode=messages&render_all_tools=true',
      );
      return isObject(chat) && chat.uuid === chatId ? trim(chat) : null;
    } catch {
      return null;
    }
  };
  try {
    const cookie = /(?:^|;\s*)lastActiveOrg=([^;]+)/.exec(document.cookie);
    let chat = await fromOrg(cookie && decodeURIComponent(cookie[1]));
    if (!chat) {
      const orgs = await getJson('/api/organizations');
      for (const org of Array.isArray(orgs) ? orgs : []) {
        chat = await fromOrg(isObject(org) ? org.uuid : null);
        if (chat) break;
      }
    }
    if (chat) return { chat, pageText: null, error: null };
    throw new Error('the chat was not found');
  } catch (error) {
    return { chat: null, pageText: screenText(), error: String((error && error.message) || error) };
  }
}
