const byId = id => document.getElementById(id);
let original = {{cfg.channels|tojson}};
const selected = new Set(original);
const savedAllowed = new Set({{cfg.get('request_channels', cfg.channels)|tojson}});
const allowed = new Set(savedAllowed);
const missing = new Set({{missing_channels|list|tojson}});
const manual = byId('manual-channels'), filter = byId('filter-lineup');
const removal = byId('removal-options'), clean = removal.querySelector('input');
const sourceSelect = byId('silo-source'), playlistStatus = byId('playlist-status');
const savedSource = {{cfg.get('silo_source','')|tojson}};
let enabled = null, playlistError = '';
const picker = byId('channel-picker'), search = byId('find'), results = byId('channel-results');
const add = byId('add-selection'), pending = new Set();
const cancel = byId('cancel-picker'), pickerError = byId('picker-error');
const save = filter.form.querySelector('.save');
let loading = false, catalog = new Map(), catalogMessage = 'Loading guide…';

function element(tag, text) {
  const node = document.createElement(tag);
  node.textContent = text;
  return node;
}
function station(id) {
  const name = catalog.get(id) || id;
  const info = element('span', name);
  if (name !== id) info.append(element('small', id));
  if (missing.has(id)) info.append(element('small', 'Missing from guide'));
  return info;
}
function matches(id, term) {
  return [id, catalog.get(id) || ''].some(value => value.toLowerCase().includes(term));
}
function filterLineup() {
  const term = filter.value.trim().toLowerCase();
  let visible = 0;
  for (const row of manual.children) {
    row.hidden = !matches(row.dataset.id, term);
    if (!row.hidden) visible++;
  }
  byId('channel-count').textContent = term ? visible+' of '+selected.size : selected.size;
  const empty = byId('empty-lineup');
  empty.hidden = visible > 0;
  empty.textContent = selected.size ? 'No selected channels match your search.' : original.length ? 'All channels marked for removal. Save changes to clear your lineup.' : 'Add a channel to start your lineup.';
}
function updateSave() {
  const guide = byId('guide-source');
  const dirty = sourceSelect.value !== savedSource ||
    (guide && guide.value !== guide.form.elements.original_guide.value) ||
    original.some(id => !selected.has(id) || allowed.has(id) !== savedAllowed.has(id));
  save.hidden = save.querySelector('button').disabled = !dirty;
}
function updateEligibility() {
  const follow = !!sourceSelect.value;
  const unsaved = sourceSelect.value !== savedSource;
  const summary = byId('silo-summary');
  byId('channel-instructions').hidden = follow;
  summary.hidden = !follow;
  playlistStatus.hidden = follow || !playlistStatus.textContent;
  if (!follow) return;
  summary.textContent = unsaved ? 'Save changes to follow this playlist.'
    : playlistError || (enabled ? 'Showing enabled channels from Silo. Replay checks again at each guide refresh.'
      : 'Checking enabled channels in Silo…');
  for (const row of manual.children) {
    row.querySelector(':scope > small').textContent = unsaved ? 'Unsaved'
      : playlistError ? 'Unavailable' : !enabled ? 'Checking…'
      : enabled.has(row.dataset.id) ? 'Eligible' : 'Preview';
  }
}
function renderLineup() {
  const follow = !!sourceSelect.value;
  manual.replaceChildren();
  for (const id of selected) {
    const row = document.createElement('div');
    row.dataset.id = id;
    const key = document.createElement('input');
    key.type = 'hidden'; key.name = 'channel_id'; key.value = id;
    const label = document.createElement('label');
    label.className = 'remove-unused';
    const check = document.createElement('input');
    check.type = 'checkbox'; check.name = 'request_channel'; check.value = id;
    check.checked = allowed.has(id); check.hidden = follow;
    check.setAttribute('aria-label','Allow automatic requests for '+id);
    const status = document.createElement('small');
    function update() {
      status.textContent = check.checked ? 'Eligible' : 'Preview';
    }
    check.onchange = () => {
      if (check.checked) allowed.add(id); else allowed.delete(id);
      update();
      updateSave();
    };
    update();
    if (follow) label.append(station(id)); else label.append(check, station(id));
    const remove = element('button','Remove');
    remove.type = 'button';
    remove.setAttribute('aria-label','Remove '+id);
    remove.onclick = () => {
      selected.delete(id);
      renderLineup();
      filter.focus();
    };
    row.append(key, label, status, remove);
    if (follow) row.append(check);
    manual.append(row);
  }
  const removed = original.filter(id => !selected.has(id));
  const scope = JSON.stringify(removed);
  if (removal.dataset.scope !== scope) clean.checked = false;
  removal.dataset.scope = scope;
  removal.hidden = clean.disabled = !removed.length;
  byId('clear-channels').disabled = selected.size > 0;
  updateSave();
  updateEligibility();
  filterLineup();
}
filter.oninput = filterLineup;
sourceSelect.onchange = renderLineup;
renderLineup();

