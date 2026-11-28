/* StreamingCommunity Web Panel — page-search.js */
//
// The search page: the source selector, the query, the result grid and its
// filters, and the shelves the start page shows with the box empty.

// What a title is, in the source's own word. StreamingCommunity says movie/tv;
// AnimeUnity says Movie/TV/OVA/ONA/Special and keeps it in media_type, beside a
// type that is always "anime". Looked up lower case so one table serves both.
// One colour per kind, so a grid can be read at a glance instead of word by word.
const KIND_BADGES = {
  movie:   {label: 'Film',     cls: 'bg-blue-lt'},
  tv:      {label: 'Serie TV', cls: 'bg-green-lt'},
  ova:     {label: 'OVA',      cls: 'bg-purple-lt'},
  ona:     {label: 'ONA',      cls: 'bg-teal-lt'},
  special: {label: 'Speciale', cls: 'bg-yellow-lt'},
  anime:   {label: 'Anime',    cls: 'bg-purple-lt'},
};
function kindBadge(item) {
  const key = String(item.media_type || item.type || '').toLowerCase();
  // An unrecognised kind is shown as it came, in a neutral colour. Folding it
  // into "TV" is exactly the bug this replaced: every anime, films included,
  // was labelled a TV series. The source's own word first — AnimeUnity has a
  // long tail of them ("TV Short" turns up in a normal search) and its own name
  // for a thing says more than the "anime" every one of its records carries.
  return KIND_BADGES[key] || {label: item.media_type || item.type || '?',
                              cls: 'bg-secondary-lt'};
}

// ── Source selector ────────────────────────────────────────────────────────────

// The YouTube tab shares the query box but none of the StreamingCommunity
// machinery: no filters, shelves or browse, and its own folder setting.
const _SOURCE_PLACEHOLDERS = {
  streamingcommunity: 'Film, serie TV...',
  animeunity: 'Cerca anime...',
  youtube: 'Cerca su YouTube o incolla un link...',
  raiplay: 'Cerca su RaiPlay...',
  podcasts: 'Cerca un podcast per nome o autore...',
};

function _markSourceButtons(src) {
  for (const [id, key] of [['src-sc', 'streamingcommunity'], ['src-au', 'animeunity'],
                           ['src-yt', 'youtube'], ['src-rp', 'raiplay'], ['src-pc', 'podcasts']]) {
    document.getElementById(id)?.classList.toggle('active', src === key);
  }
  const input = document.getElementById('search-input');
  if (input) input.placeholder = _SOURCE_PLACEHOLDERS[src];
}

function _showYoutubeMode(on) {
  const panel = document.getElementById('yt-panel');
  if (panel) panel.style.display = on ? '' : 'none';
  // Also un-hides #search-results: the start page hides it, and a YouTube
  // search rendered into that hidden grid shows nothing.
  if (on) _setStartPageVisible(false);
  const browse = document.getElementById('browse-bar');
  if (browse && on) browse.style.display = 'none';
  const filters = document.getElementById('search-filters');
  if (filters && on) filters.innerHTML = '';
  if (on) { loadYoutubePath(); loadYoutubeFollows(); }
}

function setSource(src) {
  currentSource = src;
  _markSourceButtons(src);
  _showYoutubeMode(src === 'youtube');
  _showRaiplayMode(src === 'raiplay');
  _showPodcastMode(src === 'podcasts');
  document.getElementById('search-results').innerHTML = '';
  // The kinds are each source's own vocabulary, so a filter does not carry over.
  _searchResults = [];
  _requestStatus = {};
  _searchPage = 1;
  _searchExhausted = false;
  _kindFilter = '';
  _dubOnly = false;
  _browse = null;
  _browseOpts = null;   // genres are each source's own
  renderSearchFilters();
  _setMoreVisible(false);
  // Clearing the grid and leaving the query typed is what made the selector
  // read as broken: nothing happened until you typed again.
  _rerunSearch();
  syncHash();
}

// ── Search ─────────────────────────────────────────────────────────────────────

let _searchAbort = null;
let _searchDebounceTimer = null;

function setupSearchDebounce() {
  const input = document.getElementById('search-input');
  if (!input) return;
  input.addEventListener('input', () => {
    clearTimeout(_searchDebounceTimer);
    const q = input.value.trim();
    if (q.length >= 3) {
      _searchDebounceTimer = setTimeout(() => doSearch(), 400);
    } else if (q.length === 0) {
      // Only on empty, never on one or two characters: that is somebody on
      // their way to a three-letter query, and swapping the page out from
      // under them is worse than a blank pause.
      _searchDebounceTimer = setTimeout(() => showStartPage(), 200);
    }
  });
}

function _showSearchSkeletons() {
  const container = document.getElementById('search-results');
  container.innerHTML = '';
  for (let i = 0; i < 6; i++) {
    const col = document.createElement('div');
    col.className = 'col-6 col-sm-4 col-md-3 col-lg-2';
    col.innerHTML = '<div class="skeleton skeleton-card"></div>';
    container.appendChild(col);
  }
}

// ── Result filters and paging ─────────────────────────────────────────────────

let _searchPage = 1;
let _searchExhausted = false;
let _loadingMore = false;
let _kindFilter = '';   // '' | movie | tv | ova | ona | special
let _dubOnly = false;
let _browse = null;     // null, or the Esplora filters: {list, genre, country, year, sort, status}
let _browseOpts = null; // genres and countries, fetched once

