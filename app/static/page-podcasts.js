// Podcasts tab: search the catalogue by name or author, filter by genre, open a
// show to download one episode, follow a show so new episodes download on their
// own. The client names a show by its feed link and an episode by its guid; the
// server finds the audio. Loaded after page-search.js, which owns the source
// switcher and the action map.

let _pcResultsHtml = '';   // the last search grid, so "back" needs no request
let _pcShow = null;        // the show open in the panel

function _showPodcastMode(on) {
  if (on) _setStartPageVisible(false);
  const browse = document.getElementById('browse-bar');
  if (browse && on) browse.style.display = 'none';
  const filters = document.getElementById('search-filters');
  if (filters && on) filters.innerHTML = '';
}

function _pcPut(html) {
  document.getElementById('search-results').innerHTML = html;
}

function _pcSpinner(text) {
  return `<div class="col-12 text-center text-secondary py-4">` +
    `<span class="spinner-border spinner-border-sm me-2"></span>${escapeHtml(text)}</div>`;
}

function _pcHead(backAction, backData, title) {
  return `<div class="col-12 d-flex align-items-center gap-2 mb-2">` +
    `<button class="btn btn-outline-secondary btn-sm" data-action="${backAction}" ${backData}>` +
    `<i class="ti ti-arrow-left me-1"></i>Indietro</button>` +
    `<h3 class="h5 m-0">${escapeHtml(title)}</h3></div>`;
}

let _pcShows = [];         // the last search's shows; the genre filter narrows these

// The catalogue has no genre filter, so the menu offers the genres its results
// actually carry, and narrowing happens here.
function _pcGrid() {
  const genre = document.getElementById('pc-genre')?.value || '';
  const shows = genre ? _pcShows.filter(s => s.genre === genre) : _pcShows;
  const genres = [...new Set(_pcShows.map(s => s.genre).filter(Boolean))].sort();
  const options = ['<option value="">Tutti i generi</option>'].concat(
    genres.map(g => `<option value="${escapeHtml(g)}"${g === genre ? ' selected' : ''}>${escapeHtml(g)}</option>`)).join('');
  const bar = `<div class="col-12 mb-2 d-flex gap-2">` +
    `<select id="pc-genre" class="form-select form-select-sm" style="max-width:16rem" data-change="pc:genre">${options}</select>` +
    `<button class="btn btn-outline-secondary btn-sm" data-action="pc:follows">` +
    `<i class="ti ti-bookmark me-1"></i>Seguiti</button></div>`;
  const cards = shows.length ? shows.map(s => `
      <div class="col-6 col-sm-4 col-md-3 col-lg-2">
        <div class="result-card">
          <div class="card-meta">
            <div class="card-title-text" title="${escapeHtml(s.title)}">${escapeHtml(s.title)}</div>
            <div class="text-secondary small text-truncate">${escapeHtml(s.author)}${s.genre ? ' · ' + escapeHtml(s.genre) : ''}</div>
            <button class="btn btn-primary btn-sm w-100 mt-2" data-action="pc:open" data-feed="${escapeHtml(s.feed_url)}">
              <i class="ti ti-list me-1"></i>Apri
            </button>
          </div>
        </div>
      </div>`).join('') : '<div class="col-12 text-center text-secondary py-4">Nessun podcast in questo genere.</div>';
  return bar + cards;
}

async function doPodcastSearch(q) {
  _pcPut(_pcSpinner('Cerco i podcast...'));
  try {
    const data = await api.get('/api/podcasts/search', {q});
    _pcShows = data.shows;
    _pcResultsHtml = _pcShows.length ? _pcGrid()
      : '<div class="col-12 text-center text-secondary py-4">Nessun podcast.</div>';
    _pcPut(_pcResultsHtml);
  } catch (e) {
    _pcPut('');
    showToast(e.message || 'Ricerca podcast fallita', 'danger');
  }
}

