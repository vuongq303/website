const fieldLabels = {
  gender: { male: 'Nam', female: 'Nữ', unknown: 'Chưa công bố' },
  language: { vi: 'Tiếng Việt' },
};

function label(field, value) {
  return fieldLabels[field]?.[value] || value || '';
}

function normalized(value) {
  return String(value ?? '').normalize('NFD').replace(/\p{Diacritic}/gu, '').toLocaleLowerCase('vi').replaceAll('đ', 'd');
}

function selectable(voice) {
  return voice.quality !== 'legacy' && voice.engine !== 'espeak-ng'
    && (voice.available || voice.availability === 'downloadable');
}

export function createVoicePicker(root, voices, signal) {
  const dialog = root.querySelector('[data-voice-picker]');
  const search = dialog.querySelector('[data-voice-search]');
  const title = dialog.querySelector('[data-voice-picker-title]');
  const automatic = dialog.querySelector('[data-voice-automatic]');
  const filters = Array.from(dialog.querySelectorAll('[data-voice-filter]'));
  const favoritesOnly = dialog.querySelector('[data-voice-favorites]');
  const results = dialog.querySelector('[data-voice-results]');
  const empty = dialog.querySelector('[data-voice-empty]');
  const favoritesKey = `vietdub-voice-favorites:${root.dataset.userId || 'local'}`;
  let favorites;
  try {
    const stored = JSON.parse(localStorage.getItem(favoritesKey));
    favorites = new Set(Array.isArray(stored) ? stored : []);
  } catch {
    favorites = new Set();
  }
  let current = null;
  let resolve;

  function makeResult(voice) {
    const row = document.createElement('li');
    row.className = 'voice-choice';
    const select = document.createElement('button');
    select.type = 'button';
    select.className = 'voice-choice-select';
    select.dataset.pickVoice = voice.id;
    select.setAttribute('aria-pressed', String(voice.id === current));
    const head = document.createElement('strong');
    head.textContent = voice.name;
    const description = document.createElement('small');
    description.textContent = [
      label('gender', voice.gender), label('language', voice.language), voice.region,
      voice.style, voice.age, voice.timbre,
    ].filter(Boolean).join(' · ');
    select.append(head, description);
    if (voice.description) {
      const detail = document.createElement('small');
      detail.textContent = voice.description;
      select.append(detail);
    }
    const favorite = document.createElement('button');
    favorite.type = 'button';
    favorite.className = 'icon-button voice-favorite';
    favorite.dataset.favoriteVoice = voice.id;
    favorite.setAttribute('aria-label', `Yêu thích: ${voice.name}`);
    favorite.setAttribute('aria-pressed', String(favorites.has(voice.id)));
    favorite.textContent = favorites.has(voice.id) ? '★' : '☆';
    row.append(select, favorite);
    return row;
  }

  function render() {
    const query = normalized(search.value.trim());
    const chosenFilters = filters.filter((filter) => filter.value);
    const matching = Array.from(voices.values()).filter((voice) => (
      selectable(voice)
      && (!favoritesOnly.checked || favorites.has(voice.id))
      && chosenFilters.every((filter) => voice[filter.dataset.voiceFilter] === filter.value)
      && (!query || [voice.name, label('gender', voice.gender), label('language', voice.language),
        voice.region, voice.style, voice.age, voice.timbre, voice.description]
        .some((value) => normalized(value).includes(query)))
    ));

    const groups = document.createDocumentFragment();
    for (const [installed, heading] of [[true, 'Đã cài đặt'], [false, 'Có thể tải xuống']]) {
      const group = matching.filter((voice) => Boolean(voice.available) === installed);
      if (!group.length) continue;
      const label = document.createElement('h4');
      label.textContent = heading;
      const list = document.createElement('ul');
      list.className = 'voice-choices';
      for (const voice of group) list.append(makeResult(voice));
      groups.append(label, list);
    }
    results.replaceChildren(groups);
    empty.hidden = matching.length !== 0;
  }

  function complete(choice) {
    if (!resolve) return;
    const finish = resolve;
    resolve = null;
    dialog.close();
    finish(choice);
  }

  const options = { signal };
  dialog.addEventListener('input', render, options);
  dialog.addEventListener('click', (event) => {
    const button = event.target.closest('button');
    if (!button) return;
    if ('voicePickerClose' in button.dataset) complete(undefined);
    else if (button === automatic) complete(null);
    else if (button.dataset.pickVoice) complete(button.dataset.pickVoice);
    else if (button.dataset.favoriteVoice) {
      const voice = button.dataset.favoriteVoice;
      if (favorites.has(voice)) favorites.delete(voice);
      else favorites.add(voice);
      try { localStorage.setItem(favoritesKey, JSON.stringify([...favorites])); } catch {}
      render();
      Array.from(results.querySelectorAll('[data-favorite-voice]'))
        .find((control) => control.dataset.favoriteVoice === voice)?.focus();
    }
  }, options);
  dialog.addEventListener('cancel', (event) => {
    event.preventDefault();
    complete(undefined);
  }, options);
  signal.addEventListener('abort', () => complete(undefined), { once: true });

  return function choose({ heading, automaticLabel, selected }) {
    current = selected;
    title.textContent = heading;
    automatic.textContent = automaticLabel;
    automatic.setAttribute('aria-pressed', String(current == null));
    search.value = '';
    for (const filter of filters) {
      const field = filter.dataset.voiceFilter;
      const values = [...new Set(Array.from(voices.values()).filter(selectable).map((voice) => voice[field]).filter(Boolean))];
      filter.replaceChildren(new Option('Tất cả', ''), ...values.map((value) => new Option(label(field, value), value)));
    }
    render();
    return new Promise((done) => {
      resolve = done;
      dialog.showModal();
      search.focus();
    });
  };
}