// Each source classifies its catalogue in its own vocabulary, so the chips are
// rebuilt when the source changes rather than offering one of them a filter the
// other cannot answer.
const KIND_FILTERS = {
  streamingcommunity: [['', 'Tutti'], ['movie', 'Film'], ['tv', 'Serie TV']],
  animeunity: [['', 'Tutti'], ['movie', 'Film'], ['tv', 'Serie TV'],
               ['ova', 'OVA'], ['ona', 'ONA'], ['special', 'Speciali']],
};

function renderSearchFilters() {
  const bar = document.getElementById('search-filters');
  if (!bar) return;
  const chips = (KIND_FILTERS[currentSource] || []).map(([value, label]) =>
    `<button class="source-btn${value === _kindFilter ? ' active' : ''}" ` +
    `data-action="search:kind" data-kind="${value}">${label}</button>`).join('');
  // AnimeUnity keeps an Italian dub as a record of its own, so this is a real
  // filter there and meaningless on the other source.
  const dub = currentSource === 'animeunity'
    ? `<button class="source-btn${_dubOnly ? ' active' : ''}" data-action="search:dub" data-on="${_dubOnly ? '0' : '1'}">` +
      `<i class="ti ti-microphone"></i>Solo doppiati IT</button>`
    : '';
  // Pushed to the end of the bar: it changes how results look, not which.
  const views = [['grid', 'ti-layout-grid', 'Griglia'], ['list', 'ti-list', 'Elenco']]
    .map(([view, icon, label]) =>
      `<button class="source-btn${_resultsView === view ? ' active' : ''}" ` +
      `data-action="search:view" data-view="${view}" title="${label}" aria-label="${label}">` +
      `<i class="ti ${icon}"></i></button>`).join('');
  const explore = `<button class="source-btn${_browse ? ' active' : ''}" data-action="search:browse">` +
    `<i class="ti ti-compass"></i>Esplora</button>`;
  bar.innerHTML = chips + dub + explore + `<div class="results-view">${views}</div>`;
  _renderBrowseBar();
  _applyResultsView();
}

// ── Grid or list (#35) ────────────────────────────────────────────────────────
//
// The grid truncates titles to one line, and the parts of one anime differ
// only at the end of theirs. The list is the same cards laid out as rows
// (pages.css, .results-list), so nothing else about a result changes. The
// choice is this browser's own, so it lives in localStorage and the page
// works the same without it.

const _RESULTS_VIEW_KEY = 'sc.resultsView';
let _resultsView = (() => {
  try { return localStorage.getItem(_RESULTS_VIEW_KEY) === 'list' ? 'list' : 'grid'; }
  catch (e) { return 'grid'; }
})();

function _applyResultsView() {
  const container = document.getElementById('search-results');
  if (container) container.classList.toggle('results-list', _resultsView === 'list');
}

function setResultsView(view) {
  _resultsView = view === 'list' ? 'list' : 'grid';
  try { localStorage.setItem(_RESULTS_VIEW_KEY, _resultsView); } catch (e) { /* private window */ }
  renderSearchFilters();
}

// ── Esplora ───────────────────────────────────────────────────────────────────
//
// StreamingCommunity's /archive filters at the source, so unlike the search a
// page that comes back empty really is the end. A typed query takes over: the
// box is the more deliberate act, and the two cannot be combined at the source.

const BROWSE_LISTS = [['archive', 'Archivio'], ['trending', 'Di tendenza'],
                      ['latest', 'Aggiunti di recente'], ['top10', 'Top 10']];
// AnimeUnity's own words for its order and status, which the server accepts verbatim.
const AU_ORDERS = [['', 'Predefinito'], ['Popolarità', 'Popolarità'], ['Valutazione', 'Più votati'],
                   ['Più visti', 'Più visti'], ['Lista A-Z', 'A-Z']];
const AU_STATUSES = [['', 'Stato'], ['In Corso', 'In corso'], ['Terminato', 'Terminato']];
const BROWSE_SORTS = [['', 'Predefinito'], ['views', 'Più visti'],
                      ['score', 'Più votati'], ['release_date', 'Più recenti']];

function _selectHtml(field, options, current) {
  return `<select class="form-select form-select-sm" data-change="search:browse-set" data-field="${field}">` +
    options.map(([v, l]) => `<option value="${escapeHtml(String(v))}"${String(v) === String(current) ? ' selected' : ''}>${escapeHtml(l)}</option>`).join('') +
    '</select>';
}

