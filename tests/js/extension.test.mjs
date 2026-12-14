// Tests for the "Save to Kipple" extension's own code (run by tests/test_extension_js.py, or
// `node --test "tests/js/*.test.mjs"`). No browser and no network: storage, fetch and the page are stand-ins.

import assert from 'node:assert/strict';
import { test } from 'node:test';

import { claudeChatId, displayTitle, kindOf, readClaudeChat } from '../../extension/kipple.js';
import { createQueue } from '../../extension/queue.js';

const CHAT = '0b1c2d3e-1111-2222-3333-444455556666';

function memoryStorage() {
  const data = {};
  return {
    data,
    async get(key) {
      return key in data ? { [key]: structuredClone(data[key]) } : {};
    },
    async set(changes) {
      for (const [key, value] of Object.entries(changes)) data[key] = structuredClone(value);
    },
  };
}

function answer(status, body) {
  return { ok: status >= 200 && status < 300, status, json: async () => body };
}

/** A stand-in for Kipple: `plan(body, n)` returns a response, or throws when Kipple is off. */
function fakeKipple(plan) {
  const calls = [];
  const fetchImpl = async (_url, init) => {
    const body = JSON.parse(init.body);
    calls.push(body);
    return plan(body, calls.length);
  };
  return { calls, fetchImpl };
}

function queueWith(plan) {
  const storage = memoryStorage();
  const kipple = fakeKipple(plan);
  let n = 0;
  const queue = createQueue({
    storage,
    saveUrl: 'http://127.0.0.1:8000/api/save',
    fetchImpl: kipple.fetchImpl,
    newId: () => `id-${++n}`,
    now: () => new Date('2026-12-14T10:00:00Z'),
  });
  return { queue, storage, calls: kipple.calls };
}

const offline = () => {
  throw new TypeError('Failed to fetch');
};
const saved = (body) => answer(201, { item_id: 1, created: true, source: 'chrome', title: body.title, status: 'saved' });

test('a save Kipple accepts leaves nothing waiting', async () => {
  const { queue, storage, calls } = queueWith(saved);
  const outcome = await queue.save({ url: 'https://example.com/a', title: 'A', note: null });
  assert.equal(outcome.ok, true);
  assert.equal(outcome.result.created, true);
  assert.deepEqual(storage.data.queue, []);
  // only Kipple's fields are sent: no id, no retry counters, no empty values
  assert.deepEqual(calls[0], { url: 'https://example.com/a', title: 'A', saved_at: '2026-12-14T10:00:00.000Z' });
});

test('saves made while Kipple is off wait, then go in order once it is back', async () => {
  let up = false;
  const { queue, storage, calls } = queueWith((body) => (up ? saved(body) : offline()));
  const first = await queue.save({ url: 'https://example.com/1' });
  await queue.save({ url: 'https://example.com/2' });
  assert.equal(first.ok, false);
  assert.equal(first.waiting, true);
  assert.match(first.message, /not running/);
  assert.equal(storage.data.queue.length, 2);
  assert.equal(storage.data.queue[0].tries, 2); // tried again when the second save came
  assert.equal(calls.length, 2); // stops at the first failure: the rest aren't tried
  up = true;
  await queue.flush();
  assert.deepEqual(storage.data.queue, []);
  assert.deepEqual(calls.slice(2).map((c) => c.url), ['https://example.com/1', 'https://example.com/2']);
});

test('a link Kipple refuses is dropped and listed, not retried forever', async () => {
  const { queue, storage } = queueWith(() =>
    answer(422, { detail: [{ loc: ['body', 'url'], msg: "unsupported scheme 'chrome'", type: 'invalid_url' }] }),
  );
  const outcome = await queue.save({ url: 'chrome://newtab', title: 'New tab' });
  assert.equal(outcome.ok, false);
  assert.equal(outcome.waiting, false);
  assert.equal(outcome.message, "Not a web link, so Kipple can't save it");
  assert.deepEqual(storage.data.queue, []);
  assert.equal(storage.data.refused[0].url, 'chrome://newtab');
  await queue.clearRefused();
  assert.deepEqual((await queue.status()).refused, []);
});

test('when the database is down, a save waits but the others are still tried', async () => {
  const { queue, storage, calls } = queueWith((body) =>
    body.url.endsWith('/bad') ? answer(500, null) : saved(body),
  );
  await queue.add({ url: 'https://example.com/bad' });
  await queue.add({ url: 'https://example.com/good' });
  const { outcomes } = await queue.flush();
  assert.equal(outcomes.get('id-1').keep, true);
  assert.match(outcomes.get('id-1').message, /database/);
  assert.equal(outcomes.get('id-2').ok, true);
  assert.deepEqual(storage.data.queue.map((e) => e.url), ['https://example.com/bad']);
  assert.equal(calls.length, 2);
  await queue.discard('id-1');
  assert.deepEqual(storage.data.queue, []);
});

test('saves made at the same moment are each sent exactly once', async () => {
  const { queue, storage, calls } = queueWith(saved);
  const urls = Array.from({ length: 6 }, (_, i) => `https://example.com/${i}`);
  const outcomes = await Promise.all(urls.map((url) => queue.save({ url })));
  assert.ok(outcomes.every((o) => o.ok));
  assert.deepEqual(calls.map((c) => c.url).sort(), [...urls].sort());
  assert.deepEqual(storage.data.queue, []);
});

