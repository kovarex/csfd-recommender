// Adds the predicted rating next to every film title on ČSFD and under ČSFD's percentage on a film's own page.
(() =>
{
  const TITLES = 'a.film-title-name[href*="/film/"]';
  const PERCENTAGES = '.film-rating-average';
  const MARK = 'csfdOdhad';
  const FRESH = 3600 * 1000;  // Older remembered answers are shown, but asked for again.
  const percent = stars => Math.round(stars * 20) + ' %';
  const formatRated = stars => stars === 0 ? 'odpad' : String(stars).replace('.', ',') + ' ★';

  // /film/70665-cerne-zrcadlo/123-epizoda/prehled/ is the episode 123 of the series 70665.
  function filmId(path)
  {
    const match = path.match(/^\/film\/(?:\d+-[^/]*\/)?(\d+)(?:-|\/|$)/);
    return match && match[1];
  }

  function describe(film, user)
  {
    const lines = [];
    if (film.predicted !== null)
      lines.push(`Odhad pro uživatele ${user.name}: ${percent(film.predicted)}`);
    if (film.rated !== null)
      lines.push(`Hodnocení uživatele ${user.name}: ${formatRated(film.rated)}` +
                 (film.predicted !== null ? ' (odhad z něj už vychází)' : ''));
    return lines.join('\n');
  }

  function badge(film, user)
  {
    const element = document.createElement('span');
    element.className = 'csfd-odhad' + (film.rated !== null ? ' csfd-odhad-rated' : '');
    element.textContent = film.rated !== null ? '✓ ' + formatRated(film.rated) : percent(film.predicted);
    element.title = describe(film, user);
    return element;
  }

  function box(film, user)
  {
    const element = document.createElement('div');
    element.className = 'csfd-odhad-box';
    const add = (label, text) =>
    {
      const row = element.appendChild(document.createElement('div'));
      row.append(label + ' ');
      row.appendChild(document.createElement('b')).textContent = text;
    };
    if (film.predicted !== null)
      add(`Odhad pro ${user.name}:`, percent(film.predicted));
    if (film.rated !== null)
      add('Hodnoceno:', formatRated(film.rated));
    element.title = describe(film, user);
    return element;
  }

  let version = 0;  // Goes up with every change of the user.

  async function update()
  {
    const asked = version;
    const targets = [];
    const collect = (selector, id, place) =>
    {
      for (const element of document.querySelectorAll(selector))
      {
        const film = id(element);
        if (!film || element.dataset[MARK] === film)
          continue;
        element.dataset[MARK] = film;
        targets.push({ film, place: place.bind(null, element) });
      }
    };
    collect(TITLES, link => filmId(new URL(link.href).pathname), (link, film, user) =>
    {
      const info = link.nextElementSibling;
      const element = badge(film, user);
      (info?.classList.contains('film-title-info') ? info : link).after(element);
      return element;
    });
    collect(PERCENTAGES, () => filmId(location.pathname), (average, film, user) =>
    {
      const element = box(film, user);
      average.after(element);
      return element;
    });
    if (!targets.length)
      return;
    const { user } = await chrome.storage.sync.get('user');
    if (!user)
      return;
    const films = [...new Set(targets.map(t => t.film))];
    const show = (answers, name) =>
    {
      if (asked !== version)  // The user was changed meanwhile.
        return;
      for (const target of targets)
      {
        const answer = answers[target.film];
        if (!answer || (target.shown && target.shown.predicted === answer.predicted && target.shown.rated === answer.rated))
          continue;
        target.element?.remove();
        target.shown = answer;
        if (answer.predicted !== null || answer.rated !== null)
          target.element = target.place(answer, { name });
      }
    };
    // The answers remembered from earlier pages at once, then what the web says about the new and the old ones.
    const key = film => `${user.id}:${film}`;
    const stored = await chrome.storage.local.get(films.map(key));
    const remembered = {};
    for (const film of films)
      if (stored[key(film)])
        remembered[film] = stored[key(film)];
    show(remembered, user.name);
    const wanted = films.filter(film => !remembered[film] || Date.now() - remembered[film].at > FRESH);
    if (!wanted.length)
      return;
    const { result, error } = await chrome.runtime.sendMessage({ user: user.id, films: wanted.join() });
    if (error)
      throw new Error(error);
    const answers = {};
    for (const film of wanted)
      answers[film] = { predicted: result.films[film] ?? null, rated: result.rated[film] ?? null, at: Date.now() };
    show(answers, result.user.name);
    await chrome.storage.local.set(Object.fromEntries(wanted.map(film => [key(film), answers[film]])));
  }

  const run = () => update().catch(error => console.debug('ČSFD odhad:', error));
  chrome.storage.onChanged.addListener(changes =>
  {
    if (!changes.user)
      return;
    version++;
    document.querySelectorAll('.csfd-odhad, .csfd-odhad-box').forEach(element => element.remove());
    document.querySelectorAll(`${TITLES}, ${PERCENTAGES}`).forEach(element => delete element.dataset[MARK]);
    run();
  });

  // ČSFD loads parts of pages later (tabs, paging, the home page's boxes).
  let scheduled = false;
  const added = node => node.nodeType === Node.ELEMENT_NODE && !/^csfd-odhad/.test(node.className);
  new MutationObserver(changes =>
  {
    if (scheduled || !changes.some(change => [...change.addedNodes].some(added)))
      return;
    scheduled = true;
    setTimeout(() => { scheduled = false; run(); }, 200);
  }).observe(document.body, { childList: true, subtree: true });
  run();
})();