function _renderBrowseBar() {
  const host = document.getElementById('browse-bar');
  if (!host) return;
  host.style.display = _browse ? '' : 'none';
  if (!_browse) { host.innerHTML = ''; return; }
  const o = _browseOpts || {genres: [], countries: []};
  // Genres are per kind at the source, so with no kind chosen they say which.
  const genres = [['', 'Genere']].concat(o.genres
    .filter(g => !g.type || !_kindFilter || g.type === _kindFilter)
    .map(g => [g.id, _kindFilter || !g.type ? g.name : `${g.name} · ${g.type === 'movie' ? 'film' : 'serie'}`]));
  const thisYear = new Date().getFullYear();
  const years = [['', 'Anno']];
  for (let y = thisYear; y >= 1950; y--) years.push([y, String(y)]);
  const au = currentSource === 'animeunity';   // one archive, no ranked lists, no countries
  const ranked = !au && _browse.list !== 'archive';   // the ranked lists take no filters
  host.innerHTML = '<div class="d-flex flex-wrap gap-2 mb-3">' +
    (au ? '' : _selectHtml('list', BROWSE_LISTS, _browse.list)) +
    (au ? _selectHtml('genre', genres, _browse.genre) + _selectHtml('year', years, _browse.year) +
          _selectHtml('status', AU_STATUSES, _browse.status) + _selectHtml('sort', AU_ORDERS, _browse.sort) :
     ranked ? '' :
      _selectHtml('genre', genres, _browse.genre) +
      _selectHtml('year', years, _browse.year) +
      _selectHtml('country', [['', 'Paese']].concat(o.countries.map(c => [c.id, c.name])), _browse.country) +
      _selectHtml('sort', BROWSE_SORTS, _browse.sort)) +
    '</div>';
}

async function toggleBrowse() {
  if (_browse) {
    _browse = null;
    renderSearchFilters();
    _searchResults = [];
    document.getElementById('search-results').innerHTML = '';
    _rerunSearch();
    return;
  }
  _browse = {list: 'archive', genre: '', country: '', year: '', sort: '', status: ''};
  renderSearchFilters();
  doSearch();
  _loadBrowseOpts();
}

function _loadBrowseOpts() {
  if (_browseOpts || currentSource === 'raiplay') return;   // RaiPlay has no browse lists
  const src = currentSource;
  api.get('/api/search/browse/options', {source: src}).then(o => {
    if (src !== currentSource) return;   // the source changed while it loaded
    _browseOpts = o;
    _renderBrowseBar();
  }).catch(() => { /* the other filters still work without the menus */ });
}

function setBrowseField(field, value) {
  if (!_browse) return;
  _browse[field] = value;
  if (field === 'list') renderSearchFilters(); else _renderBrowseBar();
  doSearch();
}

function setKindFilter(kind) {
  if (kind === _kindFilter) return;
  _kindFilter = kind;
  // A genre belongs to one kind; keeping it would ask for a combination that matches nothing.
  if (_browse) _browse.genre = '';
  renderSearchFilters();
  _afterFilterChange();
}

function setDubOnly(on) {
  _dubOnly = !!on;
  renderSearchFilters();
  _afterFilterChange();
}

function _rerunSearch() {
  const input = document.getElementById('search-input');
  if (input && input.value.trim()) doSearch();
  else showStartPage();
}

// With a query the filter belongs to the source, or paging and filtering stop
// composing: a page of sixty narrowed to four in the browser would page through
// a window that has already been narrowed. On the rails there is nothing to
// page, so it is applied where the cards already are.
function _afterFilterChange() {
  syncHash();
  const input = document.getElementById('search-input');
  if ((input && input.value.trim()) || _browse) doSearch();
  else applyClientFilter();
}

// A plain object for api.url, which drops undefined and keeps ''. That
// distinction matters here: an empty media_type must be *absent*, not sent
// blank, so the optional filters resolve to undefined rather than ''.
function _searchParams(q, page) {
  return {
    q, source: currentSource, page: String(page),
    media_type: _kindFilter || undefined,
    // Sent only where it means something; the other source answers 422 for it.
    dubbed: (_dubOnly && currentSource === 'animeunity') ? 'true' : undefined,
  };
}

function _setMoreVisible(on) {
  const wrap = document.getElementById('search-more');
  if (wrap) wrap.style.display = on ? '' : 'none';
}

// Cards are rendered from a base index rather than from the array, so a page
// appended later indexes into the same flat _searchResults and card n keeps
// pointing at title n forever.
function renderResultCards(items, container, baseIndex,
                           wrapperClass = 'col-6 col-sm-4 col-md-3 col-lg-2') {
  items.forEach((item, i) => {
    const idx = baseIndex + i;
    const isMovie = item.type === 'movie';
    const kind = kindBadge(item);
    const year = itemYear(item);
    const score = item.score ? parseFloat(item.score).toFixed(1) : null;
    const posterUrl = item.poster
      ? (item.poster.startsWith('http') ? item.poster : `/api/image/${item.poster}`)
      : '';
    const card = document.createElement('div');
    card.className = wrapperClass;
    card.dataset.idx = String(idx);
    const posterHtml = posterUrl
      ? `<img src="${posterUrl}" alt="" loading="lazy" onerror="posterError(this)">`
      : '';
    // Movie cards carry no status ribbon: a movie can be requested again
    // freely (denied/failed/cancelled never block it), so a "richiesto" chip
    // would just read as blocked when it is not. TV and anime keep it — their
    // status is read from the grouped request rows anyway, not per-title.
    const ribbonHtml = isMovie
      ? ''
      : `<div class="status-ribbon" data-ribbon-for="${escapeHtml(String(item.id))}"></div>`;
    card.innerHTML = `
      <a class="result-card" href="${escapeHtml(titleHash(item))}" data-action="search:open" data-idx="${idx}">
        <div class="poster-wrap">
          ${posterHtml}
          <div class="poster-noimg" style="${posterUrl?'display:none':''}">&#127916;</div>
          <div class="poster-overlay"></div>
          ${ribbonHtml}
          <button class="fav-btn" data-action="fav:toggle" data-idx="${idx}" aria-label="Preferiti"></button>
          <div class="poster-play"><i class="ti ti-player-play-filled" style="font-size:16px"></i></div>
        </div>
        <div class="card-meta">
          <div class="card-title-text" title="${escapeHtml(item.name)}">${escapeHtml(item.name)}</div>
          <div class="card-badges">
            <span class="badge ${kind.cls}">${escapeHtml(kind.label)}</span>
            ${score?`<span class="badge bg-yellow-lt">★ ${score}</span>`:''}
            ${year?`<span style="font-size:10px;color:var(--text-muted)">${year}</span>`:''}
          </div>
        </div>
      </a>`;
    container.appendChild(card);
  });
  paintFavorites();
}