test('kinds: chats, videos and posts are told apart from other pages', () => {
  assert.equal(kindOf(`https://claude.ai/chat/${CHAT}`).kind, 'claude');
  assert.equal(kindOf(`https://claude.ai/chat/${CHAT}?ref=x`).kind, 'claude');
  assert.equal(kindOf('https://claude.ai/new').kind, 'page');
  assert.equal(kindOf('https://www.youtube.com/watch?v=dQw4w9WgXcQ&t=10').kind, 'youtube');
  assert.equal(kindOf('https://youtube.com/shorts/dQw4w9WgXcQ').kind, 'youtube');
  assert.equal(kindOf('https://youtu.be/dQw4w9WgXcQ').kind, 'youtube');
  assert.equal(kindOf('https://www.youtube.com/@somechannel').kind, 'page');
  assert.equal(kindOf('https://x.com/someone/status/1234567890').kind, 'x');
  assert.equal(kindOf('https://twitter.com/someone/status/1234567890/photo/1').kind, 'x');
  assert.equal(kindOf('https://x.com/home').kind, 'page');
  assert.equal(kindOf('https://example.com/post').kind, 'page');
  assert.equal(kindOf('chrome://newtab/'), null);
  assert.equal(kindOf('file:///C:/notes.txt'), null);
  assert.equal(kindOf('not a link'), null);
  assert.equal(claudeChatId(`https://claude.ai/chat/${CHAT}`), CHAT);
  assert.equal(claudeChatId('https://claude.ai/chat/not-a-uuid'), null);
});

test('titles lose what the site adds to them', () => {
  assert.equal(displayTitle('(3) Never Gonna Give You Up - YouTube', 'youtube'), 'Never Gonna Give You Up');
  assert.equal(displayTitle('Someone on X: "hello" / X', 'x'), 'Someone on X: "hello"');
  assert.equal(displayTitle('Planning a trip - Claude', 'claude'), 'Planning a trip');
  assert.equal(displayTitle('A page - YouTube', 'page'), 'A page - YouTube');
  assert.equal(displayTitle('  spaced \n title ', 'page'), 'spaced title');
  assert.equal(displayTitle(undefined, 'page'), '');
});

// --- reading a claude.ai chat, with the page's fetch, cookie and screen as stand-ins ---

function onClaudePage({ cookie = '', routes = {}, screen = 'what is on screen' }) {
  const requested = [];
  globalThis.location = { origin: 'https://claude.ai' };
  globalThis.document = {
    cookie,
    body: { innerText: screen },
    querySelector: () => ({ innerText: screen }),
  };
  globalThis.fetch = async (url, init) => {
    requested.push(url);
    assert.equal(init.credentials, 'include');
    const path = url.replace('https://claude.ai', '').split('?')[0];
    return path in routes ? answer(200, routes[path]) : answer(404, { error: 'not found' });
  };
  return requested;
}

const conversation = {
  uuid: CHAT,
  name: 'Planning a trip',
  created_at: '2026-12-01T09:00:00Z',
  updated_at: '2026-12-02T09:00:00Z',
  current_leaf_message_uuid: 'm2',
  model: 'something',
  chat_messages: [
    {
      uuid: 'm1', parent_message_uuid: null, sender: 'human', created_at: '2026-12-01T09:00:00Z',
      text: 'Help me plan', content: [{ type: 'text', text: 'Help me plan' }],
      attachments: [{ file_name: 'notes.txt', extracted_content: 'PRIVATE FILE TEXT' }],
    },
    {
      uuid: 'm2', parent_message_uuid: 'm1', sender: 'assistant', created_at: '2026-12-01T09:01:00Z',
      content: [
        { type: 'thinking', thinking: 'hidden thoughts' },
        { type: 'tool_use', name: 'web_search', input: { query: 'secret query' } },
        { type: 'tool_result', content: [{ type: 'text', text: 'TOOL OUTPUT' }] },
        { type: 'text', text: 'Here is a plan' },
      ],
    },
  ],
};

test('a chat is read the way claude.ai loads it, keeping only what Kipple needs', async () => {
  const requested = onClaudePage({
    cookie: 'theme=dark; lastActiveOrg=org-1',
    routes: { [`/api/organizations/org-1/chat_conversations/${CHAT}`]: conversation },
  });
  const found = await readClaudeChat(CHAT);
  assert.equal(found.error, null);
  assert.equal(found.pageText, null);
  assert.equal(found.chat.uuid, CHAT);
  assert.equal(found.chat.chat_messages.length, 2);
  assert.match(requested[0], /tree=True&rendering_mode=messages/);
  const sent = JSON.stringify(found.chat);
  for (const secret of ['PRIVATE FILE TEXT', 'hidden thoughts', 'secret query', 'TOOL OUTPUT', 'something']) {
    assert.ok(!sent.includes(secret), `${secret} must not leave the page`);
  }
  assert.deepEqual(found.chat.chat_messages[0].attachments, [{ file_name: 'notes.txt' }]);
  assert.deepEqual(found.chat.chat_messages[1].content.map((b) => b.type), ['thinking', 'tool_use', 'tool_result', 'text']);
  assert.equal(found.chat.chat_messages[1].content[1].name, 'web_search');
});

test('without the cookie, every organisation is tried', async () => {
  const requested = onClaudePage({
    routes: {
      '/api/organizations': [{ uuid: 'org-a' }, { uuid: 'org-b' }],
      [`/api/organizations/org-b/chat_conversations/${CHAT}`]: conversation,
    },
  });
  const found = await readClaudeChat(CHAT);
  assert.equal(found.chat.name, 'Planning a trip');
  assert.equal(requested.length, 3);
});

test('when the chat cannot be loaded, the text on screen is kept', async () => {
  onClaudePage({ routes: { '/api/organizations': [{ uuid: 'org-a' }] }, screen: '  User: hi\nClaude: hello  ' });
  const found = await readClaudeChat(CHAT);
  assert.equal(found.chat, null);
  assert.equal(found.pageText, 'User: hi\nClaude: hello');
  assert.match(found.error, /not found/);
});
