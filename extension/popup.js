const form = document.querySelector('form');
const input = document.querySelector('#user');
const button = document.querySelector('button');
const status = document.querySelector('#status');
// Firefox gives an extension access to the pages only when the user allows it; Chrome does it when installing.
const access = { origins: chrome.runtime.getManifest().host_permissions };
const number = new Intl.NumberFormat('cs');

const NOT_ALLOWED = 'Prohlížeč rozšíření nepovolil stránky ČSFD, takže tam odhady nejsou vidět. Klikni na Uložit a povol je.';

function show(text, isError = false)
{
  status.textContent = text;
  status.classList.toggle('error', isError);
}

function describe(state)
{
  return `${state.user.name}: ${number.format(state.user.ratings)} hodnocení, odhady pro ${number.format(state.films)} ` +
         `filmů. Staženo ${new Date(state.fetchedAt).toLocaleString('cs')}, model z ` +
         `${new Date(state.model.trained_at * 1000).toLocaleDateString('cs')}.`;
}

form.addEventListener('submit', async event =>
{
  event.preventDefault();
  button.disabled = true;
  show('Stahuji odhady, chvilku to trvá…');
  // The browser's question may close this window, so the download doesn't wait for the answer.
  const allowed = chrome.permissions.request(access);
  const { result, error } = await chrome.runtime.sendMessage({ type: 'download', user: input.value.trim() });
  button.disabled = false;
  if (error)
    show(error, true);
  else if (!await allowed)
    show(NOT_ALLOWED, true);
  else
    show(describe(result) + ' Otevřené stránky ČSFD načti znovu.');
});

chrome.runtime.sendMessage({ type: 'state' }).then(async ({ result }) =>
{
  if (!result)
    return;
  input.value = result.wanted;
  if (await chrome.permissions.contains(access))
    show(describe(result));
  else
    show(NOT_ALLOWED, true);
});