async function doSearch(options) {
  const append = !!(options && options.append);
  const q = document.getElementById('search-input').value.trim();
  if (currentSource === 'youtube') {
    if (q) doYoutubeSearch(q);
    return;
  }
  if (currentSource === 'raiplay') {
    if (q) doRaiplaySearch(q);
    return;
  }
  if (currentSource === 'podcasts') {
    if (q) doPodcastSearch(q);
    return;
  }
  const browsing = !q && !!_browse;
  if (!q && !browsing) return;
  // The boot no longer blocks routing on the domain, so a search restored
  // from the address can start before it is known. Asking costs nothing once
  // it is: ensureDomain() shares the one request.
  if (currentSource !== 'animeunity') {
    await ensureDomain();
    if (!currentDomain) { openSettings(); return; }
  }
  if (append && (_loadingMore || _searchExhausted)) return;

  if (!append) {
    // Only a fresh search cancels what is in flight. A load-more must not abort
    // itself, and must not be aborted by the debounce still pending from the
    // last keystroke.
    if (_searchAbort) _searchAbort.abort();
    _searchAbort = new AbortController();
    _searchPage = 1;
    _searchExhausted = false;
    _searchResults = [];
    _requestStatus = {};
    _setStartPageVisible(false);
  }

  const container = document.getElementById('search-results');
  const btn = document.getElementById('search-btn');
  const moreBtn = document.getElementById('search-more-btn');
  const moreLabel = moreBtn ? moreBtn.innerHTML : '';
  if (append) {
    _loadingMore = true;
    if (moreBtn) {
      moreBtn.disabled = true;
      moreBtn.innerHTML = '<span class="spinner-border spinner-border-sm me-1"></span>Carico...';
    }
  } else {
    btn.disabled = true;
    btn.innerHTML = '<span class="spinner-border spinner-border-sm me-1"></span>Cerca';
    _showSearchSkeletons();
    _setMoreVisible(false);
  }

  try {
    let results;
    try {
      const opts = append ? undefined : {signal: _searchAbort.signal};
      results = browsing
        ? await api.get('/api/search/browse', {
            source: currentSource, status: _browse.status || undefined,
            order: currentSource === 'animeunity' ? _browse.sort || undefined : undefined,
            list: _browse.list, page: String(_searchPage),
            media_type: _kindFilter || undefined,
            genre: _browse.genre || undefined, year: _browse.year || undefined,
            country: _browse.country || undefined,
            sort: currentSource === 'animeunity' ? undefined : _browse.sort || undefined,
          }, opts)
        : await api.get('/api/search', _searchParams(q, _searchPage), opts);
    } catch (e) {
      if (e.name === 'AbortError') throw e;   // handled by the catch below
      const detail = escapeHtml(errText(e));
      if (append) showToast(detail, 'danger');
      else container.innerHTML = `<div class="col-12"><div class="alert alert-danger">${detail}</div></div>`;
      return;
    }
    if (!append) container.innerHTML = '';

    renderResultCards(results, container, _searchResults.length);
    _searchResults = _searchResults.concat(results);
    syncHash();

    // A filtered page coming back empty means "none of that kind here", not
    // "no more results". StreamingCommunity has no filter of its own, so the
    // panel applies one per page, and the source groups its results by kind:
    // measured, a query whose first page is sixty series has its films on a
    // later one. AnimeUnity filters at the source, where the offset walks the
    // filtered catalogue, so there an empty page really is the end.
    const filterIsPerPage = !browsing && currentSource !== 'animeunity' && !!_kindFilter;
    _searchExhausted = !results.length && !filterIsPerPage;

    if (!_searchResults.length) {
      container.innerHTML = '<div class="col-12"><p class="text-muted">Nessun risultato.</p></div>';
    } else if (append && !results.length) {
      showToast('Nessun altro risultato', 'info');
    }
    _setMoreVisible(!_searchExhausted);

    loadRequestStatuses(results.filter(r => r.type !== 'movie').map(r => String(r.id)));
  } catch(e) {
    if (e.name === 'AbortError') return; // cancelled by new search
    if (append) showToast('Errore di rete', 'danger');
    else container.innerHTML=`<div class="col-12"><div class="alert alert-danger">Errore: ${escapeHtml(e.message)}</div></div>`;
  } finally {
    if (append) {
      _loadingMore = false;
      if (moreBtn) { moreBtn.disabled = false; moreBtn.innerHTML = moreLabel; }
    } else {
      btn.disabled=false; btn.innerHTML='<i class="ti ti-search me-1"></i>Cerca';
    }
  }
}

async function loadMoreResults() {
  if (_loadingMore || _searchExhausted) return;
  _searchPage += 1;
  await doSearch({append: true});
}

