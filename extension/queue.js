// The waiting list of saves (SPEC D47). Every save is written to storage first and leaves it
// only once Kipple has it, or once Kipple refuses it for good (a link it can't save). Nothing here
// touches `chrome.*` directly, so tests can pass stand-ins for storage and fetch.

const QUEUE = 'queue';
const REFUSED = 'refused';
const KEEP_REFUSED = 20;
const FIELDS = ['url', 'title', 'note', 'saved_at', 'chat', 'page_text'];

export function createQueue({
  storage,
  saveUrl,
  fetchImpl = (...args) => fetch(...args),
  timeoutMs = 20_000,
  now = () => new Date(),
  newId = () => crypto.randomUUID(),
}) {
  // Storage has no transactions: run every read-modify-write one after another.
  let tail = Promise.resolve();
  const exclusive = (change) => {
    const run = tail.then(change);
    tail = run.catch(() => {});
    return run;
  };
  const read = async (key) => (await storage.get(key))[key] || [];
  const update = (key, change) =>
    exclusive(async () => storage.set({ [key]: change(await read(key)) }));

  async function add(save) {
    const entry = { tries: 0, last_error: null };
    for (const field of FIELDS) {
      if (save[field] !== undefined && save[field] !== null && save[field] !== '') entry[field] = save[field];
    }
    entry.id = newId();
    entry.saved_at = entry.saved_at || now().toISOString();
    await update(QUEUE, (queue) => [...queue, entry]);
    return entry.id;
  }

  /** One POST to Kipple. `keep`: leave it waiting; `offline`: Kipple isn't answering at all. */
  async function send(entry) {
    const body = {};
    for (const field of FIELDS) if (entry[field] !== undefined) body[field] = entry[field];
    let response;
    try {
      response = await fetchImpl(saveUrl, {
        method: 'POST',
        headers: { 'content-type': 'application/json' },
        body: JSON.stringify(body),
        signal: AbortSignal.timeout(timeoutMs),
      });
    } catch {
      return { ok: false, keep: true, offline: true, message: 'Kipple is not running on this computer' };
    }
    let data = null;
    try {
      data = await response.json();
    } catch {
      // not JSON: the status says enough
    }
    if (response.ok) return { ok: true, result: data };
    if (response.status === 422) {
      const badLink = data && Array.isArray(data.detail) && data.detail.some((d) => d && d.type === 'invalid_url');
      return { ok: false, keep: false, message: badLink ? "Not a web link, so Kipple can't save it" : "Kipple couldn't save this" };
    }
    if (response.status === 403) {
      return { ok: false, keep: true, message: 'Kipple refused this extension (check EXTENSION_IDS in .env)' };
    }
    if (response.status >= 500) {
      return { ok: false, keep: true, message: "Kipple is running but can't reach its database (is Docker running?)" };
    }
    return { ok: false, keep: true, message: `Kipple answered ${response.status}` };
  }

  // Send everything waiting, oldest first. Saves added meanwhile are sent in the same round.
  async function drain() {
    const outcomes = new Map();
    const done = new Set();
    let stopped = null;
    for (;;) {
      const entry = (await read(QUEUE)).find((e) => !done.has(e.id));
      if (!entry) break;
      done.add(entry.id);
      const outcome = await send(entry);
      outcomes.set(entry.id, outcome);
      if (outcome.ok || !outcome.keep) {
        await exclusive(async () => {
          const changes = { [QUEUE]: (await read(QUEUE)).filter((e) => e.id !== entry.id) };
          if (!outcome.ok) {
            const refused = { url: entry.url, title: entry.title || null, message: outcome.message, at: now().toISOString() };
            changes[REFUSED] = [refused, ...(await read(REFUSED))].slice(0, KEEP_REFUSED);
          }
          await storage.set(changes);
        });
      } else {
        await update(QUEUE, (queue) =>
          queue.map((e) => (e.id === entry.id ? { ...e, tries: e.tries + 1, last_error: outcome.message } : e)),
        );
        if (outcome.offline) {
          stopped = outcome.message; // no point trying the rest now
          break;
        }
      }
    }
    return { outcomes, stopped };
  }

  let running = null;
  function flush() {
    running = running || drain().finally(() => (running = null));
    return running;
  }

  /** Keep the save, try to send it now, and say what happened to it. */
  async function save(data) {
    const id = await add(data);
    let { outcomes, stopped } = await flush();
    if (!outcomes.has(id) && !stopped) ({ outcomes, stopped } = await flush()); // a round was ending
    const outcome = outcomes.get(id);
    if (outcome) return { ok: outcome.ok, waiting: !outcome.ok && outcome.keep, message: outcome.message || null, result: outcome.result || null };
    return { ok: false, waiting: true, message: stopped || 'Waiting to be sent', result: null };
  }

  async function status() {
    const waiting = (await read(QUEUE)).map((e) => ({
      id: e.id,
      url: e.url,
      title: e.title || null,
      saved_at: e.saved_at,
      tries: e.tries,
      last_error: e.last_error,
    }));
    return { waiting, refused: await read(REFUSED) };
  }

  const discard = (id) => update(QUEUE, (queue) => queue.filter((e) => e.id !== id));
  const clearRefused = () => exclusive(() => storage.set({ [REFUSED]: [] }));

  return { add, flush, save, status, discard, clearRefused };
}
