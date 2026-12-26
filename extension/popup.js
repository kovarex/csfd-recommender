const form = document.querySelector('form');
const input = document.querySelector('#user');
const button = document.querySelector('button');
const status = document.querySelector('#status');
// Firefox may give an extension access to the pages only when the user allows it; Chrome does it when installing.
const access = { origins: chrome.runtime.getManifest().host_permissions };

function show(text, isError = false)
{
  status.textContent = text;
  status.classList.toggle('error', isError);
}

async function showUser(user)
{
  if (await chrome.permissions.contains(access))
    show(`Na ČSFD teď vidíš odhady pro uživatele ${user.name}.`);
  else
    show('Prohlížeč rozšíření nepovolil stránky ČSFD. Klikni na Uložit a povol je.', true);
}

form.addEventListener('submit', async event =>
{
  event.preventDefault();
  button.disabled = true;
  show('Hledám uživatele…');
  // The browser's question may close this window, so the rest doesn't wait for the answer.
  const allowed = chrome.permissions.request(access);
  const { result, error } = await chrome.runtime.sendMessage({ user: input.value.trim() });
  button.disabled = false;
  if (error)
    return show(error, true);
  await chrome.storage.sync.set({ user: result.user });  // Open ČSFD pages notice it (content.js).
  await allowed;
  showUser(result.user);
});

chrome.storage.sync.get('user').then(({ user }) =>
{
  if (!user)
    return;
  input.value = user.name;
  showUser(user);
});