// ── Start page ────────────────────────────────────────────────────────────────
//
// With nothing typed, the source's own front page: what is trending, what was
// added lately, today's top ten, the latest anime episodes. It is decoration, so
// it degrades to a bare search box rather than to an error banner — a red box
// where a carousel was is worse than no carousel.

let _homeAbort = null;
const _homeCache = {};   // source -> shelves, for a switch back and forth

function _setStartPageVisible(on) {
  const shelves = document.getElementById('home-shelves');
  const results = document.getElementById('search-results');
  const hero = document.getElementById('search-hero');
  if (hero) hero.style.display = on ? '' : 'none';
  if (shelves) shelves.style.display = on ? '' : 'none';
  if (results) results.style.display = on ? 'none' : '';
  if (on) _setMoreVisible(false);
}

// What happens on arriving at the search page, from the nav or from a link.
//
// With an empty box it is the start page. With a query it is that query's
// results — but only when there are none on screen, so coming back to the tab
// after a look at Download does not silently re-run the search you already
// have.
function searchPageEnter() {
  const input = document.getElementById('search-input');
  if (!input || !(input.value.trim() || _browse)) { showStartPage(); return; }
  if (_browse) _loadBrowseOpts();   // restored from the address: the menus still need filling
  if (!_searchResults.length) doSearch();
  else _setStartPageVisible(false);
}


function _shelfSkeletons() {
  const card = '<div class="shelf-item"><div class="skeleton skeleton-card"></div></div>';
  return ('<div class="shelf"><div class="shelf-rail">' + card.repeat(8) + '</div></div>').repeat(2);
}

async function showStartPage() {
  const host = document.getElementById('home-shelves');
  if (!host || currentSource === 'youtube' || currentSource === 'raiplay') return;
  if (currentSource !== 'animeunity') {
    await ensureDomain();
    if (!currentDomain) { _setStartPageVisible(false); return; }
  }

  _setStartPageVisible(true);
  if (_homeCache[currentSource]) { renderShelves(); return; }

  if (_homeAbort) _homeAbort.abort();
  _homeAbort = new AbortController();
  const source = currentSource;
  host.innerHTML = _shelfSkeletons();
  try {
    // A 409 with no domain configured throws like any other refusal, and
    // lands in the catch below, which leaves the same bare search box.
    const body = await api.get('/api/home', {source}, {signal: _homeAbort.signal});
    _homeCache[source] = body.shelves || [];
    if (source !== currentSource) return;  // switched away while it was in flight
    renderShelves();
  } catch (e) {
    if (e.name === 'AbortError') return;
    host.innerHTML = '';
  }
}

// The start page's own backdrop: a handful of titles the source is showing
// today, behind the headline. Decoration, so it is drawn from what has
// already been fetched and simply stays empty when there is nothing.
function _renderHeroArt(items) {
  const art = document.getElementById('search-hero-art');
  if (!art) return;
  const withArt = items.filter(i => i.poster);
  if (!withArt.length) { art.innerHTML = ''; return; }
  // Sampled without replacement, so the strip never repeats a title.
  const pool = [...withArt];
  const picked = [];
  while (picked.length < 7 && pool.length) {
    picked.push(pool.splice(Math.floor(Math.random() * pool.length), 1)[0]);
  }
  art.innerHTML = picked
    .map(i => `<span style="background-image:url('${encodeURI(posterUrl(i))}')"></span>`)
    .join('');
}

function renderShelves() {
  const host = document.getElementById('home-shelves');
  const shelves = _homeCache[currentSource] || [];
  host.innerHTML = '';
  // One flat array across every rail, reset once here and appended to in order,
  // so openTitle(idx) needs no special case for the start page.
  _searchResults = [];
  _requestStatus = {};
  const ribbonIds = [];

  _shelfSyncs = [];
  shelves.forEach(shelf => {
    const section = document.createElement('div');
    section.className = 'shelf';
    section.innerHTML =
      `<div class="shelf-head"><div class="shelf-title">${escapeHtml(shelf.title)}</div></div>` +
      '<div class="shelf-rail-wrap">' +
        '<button class="shelf-arrow shelf-arrow-prev" hidden aria-label="Titoli precedenti">' +
          '<i class="ti ti-chevron-left"></i></button>' +
        '<div class="shelf-rail"></div>' +
        '<button class="shelf-arrow shelf-arrow-next" hidden aria-label="Titoli successivi">' +
          '<i class="ti ti-chevron-right"></i></button>' +
      '</div>';
    renderResultCards(shelf.items, section.querySelector('.shelf-rail'),
                      _searchResults.length, 'shelf-item');
    _searchResults = _searchResults.concat(shelf.items);
    shelf.items.forEach(i => { if (i.type !== 'movie') ribbonIds.push(String(i.id)); });
    host.appendChild(section);
    _shelfSyncs.push(_wireShelfArrows(section));
  });
  _renderHeroArt(_searchResults);

  applyClientFilter();
  loadRequestStatuses(ribbonIds);
}

// The arrows scroll a few titles at a time rather than a whole screenful: the
// rail is a browse, and losing your place in it is worse than taking two clicks.
// Each one hides itself at the end it points at, so a rail that already fits
// shows neither.
let _shelfSyncs = [];

