// Asks csfd-recommender.com for the pages and the window: their own requests could be blocked by ČSFD's page rules.
const SOURCE = 'https://csfd-recommender.com/predictions.php?';

async function ask(parameters)
{
  let answer;
  try
  {
    answer = await (await fetch(SOURCE + new URLSearchParams(parameters), { cache: 'no-store' })).json();
  }
  catch (error)
  {
    throw new Error('Web csfd-recommender.com neodpovídá, zkus to za chvíli.');
  }
  if (answer.error)
    throw new Error(answer.error);
  return answer;
}

// {user, films} -> {result: the answer of web/predictions.php} or {error: a message}
chrome.runtime.onMessage.addListener((parameters, sender, respond) =>
{
  ask(parameters).then(result => respond({ result }), error => respond({ error: error.message }));
  return true;  // respond is called later
});

chrome.runtime.onInstalled.addListener(({ reason }) =>
{
  if (reason === 'install')
    chrome.tabs.create({ url: chrome.runtime.getURL('popup.html') });
});

// The remembered answers (content.js stores them) of films not seen for a month are forgotten.
chrome.runtime.onStartup.addListener(async () =>
{
  const old = Object.entries(await chrome.storage.local.get(null))
    .filter(([, answer]) => Date.now() - answer.at > 30 * 24 * 3600 * 1000).map(([key]) => key);
  await chrome.storage.local.remove(old);
});
