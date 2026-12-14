// Background worker of "Save to Kipple" (SPEC D47): the right-click menu, the waiting list, and
// the badge that counts saves still waiting for Kipple.

import { SAVE_URL, readTab } from './kipple.js';
import { createQueue } from './queue.js';

const queue = createQueue({ storage: chrome.storage.local, saveUrl: SAVE_URL });
const RETRY_ALARM = 'send-waiting-saves';
const WAITING_COLOUR = '#f5a524';
const SAVED_COLOUR = '#cbf35c';

chrome.runtime.onInstalled.addListener(() => {
  chrome.contextMenus.removeAll(() => {
    chrome.contextMenus.create({ id: 'save-link', title: 'Save link to Kipple', contexts: ['link'] });
    chrome.contextMenus.create({ id: 'save-page', title: 'Save this page to Kipple', contexts: ['page'] });
  });
  showWaiting();
});

// Alarms may not survive a browser restart, so make sure the retry is always scheduled.
chrome.alarms.get(RETRY_ALARM).then((alarm) => {
  if (!alarm) chrome.alarms.create(RETRY_ALARM, { periodInMinutes: 1 });
});
chrome.alarms.onAlarm.addListener((alarm) => {
  if (alarm.name === RETRY_ALARM) sendWaiting();
});
chrome.runtime.onStartup.addListener(() => sendWaiting());

async function sendWaiting() {
  await queue.flush();
  await showWaiting();
}

async function showWaiting() {
  const { waiting } = await queue.status();
  await chrome.action.setBadgeBackgroundColor({ color: WAITING_COLOUR });
  await chrome.action.setBadgeText({ text: waiting.length ? String(waiting.length) : '' });
  await chrome.action.setTitle({
    title: waiting.length
      ? `Save to Kipple: ${waiting.length} waiting for Kipple to be running`
      : 'Save to Kipple',
  });
}

async function flashSaved() {
  await chrome.action.setBadgeBackgroundColor({ color: SAVED_COLOUR });
  await chrome.action.setBadgeText({ text: '✓' });
  setTimeout(showWaiting, 2500);
}

chrome.contextMenus.onClicked.addListener(async (info, tab) => {
  let save;
  if (info.menuItemId === 'save-link' && info.linkUrl) {
    save = { url: info.linkUrl, title: info.selectionText || null };
  } else if (info.menuItemId === 'save-page' && tab && tab.url) {
    const extra = await readTab(tab, chrome.scripting);
    save = { url: tab.url, title: tab.title || null, chat: extra.chat, page_text: extra.page_text };
  } else {
    return;
  }
  const outcome = await queue.save({ ...save, saved_at: new Date().toISOString() });
  if (outcome.ok) await flashSaved();
  else await showWaiting();
});

// The popup asks for these; the answer comes back later, hence `return true`.
chrome.runtime.onMessage.addListener((message, _sender, reply) => {
  const handlers = {
    save: () => queue.save(message.save),
    status: () => queue.status(),
    retry: () => queue.flush().then(() => queue.status()),
    discard: () => queue.discard(message.id).then(() => queue.status()),
    clearRefused: () => queue.clearRefused().then(() => queue.status()),
  };
  const handle = message && handlers[message.type];
  if (!handle) return false;
  handle().then(
    async (answer) => {
      await showWaiting();
      reply(answer);
    },
    (error) => reply({ error: String((error && error.message) || error) }),
  );
  return true;
});