function _wireShelfArrows(section) {
  const rail = section.querySelector('.shelf-rail');
  const prev = section.querySelector('.shelf-arrow-prev');
  const next = section.querySelector('.shelf-arrow-next');

  function step() {
    const card = rail.querySelector('.shelf-item:not(.d-none)');
    const one = (card ? card.offsetWidth : 132) + 12;   // the rail's gap
    // Three cards, unless the rail is too narrow to show three — then as many
    // as fit, and never less than one.
    return Math.max(one, Math.min(one * 3, Math.floor(rail.clientWidth / one) * one));
  }

  function sync() {
    const max = rail.scrollWidth - rail.clientWidth;
    const scrollable = max > 4;   // a couple of pixels of rounding is not overflow
    prev.hidden = !scrollable || rail.scrollLeft <= 2;
    next.hidden = !scrollable || rail.scrollLeft >= max - 2;
  }

  prev.addEventListener('click', () => rail.scrollBy({left: -step(), behavior: 'smooth'}));
  next.addEventListener('click', () => rail.scrollBy({left: step(), behavior: 'smooth'}));
  rail.addEventListener('scroll', sync, {passive: true});
  sync();
  return sync;
}

function _syncShelfArrows() {
  _shelfSyncs.forEach(sync => sync());
}

window.addEventListener('resize', _syncShelfArrows);

function itemMatchesFilter(item) {
  if (_kindFilter &&
      String(item.media_type || item.type || '').toLowerCase() !== _kindFilter) return false;
  if (_dubOnly && currentSource === 'animeunity' && !item.dubbed) return false;
  return true;
}

// The rails are whatever the source's front page holds: there is no server-side
// variant of them to ask for, and no paging to keep honest. So the chips hide
// cards instead of refetching — instant, and it cannot desynchronise an index,
// because nothing is removed and nothing is reordered.
function applyClientFilter() {
  const host = document.getElementById('home-shelves');
  if (!host) return;
  host.querySelectorAll('.shelf').forEach(section => {
    let visible = 0;
    section.querySelectorAll('.shelf-item').forEach(card => {
      const item = _searchResults[Number(card.dataset.idx)];
      const show = !item || itemMatchesFilter(item);
      card.classList.toggle('d-none', !show);
      if (show) visible++;
    });
    section.classList.toggle('d-none', visible === 0);
  });
  _syncShelfArrows();
}

// ── Request status on the result cards ─────────────────────────────────────────
//
// The one thing worth taking from Seerr: the state of a title is readable on the
// card itself, without opening anything.

const STATUS_RIBBONS = {
  pending:         { label: 'Richiesto',    cls: 'ribbon-pending',   icon: 'ti-clock' },
  approved:        { label: 'Approvato',    cls: 'ribbon-approved',  icon: 'ti-check' },
  downloading:     { label: 'In download',  cls: 'ribbon-download',  icon: 'ti-download' },
  // Not "Disponibile": the panel never learns how many episodes a series has
  // without asking the source, and this ribbon is painted from one call that
  // decorates a whole page of cards. "In libreria" is what it can actually
  // vouch for — the count says how much, instead of implying all of it.
  completed:       { label: 'In libreria',  cls: 'ribbon-available', icon: 'ti-circle-check' },
  available:       { label: 'In libreria',  cls: 'ribbon-available', icon: 'ti-circle-check' },
  denied:          { label: 'Rifiutato',    cls: 'ribbon-denied',    icon: 'ti-x' },
  failed:          { label: 'Fallito',      cls: 'ribbon-denied',    icon: 'ti-alert-triangle' },
  needs_attention: { label: 'Attenzione',   cls: 'ribbon-attention', icon: 'ti-alert-circle' },
  cancelled:       { label: 'Annullato',    cls: 'ribbon-denied',    icon: 'ti-ban' },
};

async function loadRequestStatuses(externalIds) {
  if (!externalIds.length || !(can('REQUEST') || can('DOWNLOAD'))) return;
  try {
    const statuses = await api.post('/api/requests/status',
      { source: currentSource, external_ids: externalIds });
    // Merged, not replaced. Called with only the new page's ids, an
    // assignment would wipe every ribbon already painted on the pages
    // before it, because renderRequestRibbons re-reads the whole map.
    // Staleness is bounded: _requestStatus is cleared on every fresh
    // search and on a source switch.
    Object.assign(_requestStatus, statuses);
    renderRequestRibbons();
  } catch (e) { /* the cards simply stay plain */ }
}

const IN_LIBRARY_STATUSES = new Set(['completed', 'available']);

// What the ribbon can add without overstating: one episode names itself, more
// than one is counted. The server sends season and episode_number precisely so
// this does not have to guess, and a film is never counted — it is one file,
// and films carry no ribbon anyway.
function ribbonDetail(info) {
  if (!IN_LIBRARY_STATUSES.has(info.status) || info.media_type === 'film') return '';
  const n = info.library_count || 0;
  if (n === 1 && info.season != null && info.episode_number != null) {
    const pad = v => String(v).padStart(2, '0');
    return `S${pad(info.season)}E${pad(info.episode_number)}`;
  }
  return n ? `${n} ep` : '';
}

