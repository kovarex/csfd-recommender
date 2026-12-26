const form = document.querySelector('form');
const input = document.querySelector('#user');
const button = document.querySelector('button');
const status = document.querySelector('#status');
const number = new Intl.NumberFormat('cs');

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
  const { result, error } = await chrome.runtime.sendMessage({ type: 'download', user: input.value.trim() });
  button.disabled = false;
  show(error ?? describe(result) + ' Otevřené stránky ČSFD načti znovu.', Boolean(error));
});

chrome.runtime.sendMessage({ type: 'state' }).then(({ result }) =>
{
  if (!result)
    return;
  input.value = result.wanted;
  show(describe(result));
});
