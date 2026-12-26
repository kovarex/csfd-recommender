// Keeps the chosen user's predictions (all films at once, from csfd-recommender.com) and answers the pages' questions
// about single films, so csfd-recommender.com never learns which ČSFD pages are open.
const SOURCE = 'https://csfd-recommender.com/predictions.php?user=';
const MAX_AGE_MS = 24 * 3600 * 1000;
const RETRY_MS = 15 * 60 * 1000;

let cached = null;  // {user, model, films, rated, wanted, fetchedAt}; lost when Chrome stops the service worker
let running = null;  // {wanted, promise} of the download in progress, shared by everyone who asks meanwhile

async function predictions()
{
  cached ??= (await chrome.storage.local.get('data')).data ?? null;
  return cached;
}

function download(wanted)
{
  if (running?.wanted === wanted)
    return running.promise;
  const promise = (async () =>
  {
    await chrome.storage.local.set({ triedAt: Date.now() });
    let answer;
    try
    {
      const response = await fetch(SOURCE + encodeURIComponent(wanted), { cache: 'no-store' });
      answer = await response.json();
    }
    catch (error)
    {
      throw new Error('Odhady se nepodařilo stáhnout z csfd-recommender.com.');
    }
    if (answer.error)
      throw new Error(answer.error);
    const data = { ...answer, wanted, fetchedAt: Date.now() };
    // Set together with the user, so a failed change of the user keeps the previous one working.
    await chrome.storage.local.set({ data });
    cached = data;
    return data;
  })().finally(() => { if (running?.promise === promise) running = null; });
  running = { wanted, promise };
  return promise;
}

async function refreshWhenOld(data)
{
  if (Date.now() - data.fetchedAt < MAX_AGE_MS)
    return;
  const { triedAt = 0 } = await chrome.storage.local.get('triedAt');
  if (Date.now() - triedAt >= RETRY_MS)
    download(data.wanted).catch(error => console.warn(error.message));
}

function summary(data)
{
  return data && { user: data.user, wanted: data.wanted, model: data.model, fetchedAt: data.fetchedAt,
                   films: Object.keys(data.films).length };
}

const HANDLERS = {
  // {ids: [film IDs]} -> {user, films: {ID: {predicted, rated}}}, or null when no user is set yet
  async films({ ids })
  {
    const data = await predictions();
    if (!data)
      return null;
    refreshWhenOld(data);  // Not awaited: this page uses what is stored.
    const films = {};
    for (const id of ids)
      if (id in data.films || id in data.rated)
        films[id] = { predicted: id in data.films ? data.films[id] / 10 : null, rated: data.rated[id] ?? null };
    return { user: data.user, films };
  },
  async state() { return summary(await predictions()); },
  async download({ user }) { return summary(await download(user)); },
};

chrome.runtime.onMessage.addListener((message, sender, respond) =>
{
  const handler = HANDLERS[message.type];
  if (!handler)
    return false;
  handler(message).then(result => respond({ result }), error => respond({ error: error.message }));
  return true;  // respond is called later
});

chrome.runtime.onInstalled.addListener(({ reason }) =>
{
  if (reason === 'install')
    chrome.tabs.create({ url: chrome.runtime.getURL('popup.html') });
});