function renderRequestRibbons() {
  document.querySelectorAll('[data-ribbon-for]').forEach(el => {
    const info = _requestStatus[el.dataset.ribbonFor];
    const style = info && STATUS_RIBBONS[info.status];
    if (!style) { el.innerHTML = ''; el.className = 'status-ribbon'; return; }
    const detail = ribbonDetail(info);
    el.className = `status-ribbon ${style.cls}`;
    el.innerHTML = `<i class="ti ${style.icon}"></i>${style.label}` +
      (detail ? `<span class="ribbon-count">${escapeHtml(detail)}</span>` : '');
  });
}


// ── YouTube ──────────────────────────────────────────────────────────────────
//
// Results come from yt-dlp on the server. Thumbnails are YouTube's own public
// image host, loaded directly: the image proxy only serves the configured domain.

let _ytAbort = null;

function _fmtDuration(sec) {
  const s = Math.round(Number(sec) || 0);
  const h = Math.floor(s / 3600), m = Math.floor((s % 3600) / 60), r = s % 60;
  const pad = v => String(v).padStart(2, '0');
  return h ? `${h}:${pad(m)}:${pad(r)}` : `${m}:${pad(r)}`;
}

async function doYoutubeSearch(q) {
  const container = document.getElementById('search-results');
  if (_ytAbort) _ytAbort.abort();
  _ytAbort = new AbortController();
  // A playlist link is followed, not searched: the search would read it as a query.
  if (/[?&]list=/.test(q) && !/[?&]v=/.test(q)) return previewYoutubePlaylist(q, container);
  container.innerHTML = '<div class="col-12 text-center text-secondary py-4">' +
    '<span class="spinner-border spinner-border-sm me-2"></span>Cerco su YouTube...</div>';
  try {
    const items = await api.get('/api/youtube/search', {q}, {signal: _ytAbort.signal});
    if (!items.length) {
      container.innerHTML = '<div class="col-12 text-center text-secondary py-4">Nessun risultato.</div>';
      return;
    }
    // Same grid as the poster cards, with the poster's 2:3 turned into 3:2.
    container.innerHTML = items.map(v => `
      <div class="col-6 col-sm-4 col-md-3 col-lg-2">
        <div class="result-card">
          <div class="poster-wrap" style="aspect-ratio:3/2">
            <img src="https://i.ytimg.com/vi/${encodeURIComponent(v.id)}/mqdefault.jpg" alt=""
                 loading="lazy" referrerpolicy="no-referrer">
            <div class="poster-overlay"></div>
          </div>
          <div class="card-meta">
            <div class="card-title-text" title="${escapeHtml(v.title)}">${escapeHtml(v.title)}</div>
            <div class="text-secondary small text-truncate">${escapeHtml(v.channel)}${v.duration ? ' · ' + _fmtDuration(v.duration) : ''}</div>
            <button class="btn btn-primary btn-sm w-100 mt-2" data-action="yt:download"
                    data-id="${escapeHtml(v.id)}" data-title="${escapeHtml(v.title)}">
              <i class="ti ti-download me-1"></i>Scarica
            </button>
          </div>
        </div>
      </div>`).join('');
  } catch (e) {
    if (e.name === 'AbortError') return;
    container.innerHTML = '';
    showToast(e.message || 'Ricerca YouTube fallita', 'danger');
  }
}

async function ytDownload(d) {
  try {
    await api.post('/api/download/youtube', {video_id: d.id, title: d.title});
    showToast('Download avviato', 'success');
  } catch (e) {
    showToast(e.message || 'Impossibile avviare il download', 'danger');
  }
}

async function loadYoutubePath() {
  const input = document.getElementById('yt-path');
  if (!input) return;
  try {
    const p = await api.get('/api/youtube/path');
    input.value = p.path;
    input.placeholder = p.default;
  } catch (e) { /* the field stays empty; saving still works */ }
  try {
    document.getElementById('yt-lang').value = (await api.get('/api/youtube/lang')).lang;
  } catch (e) { /* the menu keeps its first option */ }
}

async function saveYoutubeLang(lang) {
  try {
    await api.put('/api/youtube/lang', {lang});
    showToast('Lingua salvata', 'success');
  } catch (e) {
    showToast(e.message || 'Lingua non salvata', 'danger');
    loadYoutubePath();
  }
}

async function saveYoutubePath() {
  const input = document.getElementById('yt-path');
  try {
    const p = await api.put('/api/youtube/path', {path: input.value.trim()});
    input.value = p.path;
    showToast('Cartella salvata', 'success');
  } catch (e) {
    showToast(e.message || 'Cartella non valida', 'danger');
  }
}

// ── Delegated handlers ───────────────────────────────────────────────────────

registerActions({
  'yt:download':   d => ytDownload(d),
  'rp:open':       d => rpOpen(d.path),
  'pc:open':       d => pcOpen(d.feed),
  'pc:follow':     d => pcFollow(d.feed),
  'pc:download':   (d, el) => pcDownload(d.feed, d.guid, el),
  'pc:follows':    () => pcFollows(),
  'pc:unfollow':   (d, el) => pcUnfollow(d.id, el),
  'pc:back':       () => pcBack(),
  'pc:genre':      () => pcGenreChanged(),
  'rp:season':     d => rpSeason(d.path, d.name),
  'rp:download':   (d, el) => rpDownload(d, el),
  'rp:back':       () => rpBack(),
  'yt:savePath':   () => saveYoutubePath(),
  'yt:lang':       (d, el) => saveYoutubeLang(el.value),
  'yt:follow':     (d, el) => followYoutubePlaylist(d.url, el),
  'yt:unfollow':   (d, el) => unfollowYoutubePlaylist(d.id, el),
  'search:source': d => setSource(d.source),
  'search:run':    () => doSearch(),
  'search:more':   () => loadMoreResults(),
  'search:kind':   d => setKindFilter(d.kind),
  'search:dub':    d => setDubOnly(d.on === '1'),
  'search:view':   d => setResultsView(d.view),
  'search:browse': () => toggleBrowse(),
  'search:browse-set': (d, el) => setBrowseField(d.field, el.value),
  'search:open':   d => openTitle(Number(d.idx)),
});