async function pcOpen(feed) {
  _pcPut(_pcSpinner('Apro il podcast...'));
  try {
    const show = await api.get('/api/podcasts/feed', {url: feed});
    _pcShow = show;
    const head = _pcHead('pc:back', '', show.title || 'Podcast');
    const follow = `<button class="btn btn-outline-primary btn-sm mb-2" data-action="pc:follow" data-feed="${escapeHtml(feed)}">` +
      `<i class="ti ti-bookmark-plus me-1"></i>Segui</button>`;
    const rows = show.episodes.slice(0, 200).map(e => `
      <div class="col-12 d-flex align-items-center justify-content-between gap-2 border-bottom py-2">
        <div class="text-truncate">${escapeHtml(e.title)}
          ${e.published ? `<span class="text-secondary small">${escapeHtml(e.published)}</span>` : ''}</div>
        <button class="btn btn-primary btn-sm" data-action="pc:download" data-feed="${escapeHtml(feed)}"
                data-guid="${escapeHtml(e.guid)}"><i class="ti ti-download me-1"></i>Scarica</button>
      </div>`).join('');
    _pcPut(head + `<div class="col-12 mb-2">${follow}</div>` +
      (rows || '<div class="col-12 text-secondary">Nessuna puntata nel feed.</div>'));
  } catch (e) {
    _pcPut('');
    showToast(e.message || 'Impossibile aprire il podcast', 'danger');
  }
}

async function pcFollow(feed) {
  // The choice is made per show: the archive is downloaded only if asked for.
  const archive = await scConfirm(
    'Scaricare anche le puntate già pubblicate?\n' +
    'OK: tutto l\'archivio. Annulla: solo le puntate future.');
  try {
    await api.post('/api/podcasts/follows', {feed_url: feed, mode: archive ? 'all' : 'new'});
    showToast('Podcast seguito', 'success');
  } catch (e) {
    showToast(e.message || 'Impossibile seguire il podcast', 'danger');
  }
}

async function pcDownload(feed, guid, el) {
  el.disabled = true;
  try {
    await api.post('/api/podcasts/download', {feed_url: feed, guid});
    el.innerHTML = '<i class="ti ti-check me-1"></i>In coda';
    showToast('Download avviato', 'success');
  } catch (e) {
    el.disabled = false;
    showToast(e.message || 'Impossibile avviare il download', 'danger');
  }
}

async function pcFollows() {
  _pcPut(_pcSpinner('Carico i podcast seguiti...'));
  try {
    const data = await api.get('/api/podcasts/follows');
    const rows = data.follows.map(f => `
      <div class="col-12 d-flex align-items-center justify-content-between gap-2 border-bottom py-2">
        <div class="text-truncate">${escapeHtml(f.title)}
          <span class="text-secondary small">${f.mode === 'all' ? 'archivio incluso' : 'solo nuove'}</span></div>
        <button class="btn btn-outline-danger btn-sm" data-action="pc:unfollow" data-id="${f.id}">
          <i class="ti ti-bookmark-off me-1"></i>Smetti</button>
      </div>`).join('');
    _pcPut(_pcHead('pc:back', '', 'Podcast seguiti') +
      (rows || '<div class="col-12 text-secondary">Non segui ancora nessun podcast.</div>'));
  } catch (e) {
    _pcPut('');
    showToast(e.message || 'Impossibile caricare i podcast seguiti', 'danger');
  }
}

async function pcUnfollow(id, el) {
  if (!await scConfirm('Smettere di seguire questo podcast?')) return;
  el.disabled = true;
  try {
    await api.del(`/api/podcasts/follows/${id}`);
    pcFollows();
  } catch (e) {
    el.disabled = false;
    showToast(e.message || 'Impossibile smettere di seguire', 'danger');
  }
}

function pcGenreChanged() {
  _pcResultsHtml = _pcGrid();
  _pcPut(_pcResultsHtml);
}

function pcBack() {
  _pcPut(_pcResultsHtml);
}