function updateSelection() {
  add.disabled = !pending.size;
  add.textContent = pending.size ? 'Add selected ('+pending.size+')' : 'Add selected';
}
function browse() {
  const term = search.value.trim().toLowerCase();
  const ids = [...catalog.keys()].filter(id => matches(id, term));
  byId('catalog-count').textContent = catalog.size ? ids.length+' matching channels' : catalogMessage;
  results.replaceChildren();
  results.scrollTop = 0;
  let offset = 0;
  function more() {
    for (const id of ids.slice(offset, offset+50)) {
      const label = document.createElement('label');
      label.className = 'remove-unused';
      const check = document.createElement('input');
      check.type = 'checkbox';
      check.checked = selected.has(id) || pending.has(id);
      check.disabled = selected.has(id);
      check.onchange = () => {
        if (check.checked) pending.add(id); else pending.delete(id);
        updateSelection();
      };
      label.append(check, station(id));
      if (check.disabled) label.append(element('small', 'In lineup'));
      results.append(label);
    }
    offset += 50;
    if (offset < ids.length) {
      const next = element('button', 'Show more channels');
      next.type = 'button';
      next.onclick = () => { next.remove(); more(); };
      results.append(next);
    }
  }
  more();
}
byId('browse-channels').onclick = () => {
  pending.clear();
  pickerError.hidden = true;
  search.value = '';
  updateSelection();
  browse();
  picker.showModal();
  if (!catalog.size) loadCatalog();
};
search.oninput = browse;
cancel.onclick = () => picker.close();
picker.oncancel = event => { if (cancel.disabled) event.preventDefault(); };
add.onclick = async () => {
  if (!pending.size || add.disabled) return;
  const form = filter.form.elements;
  const data = new FormData();
  data.set('csrf', form.csrf.value);
  data.set('original_channels', form.original_channels.value);
  for (const id of pending) data.append('channel_id', id);
  pickerError.hidden = true;
  add.disabled = cancel.disabled = search.disabled = results.inert = true;
  showBusy(add, true);
  let saved;
  try {
    const response = await fetch('./channels/add', {method: 'POST', body: data});
    if (!response.ok || response.redirected) {
      pickerError.textContent = response.status === 409 ? 'Settings changed. Reload before adding channels.'
        : response.status === 400 ? 'Some selections are unavailable. Reload to check the guide.'
        : response.status === 403 || response.redirected ? 'Session expired. Reload and sign in again.'
        : 'Couldn’t add channels. Try again.';
      pickerError.hidden = false;
      return;
    }
    saved = (await response.json()).channels;
  } catch {
    pickerError.textContent = 'Couldn’t confirm the save. Reload to check your lineup.';
    pickerError.hidden = false;
    return;
  } finally {
    showBusy(add, false);
    cancel.disabled = search.disabled = results.inert = false;
    updateSelection();
  }
  const scope = document.querySelector('#filler select[name="scope"]');
  const previous = new Set(original);
  const added = saved.filter(id => !previous.has(id));
  for (const id of added) scope?.add(new Option(id, id));
  original = saved;
  form.original_channels.value = saved.join(', ');
  for (const id of pending) selected.add(id);
  filter.value = '';
  renderLineup();
  picker.close();
  if (added.length) {
    notifyUser((added.length === 1 ? 'Channel added.' : added.length+' channels added.')+' Guide refresh queued.');
    followBuild();
  } else notifyUser('Channel removal canceled.');
};
filter.form.addEventListener('keydown', event => {
  if (event.key === 'Enter' && event.target.type === 'search') event.preventDefault();
});
async function loadCatalog() {
  if (loading) return;
  loading = true;
  try {
    const response = await fetch('./catalog.json');
    if (!response.ok) throw Error();
    catalog = new Map(Object.entries(await response.json()).sort((a,b) => a[1].localeCompare(b[1], undefined, {numeric:true})));
    catalogMessage = 'No channels available. Check your XMLTV connection and refresh the guide.';
    renderLineup();
  } catch {
    catalogMessage = 'Could not load the guide. Reopen the picker to retry.';
  }
  loading = false;
  if (picker.open) browse();
}
loadCatalog();
addEventListener('guide-updated', loadCatalog);
{% if configured('silo') %}
const guide = byId('guide-source'), guideHint = byId('guide-hint');
const savedGuide = guide.form.elements.original_guide.value;
const syncButton = byId('sync-guide'), syncResult = byId('sync-result');
function guideChanged() {
  updateSave();
  if (syncButton) syncButton.hidden = syncResult.hidden = guide.value !== savedGuide;
}
guide.onchange = guideChanged;
(async () => {
  try {
    const response = await fetch('./silo-guides.json');
    if (!response.ok) throw Error();
    const {items} = await response.json();
    for (const item of items) {
      if (item.id === savedGuide) guide.options[1].text = item.name;
      else guide.add(new Option(item.name, item.id));
    }
    guide.disabled = !savedGuide && !items.length;
    if (savedGuide && !items.some(item => item.id === savedGuide)) {
      guide.options[1].text = 'Saved guide unavailable';
      guideHint.textContent = 'Choose another guide or turn off sync.';
    } else {
      guideHint.textContent = items.length
        ? 'Choose the source that reads Replay’s guide.xml.'
        : 'Add and enable Replay’s XMLTV source in Silo first.';
    }
  } catch {
    guide.disabled = !savedGuide;
    guideHint.textContent = 'Unable to load guides. Check the Silo connection and TV permissions.';
  }
})();
if (syncButton) syncButton.onclick = async () => {
  syncButton.disabled = true;
  syncResult.dataset.state = 'busy';
  syncResult.textContent = 'Syncing the TV guide with Silo…';
  try {
    const data = new FormData();
    data.set('csrf', guide.form.elements.csrf.value);
    const response = await fetch('./silo-guide/sync', {method: 'POST', body: data});
    if (response.status !== 202) throw Error();
    await followBuild();
  } catch {
    syncResult.dataset.state = 'error';
    syncResult.textContent = 'Couldn’t sync. Check that Replay has a current guide and reload the page.';
  } finally {
    syncButton.disabled = false;
  }
};
let checking = false;
async function checkPlaylist() {
  if (checking || document.hidden || filter.closest('[data-panel]').hidden) return;
  checking = true;
  try {
    const response = await fetch('./silo-playlists.json');
    if (!response.ok) throw Error();
    const {items, source, eligible, error} = await response.json();
    for (const item of items) {
      let option = [...sourceSelect.options].find(o => o.value === item.id);
      if (!option) {
        option = new Option('', item.id);
        sourceSelect.add(option);
      }
      option.textContent = 'Silo · '+item.name+(item.enabled ? '' : ' (disabled)');
      option.disabled = !item.enabled && item.id !== savedSource;
    }
    byId('playlist-choice').hidden = !savedSource && !sourceSelect.value && !items.some(item => item.enabled);
    playlistStatus.textContent = byId('playlist-choice').hidden ? ''
      : 'Choose a Silo playlist to follow its enabled channels at each guide refresh.';
    enabled = new Set(eligible);
    playlistError = source === savedSource ? error : 'The saved playlist changed. Reload to see the current selection.';
  } catch {
    enabled = null;
    playlistStatus.textContent = playlistError = 'Unable to read Silo playlists. Check the connection and TV permissions.';
  } finally {
    checking = false;
    updateEligibility();
  }
}
document.addEventListener('DOMContentLoaded', () => {
  checkPlaylist();
  addEventListener('hashchange', checkPlaylist);
  addEventListener('guide-updated', checkPlaylist);
  document.addEventListener('visibilitychange', checkPlaylist);
});
{% else %}
playlistError = 'Connect Silo to check the saved playlist.';
updateEligibility();
{% endif %}
