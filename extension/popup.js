// The "Save to Kipple" popup (SPEC D47). Builds everything with DOM calls and text nodes: titles
// come from web pages, so nothing is ever parsed as HTML.

import { displayTitle, kindOf, readTab } from './kipple.js';

const $ = (id) => document.getElementById(id);
const CLOSE_AFTER_MS = 1200;

function h(tag, className, ...children) {
  const node = document.createElement(tag);
  if (className) node.className = className;
  for (const child of children) node.append(child);
  return node;
}

function say(text, tone) {
  $('status').textContent = text;
  $('status').className = `status ${tone || ''}`.trim();
}

const ask = (message) => chrome.runtime.sendMessage(message);

function showLists(state) {
  if (!state || state.error) return;
  const { waiting = [], refused = [] } = state;
  $('waiting').hidden = waiting.length === 0;
  $('waiting-count').textContent = waiting.length ? String(waiting.length) : '';
  $('waiting-list').replaceChildren(
    ...waiting.map((entry) => {
      const remove = h('button', 'ghost small', 'Remove');
      remove.type = 'button';
      remove.title = 'Forget this save';
      remove.addEventListener('click', async () => showLists(await ask({ type: 'discard', id: entry.id })));
      return h(
        'li',
        '',
        h('span', 'what', h('span', 't', entry.title || entry.url), h('span', 'e', entry.last_error || 'not sent yet')),
        remove,
      );
    }),
  );
  $('refused').hidden = refused.length === 0;
  $('refused-list').replaceChildren(
    ...refused.map((entry) =>
      h('li', '', h('span', 'what', h('span', 't', entry.title || entry.url), h('span', 'e', entry.message))),
    ),
  );
}

$('retry').addEventListener('click', async () => {
  $('retry').disabled = true;
  showLists(await ask({ type: 'retry' }));
  $('retry').disabled = false;
});
$('clear').addEventListener('click', async () => showLists(await ask({ type: 'clearRefused' })));

async function start() {
  showLists(await ask({ type: 'status' }));
  const [tab] = await chrome.tabs.query({ active: true, currentWindow: true });
  const kind = tab && kindOf(tab.url);
  if (!kind) {
    say("This is a browser page, not a web page, so there's nothing to save here.", 'bad');
    return;
  }

  $('kind').textContent = kind.label;
  $('title').value = displayTitle(tab.title, kind.kind);
  $('url').textContent = tab.url;
  $('url').title = tab.url;
  $('form').hidden = false;

  let extra = Promise.resolve({});
  if (kind.kind === 'claude') {
    $('title').readOnly = true; // a chat keeps its own name, so a later export matches it
    $('chat').hidden = false;
    $('chat').textContent = 'Reading the whole chat…';
    extra = readTab(tab, chrome.scripting).then((found) => {
      const messages = found.chat && Array.isArray(found.chat.chat_messages) ? found.chat.chat_messages.length : 0;
      if (found.chat) {
        $('chat').textContent = `Whole chat read: ${messages} message${messages === 1 ? '' : 's'}.`;
        if (found.chat.name) $('title').value = found.chat.name;
      } else {
        $('chat').classList.add('warn');
        $('chat').textContent = found.page_text
          ? "Couldn't load the whole chat, so the text on screen will be saved."
          : "Couldn't read the chat, so only its link will be saved.";
      }
      return found;
    });
  }
  if (kind.kind === 'claude') {
    $('note').focus();
  } else {
    $('title').focus();
    $('title').select();
  }

  $('note').addEventListener('keydown', (event) => {
    if (event.key === 'Enter' && (event.ctrlKey || event.metaKey)) $('form').requestSubmit();
  });

  $('form').addEventListener('submit', async (event) => {
    event.preventDefault();
    $('save').disabled = true;
    say('Saving…');
    const found = await extra;
    const outcome = await ask({
      type: 'save',
      save: {
        url: tab.url,
        title: $('title').value.trim() || null,
        note: $('note').value.trim() || null,
        saved_at: new Date().toISOString(),
        chat: found.chat || null,
        page_text: found.page_text || null,
      },
    });
    showLists(await ask({ type: 'status' }));
    if (!outcome || outcome.error) {
      say(`Something went wrong: ${(outcome && outcome.error) || 'no answer'}`, 'bad');
      $('save').disabled = false;
    } else if (outcome.ok) {
      const result = outcome.result || {};
      const done = result.status === 'consumed' ? ' (you marked it done)' : '';
      say(result.created ? 'Saved to Kipple.' : `Already in Kipple${done}.`, 'ok');
      setTimeout(() => window.close(), CLOSE_AFTER_MS);
    } else if (outcome.waiting) {
      say(`${outcome.message}. Kept here, and sent by itself later.`, 'wait');
    } else {
      say(`Not saved: ${outcome.message}`, 'bad');
    }
  });
}

start().catch((error) => say(`Something went wrong: ${error.message || error}`, 'bad'));