// ── The address ──────────────────────────────────────────────────────────────
//
// The query is the page here, so it is what the link has to carry. The page
// number is not: restoring "page 4" would mean four requests to the source
// before anything appeared, and the results of pages 1-3 are what the user
// actually wants back first.

registerPageHash('search', {
  read: () => ({
    params: {
      q: document.getElementById('search-input')?.value.trim() || null,
      src: currentSource !== 'streamingcommunity' ? currentSource : null,
      type: _kindFilter || null,
      dub: _dubOnly ? '1' : null,
      // Esplora has no query to restore, so its filters are the address.
      br: _browse ? _browse.list : null,
      g: _browse?.genre || null, c: _browse?.country || null,
      y: _browse?.year || null, so: _browse?.sort || null, st: _browse?.status || null,
    },
  }),
  apply: params => {
    const input = document.getElementById('search-input');
    if (input) input.value = params.q || '';
    // Not setSource(): that clears the grid and re-runs the search, which is
    // the opposite of restoring one. Only the parts that are state.
    currentSource = ['animeunity', 'youtube', 'raiplay', 'podcasts'].includes(params.src) ? params.src : 'streamingcommunity';
    _markSourceButtons(currentSource);
    _showYoutubeMode(currentSource === 'youtube');
    _showRaiplayMode(currentSource === 'raiplay');
    _showPodcastMode(currentSource === 'podcasts');
    _kindFilter = params.type || '';
    _dubOnly = params.dub === '1';
    _browse = params.br ? {list: params.br, genre: params.g || '', country: params.c || '',
                           year: params.y || '', sort: params.so || '', status: params.st || ''} : null;
    _browseOpts = null;
    _searchResults = [];
    _searchPage = 1;
    _searchExhausted = false;
    renderSearchFilters();
  },
});

// ── YouTube playlists ───────────────────────────────────────────────────────

async function previewYoutubePlaylist(url, container) {
  container.innerHTML = '<div class="col-12 text-center text-secondary py-4">' +
    '<span class="spinner-border spinner-border-sm me-2"></span>Leggo la playlist...</div>';
  try {
    const p = await api.get('/api/youtube/playlists/preview', {url}, {signal: _ytAbort.signal});
    container.innerHTML = `
      <div class="col-12"><div class="card card-body">
        <div class="h5 mb-1">${escapeHtml(p.title)}</div>
        <div class="text-secondary small mb-3">${p.count} video disponibili</div>
        <button class="btn btn-primary align-self-start" data-action="yt:follow" data-url="${escapeHtml(url)}">
          <i class="ti ti-bookmark-plus me-1"></i>Segui playlist</button>
      </div></div>`;
  } catch (e) {
    if (e.name === 'AbortError') return;
    container.innerHTML = '';
    showToast(e.message || 'Impossibile leggere la playlist', 'danger');
  }
}

async function followYoutubePlaylist(url, el) {
  // The choice is made per playlist: the existing videos are downloaded only if asked for.
  const archive = await scConfirm(
    'Scaricare anche i video già presenti nella playlist?\n' +
    'OK: tutti i video. Annulla: solo quelli aggiunti da ora.');
  el.disabled = true;
  try {
    await api.post('/api/youtube/playlists', {url, mode: archive ? 'all' : 'new'});
    showToast('Playlist seguita', 'success');
    loadYoutubeFollows();
  } catch (e) {
    el.disabled = false;
    showToast(e.message || 'Impossibile seguire la playlist', 'danger');
  }
}

async function loadYoutubeFollows() {
  const box = document.getElementById('yt-follows');
  if (!box) return;
  try {
    const data = await api.get('/api/youtube/playlists');
    box.innerHTML = data.playlists.length ? data.playlists.map(f => `
      <div class="d-flex align-items-center justify-content-between gap-2 border-bottom py-1">
        <span class="text-truncate">${escapeHtml(f.title)}
          <span class="text-secondary">${f.mode === 'all' ? 'tutti i video' : 'solo nuovi'}</span></span>
        <button class="btn btn-outline-danger btn-sm" data-action="yt:unfollow" data-id="${f.id}">
          <i class="ti ti-bookmark-off"></i></button>
      </div>`).join('') : '<span class="text-secondary">Nessuna playlist seguita.</span>';
  } catch (e) {
    box.innerHTML = '';
  }
}

async function unfollowYoutubePlaylist(id, el) {
  if (!await scConfirm('Smettere di seguire questa playlist?')) return;
  el.disabled = true;
  try {
    await api.del(`/api/youtube/playlists/${id}`);
    loadYoutubeFollows();
  } catch (e) {
    el.disabled = false;
    showToast(e.message || 'Impossibile smettere di seguire', 'danger');
  }
}
