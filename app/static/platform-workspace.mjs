export function platformWorkspace({state, api, escape, showModal, action, toast, refresh, importImages}) {
  const $ = id => document.getElementById(id);
  const catalog = {page: 1, query: '', modality: '', commercial_use: 'permitted', access: 'direct', registry: '', masks: '', followup: '', images: '', license: '', filtersOpen: false, items: []};
  const registries = ['IDC', 'TCIA', 'Grand Challenge', 'GDC', 'OpenNeuro', 'ISIC Archive', 'Hugging Face', 'Zenodo', 'MSD', 'HTAN'];
  const useLabel = {unknown: 'licence inconnue', permitted: 'usage commercial permis', noncommercial: 'non commercial', permission_required: 'permission requise'};
  const accessText = {unknown: 'accès inconnu', direct: 'accès ouvert', login: 'connexion requise', account: 'compte requis', request: 'permission requise'};
  let poll;
  function scheduleRefresh() {
    poll = setTimeout(() => {
      if (state.tab !== 'datasets') return;
      if ($('modal').open || document.activeElement?.closest('#dataset-search, #catalog-filters')) return scheduleRefresh();
      action(renderDatasets)();
    }, 4000);
  }
  const FILTER_FIELDS = [
    {name: 'commercial_use', label: 'Usage commercial', choices: [['permitted', 'Usage commercial permis'], ['noncommercial', 'Non commercial'], ['permission_required', 'Permission requise'], ['unknown', 'Licence inconnue'], ['', 'Tous les usages']]},
    {name: 'access', label: 'Accès', choices: [['direct', 'Accès ouvert'], ['account', 'Compte requis'], ['login', 'Connexion requise'], ['request', 'Demande d’accès'], ['unknown', 'Accès inconnu'], ['', 'Tous les accès']]},
    {name: 'registry', label: 'Source', choices: [['', 'Toutes les sources'], ...registries.map(name => [name, name])]},
    {name: 'modality', label: 'Modalité', choices: [['', 'Toutes les modalités'], ['CT', 'CT'], ['MR', 'IRM']]},
    {name: 'masks', label: 'Masques', choices: [['', 'Tous les masques'], ['yes', 'Avec masque'], ['no', 'Sans masque'], ['unknown', 'Masque non précisé']]},
    {name: 'followup', label: 'Suivi', choices: [['', 'Tout suivi'], ['yes', 'Avec suivi'], ['no', 'Sans suivi'], ['unknown', 'Suivi non précisé']]},
    {name: 'license', label: 'Licence', choices: [['', 'Toutes les licences'], ['named', 'Licence renseignée'], ['unverified', 'Licence non vérifiée']]},
    {name: 'images', label: 'Images', choices: [['', 'Toutes les images'], ['ready', 'Dossier DICOM'], ['missing', 'Sans images importées']]},
  ];
  const FILTER_ICON = '<svg viewBox="0 0 24 24" width="18" height="18" aria-hidden="true"><path d="M4 5h16l-6.2 7.4V19l-3.6 1.6v-8.2L4 5z" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linejoin="round"/></svg>';
  let searchTimer;
  const options = (values, selected = '') => values.map(([value, label]) => `<option value="${escape(value)}" ${value === selected ? 'selected' : ''}>${escape(label)}</option>`).join('');
  const catalogRequest = () => {
    const params = new URLSearchParams({page: catalog.page, q: catalog.query});
    for (const field of FILTER_FIELDS) params.set(field.name, catalog[field.name] || '');
    return `/api/catalog?${params}`;
  };
  const activeFilterCount = () => FILTER_FIELDS.filter(field => catalog[field.name]).length;
  const setFiltersOpen = open => {
    catalog.filtersOpen = open;
    const panel = $('catalog-filters');
    const button = $('filter-toggle');
    if (!panel || !button) return;
    panel.hidden = !open;
    button.setAttribute('aria-expanded', open ? 'true' : 'false');
  };
  document.addEventListener('click', event => {
    const anchor = $('filter-anchor');
    if (catalog.filtersOpen && anchor && !anchor.contains(event.target)) setFiltersOpen(false);
  });
  document.addEventListener('keydown', event => {
    if (event.key === 'Escape') setFiltersOpen(false);
  });
  const yesNo = value => options([['', 'Inconnu'], ['true', 'Oui'], ['false', 'Non']], value == null ? '' : String(value));
  const split = value => value.split(',').map(s => s.trim()).filter(Boolean);
  const field = (label, name, value = '', extra = '') => `<label class="form-label">${label}<input name="${name}" value="${escape(value)}" ${extra}></label>`;
  const tri = value => value == null ? 'Unknown' : value ? 'Yes' : 'No';
  const projectOptions = () => state.data.projects.map(p => `<option value="${p.id}">${escape(p.name)} / ${p.modality}</option>`).join('');

  function datasetRows(items) {
    if (!items.length) return '<div class="empty"><h2>Aucune fiche</h2><p>Aucune fiche ne correspond à cette recherche.</p></div>';
    const patients = row => {
      const value = row.profile?.patient_count;
      const number = Number(value);
      return Number.isFinite(number) && value !== '' && value != null ? number.toLocaleString('fr-FR') : '—';
    };
    const rows = items.map(row => `<tr><td><strong><a href="${escape(row.url)}" target="_blank" rel="noopener noreferrer">${escape(row.name)}</a></strong><small>${escape(row.registry)}</small></td><td>${escape(row.tumor_types.join(', ') || 'Non précisé')}<small>${escape(row.modalities.join(', ') || 'Modalité non vérifiée')}</small></td><td class="patient-count">${patients(row)}</td><td>${escape(accessText[row.access] || row.access)}<small>${escape(row.license_name)} / ${escape(useLabel[row.commercial_use] || row.commercial_use)}</small></td><td><div class="row-actions"><button class="primary" data-platform-action="use-dataset" data-id="${row.id}">Utiliser ce dataset</button></div></td></tr>`).join('');
    return `<div class="table-scroll"><table><thead><tr><th>Dataset</th><th>Cancer / imagerie</th><th>Patients</th><th>Accès / licence</th><th></th></tr></thead><tbody>${rows}</tbody></table></div>`;
  }
  function paintDatasets(result) {
    const pages = Math.max(1, Math.ceil(result.total / 50));
    const count = activeFilterCount();
    $('dataset-count').textContent = `${result.total} fiches`;
    $('dataset-rows').innerHTML = datasetRows(result.items);
    const search = $('dataset-search');
    if (search && document.activeElement !== search && search.value !== catalog.query) search.value = catalog.query;
    const filters = $('catalog-filters');
    if (filters) {
      for (const field of FILTER_FIELDS) {
        const input = filters.elements[field.name];
        if (input) input.value = catalog[field.name] || '';
      }
    }
    $('catalog-page').textContent = `Page ${catalog.page} / ${pages}`;
    $('catalog-previous').disabled = catalog.page === 1;
    $('catalog-next').disabled = catalog.page * 50 >= result.total;
    $('filter-count').hidden = count === 0;
    $('filter-count').textContent = String(count);
  }
  function mountDatasets(result) {
    const fields = FILTER_FIELDS.map(field => `<label class="filter-field">${escape(field.label)}<select name="${field.name}">${options(field.choices, catalog[field.name])}</select></label>`).join('');
    $('content').innerHTML = `<div class="page-heading"><div><h1>Datasets exploitables</h1><p>La première vue montre les fiches ouvertes dont l’usage commercial est permis.</p></div><div class="actions"><button class="primary" type="button" data-platform-action="dataset-new">Ajouter un dataset</button></div></div>
      <div class="catalog-toolbar"><input id="dataset-search" class="catalog-search" type="search" placeholder="Rechercher un dataset" aria-label="Rechercher un dataset" value="${escape(catalog.query)}" autocomplete="off"><div class="filter-anchor" id="filter-anchor"><button type="button" id="filter-toggle" class="filter-toggle" aria-haspopup="dialog" aria-expanded="${catalog.filtersOpen ? 'true' : 'false'}" aria-controls="catalog-filters" aria-label="Filtres">${FILTER_ICON}<span id="filter-count" class="filter-count"></span></button><form id="catalog-filters" class="filter-popover" ${catalog.filtersOpen ? '' : 'hidden'}><div class="filter-popover-head">Filtres</div><div class="filter-popover-body">${fields}</div></form></div></div>
      <section class="table-panel"><div id="dataset-rows"></div>
      <div class="catalog-pagination"><button type="button" id="catalog-previous" data-platform-action="previous">Précédent</button><span id="catalog-page"></span><span id="dataset-count" class="small-note"></span><button type="button" id="catalog-next" data-platform-action="next">Suivant</button></div></section>
      <p class="small-note">Les filtres se cumulent. « Tous » retire cette contrainte.</p>`;
    $('dataset-search').addEventListener('input', () => {
      clearTimeout(searchTimer);
      searchTimer = setTimeout(action(async () => {
        const input = $('dataset-search');
        if (!input || state.tab !== 'datasets') return;
        catalog.query = input.value.trim();
        catalog.page = 1;
        await renderDatasets();
      }), 250);
    });
    $('catalog-filters').addEventListener('change', action(async () => {
      const data = new FormData($('catalog-filters'));
      for (const field of FILTER_FIELDS) catalog[field.name] = data.get(field.name) || '';
      catalog.page = 1;
      await renderDatasets();
    }));
    $('catalog-filters').addEventListener('submit', event => event.preventDefault());
    $('filter-toggle').addEventListener('click', event => {
      event.stopPropagation();
      setFiltersOpen(!catalog.filtersOpen);
    });
    paintDatasets(result);
  }

  async function renderDatasets() {
    clearTimeout(poll);
    const result = await api(catalogRequest());
    catalog.items = result.items;
    if (state.tab !== 'datasets') return;
    if ($('dataset-search')) paintDatasets(result);
    else mountDatasets(result);
  }

  const ACCESS_LABELS = ['Direct download', 'Login required', 'Account required', 'Request access'];
  const REGISTRY_OPEN = {
    IDC: 'Direct download', TCIA: 'Account required', OpenNeuro: 'Account required', 'ISIC Archive': 'Account required',
    Zenodo: 'Direct download', MSD: 'Direct download', 'Hugging Face': 'Direct download', 'Grand Challenge': 'Account required',
    GDC: 'Request access', HTAN: 'Request access',
  };
  const REGISTRY_MIXED = {
    TCIA: 'Request access', GDC: 'Request access', HTAN: 'Request access', 'Hugging Face': 'Request access',
    IDC: 'Request access', 'ISIC Archive': 'Account required', OpenNeuro: 'Account required', Zenodo: 'Direct download',
  };
  const CURATED_ACCESS = {direct: 'Direct download', login: 'Login required', account: 'Account required', request: 'Request access'};
  const declared = value => value === true || value === 1 || value === '1';
  const sourceHost = url => { try { return new URL(url).host; } catch { return url; } };
  const countLabel = value => {
    if (value == null || value === '') return '';
    const number = Number(value);
    return Number.isFinite(number) ? number.toLocaleString('en-US') : String(value);
  };
  function accessLabel(value, registry) {
    const text = String(value || '').trim();
    if (!text || text === 'unknown') return '';
    if (ACCESS_LABELS.includes(text)) return text;
    if (CURATED_ACCESS[text]) return CURATED_ACCESS[text];
    const lowered = text.toLowerCase();
    const wording = [
      [['direct download', 'download directly', 'downloadable', 'publicly available', 'open access', 'freely available'], 'Direct download'],
      [['login', 'log in', 'sign in', 'credentials', 'authentication'], 'Login required'],
      [['account', 'register', 'create an account', 'signup', 'sign up'], 'Account required'],
      [['request access', 'access request', 'apply', 'approval', 'email', 'contact', 'by request'], 'Request access'],
    ].find(([tokens]) => tokens.some(token => lowered.includes(token)));
    if (wording) return wording[1];
    const code = text.replace(/\u00a0/g, ' ').replace(/[–—]/g, '-').replace(/[·.]/g, ' ').toLowerCase().split(/\s+/).filter(Boolean).join(' ');
    if (code.includes('gated') || code.includes('restricted')) return 'Request access';
    if (code.includes('mixed')) return REGISTRY_MIXED[registry] || 'Request access';
    if (code === 'open' || code === 'mostly open' || code.startsWith('open ')) return REGISTRY_OPEN[registry] || '';
    return '';
  }
  function fact(label, value, empty = 'Not provided') {
    const missing = value == null || value === '' || (Array.isArray(value) && !value.length);
    const text = missing ? empty : Array.isArray(value) ? value.join(', ') : String(value);
    return `<div><dt>${escape(label)}</dt><dd>${missing ? `<span class="ds-unknown">${escape(empty)}</span>` : escape(text)}</dd></div>`;
  }
  function pageNotes(row) {
    const notes = row.profile?.notes;
    if (Array.isArray(notes)) return notes.map(item => String(item).trim()).filter(Boolean);
    if (typeof notes === 'string' && notes.trim()) return [notes.trim()];
    return String(row.notes || '').split('\n').map(item => item.trim()).filter(Boolean);
  }
  function datasetSheet(row) {
    const profile = row.profile || {};
    const domain = profile.domain || '';
    const access = accessLabel(profile.access || row.access, row.registry);
    const downloaded = declared(profile.dl_on != null ? profile.dl_on : row.dicom_ready);
    const integrated = declared(profile.integ_on);
    const longitudinal = declared(profile.longitudinal != null ? profile.longitudinal : row.longitudinal);
    const modalities = profile.modalities?.length ? profile.modalities : row.modalities;
    const tumor = row.tumor_detail || row.tumor_types.join(', ');
    const notes = pageNotes(row);
    const chip = name => name.toLowerCase().replace(/[^a-z0-9]+/g, '-').replace(/^-|-$/g, '');
    const declaration = (label, on, date) => `<article class="ds-declaration-card"><p class="ds-declaration-readout"><strong>${label}</strong><span class="ds-declaration-answer ${on ? 'is-yes' : 'is-no'}">${on ? 'Yes' : 'No'}</span></p><p>${date ? `Declared on <time datetime="${escape(date)}">${escape(date)}</time>.` : 'No declaration date.'}</p>${label === 'Downloaded' && row.dicom_path ? `<p>Local folder: ${escape(row.dicom_path)}</p>` : ''}</article>`;
    return `<div class="ds-detail">
      <p class="ds-kicker">${escape(row.registry)}${profile.trial ? ` · ${escape(profile.trial)}` : ''}</p>
      <div class="ds-drawer-tags">
        <span class="ds-chip${domain ? ` ds-chip-${chip(domain)}` : ''}">${escape(domain || 'Domain not provided')}</span>
        ${profile.sub ? `<span class="ds-chip">${escape(profile.sub)}</span>` : ''}
        ${access ? `<span class="ds-chip ds-chip-on">Access: ${escape(access)}</span>` : ''}
        ${domain === 'Oncology' && declared(profile.survival) && longitudinal ? '<span class="ds-chip ds-chip-on">Valuable</span>' : ''}
      </div>
      ${row.url ? `<p class="ds-toolbar"><a class="ds-open" href="${escape(row.url)}" target="_blank" rel="noreferrer">Open source <span aria-hidden="true">↗</span></a></p>` : ''}
      <nav class="ds-detail-tabs" aria-label="Dataset details" role="tablist">
        <button type="button" class="ds-detail-tab is-active" role="tab" aria-selected="true" data-detail-tab="identity">Identity and source</button>
        <button type="button" class="ds-detail-tab" role="tab" aria-selected="false" tabindex="-1" data-detail-tab="content">Described scientific content</button>
        <button type="button" class="ds-detail-tab" role="tab" aria-selected="false" tabindex="-1" data-detail-tab="page">From the page</button>
      </nav>
      <div class="ds-detail-panel is-active" data-detail-panel="identity">
        <section class="ds-detail-section"><h3>Identity and source</h3><dl class="ds-facts">
          ${fact('Stable dataset ID', row.external_id)}
          ${fact('Source', row.registry)}
          <div><dt>Source page</dt><dd>${row.url ? `<a href="${escape(row.url)}" target="_blank" rel="noreferrer">${escape(sourceHost(row.url))}</a>` : '<span class="ds-unknown">Not provided</span>'}</dd></div>
          ${fact('Trial or study identifier', profile.trial)}
          ${fact('Domain', domain)}
          ${fact('Sub-category', profile.sub)}
        </dl></section>
      </div>
      <div class="ds-detail-panel" data-detail-panel="content" hidden>
        <section class="ds-detail-section"><h3>Described scientific content</h3><dl class="ds-facts">
          ${fact('Tumor or disease', tumor)}
          ${fact('Histology or molecular subtype', profile.hist)}
          ${fact('Treatment context', profile.treatment)}
          ${fact('Modalities', modalities)}
          ${fact('Acquisition timepoints', profile.timepoints)}
          ${fact('Source-reported outcomes', profile.outcomes)}
        </dl></section>
        <section class="ds-detail-section"><h3>Counts and reported states</h3><dl class="ds-facts">
          ${fact('Source-reported patients', countLabel(profile.patient_count), 'Not reported')}
          ${fact('Source-reported segmented patients', countLabel(profile.seg), 'Not reported')}
          ${fact('Segmentation format', profile.seg_format)}
          ${fact('Survival on page', declared(profile.survival) ? 'Reported' : 'Not reported', 'Not reported')}
          ${fact('Survival in patients table', declared(profile.survival_clinical) ? 'Yes' : 'No', 'No')}
          ${fact('Longitudinal imaging', longitudinal ? 'Reported' : 'Not reported', 'Not reported')}
        </dl></section>
        <section class="ds-detail-section"><h3>Access and local declarations</h3><dl class="ds-facts">
          ${fact('Access statement', profile.access && profile.access !== 'unknown' ? profile.access : access)}
          ${fact('Usage license', profile.license || (row.license_name !== 'Unverified' ? row.license_name : ''))}
          ${fact('Commercial use', profile.commercial || (row.commercial_use !== 'unknown' ? row.commercial_use : ''))}
          ${fact('Source-reported update', profile.last_update, 'Not reported')}
          ${fact('Storage reference', row.dicom_path)}
        </dl>
        <div class="ds-declaration-grid">
          ${declaration('Downloaded', downloaded, profile.dl_date)}
          ${declaration('Integrated', integrated, profile.integ_date)}
        </div></section>
      </div>
      <div class="ds-detail-panel" data-detail-panel="page" hidden>
        ${notes.length ? `<section class="ds-notes"><h3>From the page</h3><p>Useful excerpts that do not fit the catalog fields. Copied verbatim.</p>${notes.map(note => `<blockquote>${escape(note)}</blockquote>`).join('')}</section>` : '<p class="ds-tab-empty">No page excerpts were copied.</p>'}
      </div>
    </div>`;
  }
  function bindDetailTabs(root) {
    root.querySelectorAll('[data-detail-tab]').forEach(button => {
      button.onclick = () => {
        const name = button.dataset.detailTab;
        root.querySelectorAll('[data-detail-tab]').forEach(item => {
          const selected = item.dataset.detailTab === name;
          item.classList.toggle('is-active', selected);
          item.setAttribute('aria-selected', selected ? 'true' : 'false');
          item.tabIndex = selected ? 0 : -1;
        });
        root.querySelectorAll('[data-detail-panel]').forEach(panel => { panel.hidden = panel.dataset.detailPanel !== name; });
      };
    });
  }

  function editDataset(row = null) {
    const value = row || {
      name: '', url: '', registry: 'Manual', tumor_types: [], modalities: [],
      access: 'direct', commercial_use: 'permitted', license_name: '', license_url: '',
      longitudinal: null, segmentations: null, notes: '', evidence: [],
    };
    const form = `<form id="dataset-form"><div class="form-grid">${field('Nom du dataset', 'name', value.name, 'required maxlength="255"')}${field('Source', 'registry', value.registry, row ? 'disabled' : 'required maxlength="80"')}</div>${field('Adresse de la source', 'url', value.url, 'required type="url"')}
      <div class="form-grid">${field('Cancer (séparé par des virgules)', 'tumor_types', value.tumor_types.join(', '))}<label class="form-label">Imagerie<select name="modalities">${options([['', 'Non précisée'], ['CT', 'CT'], ['MR', 'IRM'], ['CT,MR', 'CT et IRM']], value.modalities.join(','))}</select></label></div>
      <div class="form-grid"><label class="form-label">Accès<select name="access">${options([['direct', 'Accès ouvert'], ['login', 'Connexion requise'], ['account', 'Compte requis'], ['request', 'Demande d’accès'], ['unknown', 'Accès inconnu']], value.access)}</select></label><label class="form-label">Usage commercial<select name="commercial_use">${options([['permitted', 'Usage commercial permis'], ['noncommercial', 'Non commercial'], ['permission_required', 'Permission requise'], ['unknown', 'Licence inconnue']], value.commercial_use)}</select></label></div>
      ${field('Licence', 'license_name', value.license_name)}${field('Adresse de la licence', 'license_url', value.license_url || '', 'type="url"')}
      <div class="form-grid"><label class="form-label">Suivi longitudinal<select name="longitudinal">${yesNo(value.longitudinal)}</select></label><label class="form-label">Masques<select name="segmentations">${yesNo(value.segmentations)}</select></label></div>
      ${row ? `<label class="form-label">Statut<select name="status">${options([['identified', 'Identifié'], ['contacted', 'Propriétaires contactés'], ['access_requested', 'Accès demandé'], ['downloaded', 'Téléchargé']], value.status)}</select></label>` : ''}
      <label class="form-label">Notes<textarea name="notes" rows="3" maxlength="10000">${escape(value.notes || '')}</textarea></label>
      <details><summary>Preuve dans la source</summary><pre class="protocol">${escape(JSON.stringify(value.evidence || [], null, 2))}</pre>${field('Champ concerné', 'evidence_field', '')}${field('Adresse de la preuve', 'evidence_url', '', 'type="url"')}<label class="form-label">Extrait cité<textarea name="evidence_quote" rows="2" maxlength="2000"></textarea></label></details><p class="small-note">Une fiche ajoutée ici reste dans le catalogue. Une actualisation ultérieure ne remplace pas ces champs.</p><button class="primary">${row ? 'Enregistrer' : 'Ajouter le dataset'}</button></form>`;
    showModal(row ? row.name : 'Ajouter un dataset', row ? `${datasetSheet(row)}<details class="ds-curator"><summary>Modification</summary>${form}</details>` : form);
    if (row) bindDetailTabs($('modal-body'));
    $('dataset-form').onsubmit = action(async event => {
      event.preventDefault(); const data = Object.fromEntries(new FormData(event.target));
      const evidence = [...(value.evidence || [])];
      if (data.evidence_quote) evidence.push({field: data.evidence_field, url: data.evidence_url, quote: data.evidence_quote});
      delete data.evidence_field; delete data.evidence_url; delete data.evidence_quote;
      data.evidence = evidence; data.tumor_types = split(data.tumor_types); data.modalities = split(data.modalities);
      for (const key of ['longitudinal', 'segmentations']) data[key] = data[key] === '' ? null : data[key] === 'true';
      if (row) data.version = row.version;
      const saved = await api(row ? `/api/catalog/${row.id}` : '/api/catalog', data, row ? 'PUT' : 'POST');
      $('modal').close();
      if (!row) revealCreated(saved);
      await renderDatasets();
      toast(row ? 'Fiche mise à jour.' : 'Dataset ajouté.');
    });
  }

  function revealCreated(saved) {
    catalog.page = 1;
    catalog.query = saved.name || '';
    const modality = saved.modalities?.length === 1 ? saved.modalities[0] : '';
    const matches = {commercial_use: saved.commercial_use || '', access: saved.access || '', registry: saved.registry || '', modality};
    for (const field of FILTER_FIELDS) {
      if (!catalog[field.name]) continue;
      if (!(field.name in matches) || catalog[field.name] !== matches[field.name]) catalog[field.name] = '';
    }
  }

  let totalsegTimer;
  async function showTotalseg(row, page = 1) {
    clearTimeout(totalsegTimer);
    const result = await api(`/api/catalog/${row.id}/totalseg?page=${page}`);
    const visits = result.items.flatMap(item => item.visits.length ? item.visits.map(visit => ({patient: item.source_id, ...visit})) : [{patient: item.source_id, date: '', organs: '', lesion: '', quote: ''}]);
    showModal(`${row.name} / TotalSegmentator`, `<p class="small-note">Same pass as OncoRadar: task total for organs in the CT field of view, then lung nodules, liver lesions, or kidney cysts when those organs are present. The local DICOM folder is read in place.</p>
      <p class="small-note">${escape(result.dicom_path || 'No DICOM folder')}</p>
      <div class="row-actions"><button id="totalseg-run" class="primary" ${result.ready && result.installed && result.status !== 'running' ? '' : 'disabled'}>${result.status === 'running' ? 'Running…' : 'TotalSegmentator stats'}</button><button id="totalseg-stop" ${result.status === 'running' ? '' : 'disabled'}>Stop</button></div>
      <p class="small-note" id="totalseg-status">${escape(result.error || result.detail || (!result.ready ? 'The DICOM folder is missing on this machine.' : result.installed ? 'Not started.' : 'TotalSegmentator is not installed or not on PATH.'))}</p>
      <div class="table-scroll"><table><thead><tr><th>Patient</th><th>Visit</th><th>Organs</th><th>Lesion</th></tr></thead><tbody>${visits.map(visit => `<tr><td>${escape(visit.patient)}</td><td>${escape(visit.date || '—')}</td><td title="${escape(visit.quote || '')}">${escape(visit.organs || '—')}</td><td>${escape(visit.lesion || '—')}</td></tr>`).join('') || '<tr><td colspan="4">No indexed patients on this page.</td></tr>'}</tbody></table></div>
      <div class="catalog-pagination"><button id="totalseg-previous" ${page <= 1 ? 'disabled' : ''}>Previous</button><span>${result.total} patients / page ${page}</span><button id="totalseg-next" ${page * 20 >= result.total ? 'disabled' : ''}>Next</button></div>`);
    $('totalseg-run').onclick = action(async () => { await api(`/api/catalog/${row.id}/totalseg`, {}); await showTotalseg(row, page); });
    $('totalseg-stop').onclick = action(async () => { await api(`/api/catalog/${row.id}/totalseg/stop`, {}); await showTotalseg(row, page); });
    $('totalseg-previous').onclick = action(async () => showTotalseg(row, page - 1));
    $('totalseg-next').onclick = action(async () => showTotalseg(row, page + 1));
    if (result.status === 'running') totalsegTimer = setTimeout(() => { if ($('modal').open) action(showTotalseg)(row, page); }, 2000);
  }

  function syncOncoRadar() {
    showModal('Actualiser depuis OncoRadar', `<form id="oncoradar-sync"><label class="form-label">Base OncoRadar<input name="database" required value="C:\\Users\\coren\\MonDrive\\WP05_OncoRadar\\data\\oncoradar.sqlite"></label><p class="small-note">Lecture seule de la base OncoRadar. Copie la fiche, l’accès, la licence et l’usage commercial. Les images et la liste des patients restent dans OncoRadar. Une valeur déjà revue ici n’est pas écrasée.</p><button class="primary">Actualiser</button></form>`);
    $('oncoradar-sync').onsubmit = action(async event => {
      event.preventDefault();
      const result = await api('/api/oncoradar-sync', {database: new FormData(event.target).get('database')});
      $('modal').close();
      await renderDatasets();
      toast(`${result.datasets} fiches lues. ${result.created} ajoutées, ${result.refreshed} mises à jour. Les images restent dans OncoRadar.`);
    });
  }

  function importJson(title, endpoint, cohort = false, onComplete = renderDatasets) {
    showModal(title, `<form id="json-import"><label class="form-label">JSON file<input id="manifest-file" type="file" accept=".json,application/json" required></label>${cohort ? '<label class="form-label"><span><input type="checkbox" required> The manifest uses de-identified patient IDs and contains no patient names.</span></label>' : ''}<p class="small-note">${cohort ? 'One record per imaging series. Required: external_id, patient_id, modality. Optional: study_uid, series_uid, visit, metadata. Refreshing an existing identity preserves its images and masks.' : 'Accepts an array of OncoRadar dataset records, or an object with a records array. Source snapshots are refreshed without replacing curated fields. No images are transferred.'}</p><button class="primary">Import metadata</button></form>`);
    $('json-import').onsubmit = action(async event => {
      event.preventDefault(); const file = $('manifest-file').files[0];
      if (file.size > 4_000_000) throw new Error('Maximum JSON size is 4 MB.');
      const value = JSON.parse(await file.text());
      const data = {records: Array.isArray(value) ? value : value.records};
      if (cohort) data.deidentified = true;
      const result = await api(endpoint, data); $('modal').close(); await onComplete();
      toast(`${result.created} records added, ${result.refreshed} refreshed. Images and annotations were not changed.`);
    });
  }

  async function showCohort(row, projectId = '', page = 1) {
    const result = await api(`/api/catalog/${row.id}/cohort?page=${page}&project_id=${encodeURIComponent(projectId)}`);
    showModal(`${row.name} / cohort`, `<div class="cohort-flow"><label class="form-label">Target project<select id="cohort-project"><option value="">Choose a project</option>${projectOptions()}</select></label><button id="cohort-link" class="primary">Link dataset to project</button></div><p class="small-note">Linking records source provenance. It does not grant data-use permission or download scans. Import one series per cohort record.</p><div class="row-actions"><button id="cohort-import">Import series manifest</button><button id="cohort-template">Download example manifest</button></div>
      <div class="table-scroll"><table><thead><tr><th>Patient / series</th><th>Visit / modality</th><th>Images</th></tr></thead><tbody>${result.items.map(item => `<tr><td><strong>${escape(item.patient_id)}</strong><small>${escape(item.external_id)}</small></td><td>${escape(item.visit || 'Unspecified')} / ${item.modality}</td><td>${item.case_id ? '<span class="status approved">Imported</span>' : `<button data-cohort-upload="${item.id}" ${projectId ? '' : 'disabled'}>Import images</button>`}</td></tr>`).join('')}</tbody></table></div>${result.total ? '' : '<p class="small-note">No series indexed yet. Import a de-identified manifest to prepare the cohort.</p>'}<div class="catalog-pagination"><button id="cohort-previous" ${page <= 1 ? 'disabled' : ''}>Previous</button><span>${result.total} series / page ${page}</span><button id="cohort-next" ${page * 50 >= result.total ? 'disabled' : ''}>Next</button></div>`);
    $('cohort-project').value = projectId;
    $('cohort-project').onchange = action(async event => {const selected = event.target.value; $('modal').close(); await showCohort(row, selected);});
    $('cohort-link').onclick = action(async () => {
      if (!projectId) throw new Error('Choose a target project.');
      await api(`/api/projects/${projectId}/datasets`, {dataset_id: row.id}); toast('Dataset linked to project.');
    });
    $('cohort-import').onclick = () => { $('modal').close(); importJson('Import cohort manifest', `/api/catalog/${row.id}/cohort`, true, () => showCohort(row, projectId)); };
    $('cohort-template').onclick = () => downloadJson('cohort-example.json', {records: [{external_id: 'DEMO-001-baseline-ct', patient_id: 'DEMO-001', modality: 'CT', study_uid: '', series_uid: '', visit: 'baseline', metadata: {description: 'Replace this example with your de-identified series identities'}}]});
    for (const [id, target] of [['cohort-previous', page - 1], ['cohort-next', page + 1]]) $(id).onclick = action(async () => { $('modal').close(); await showCohort(row, projectId, target); });
    document.querySelectorAll('[data-cohort-upload]').forEach(button => button.onclick = action(async () => {
      const item = result.items.find(record => record.id === button.dataset.cohortUpload);
      if (state.data.projects.find(p => p.id === projectId)?.modality !== item.modality) throw new Error('Select a project with the same imaging modality.');
      await api(`/api/projects/${projectId}/datasets`, {dataset_id: row.id});
      state.project = projectId; $('modal').close(); importImages(item);
    }));
  }

  function editProject(project = null) {
    showModal(project ? 'Project guidelines' : 'Create project', `<form id="project-form">${field('Project name', 'name', project?.name, 'required maxlength="120"')}
      <div class="form-grid">${field('Cancer of origin', 'cancer_origin', project?.cancer_origin, 'required maxlength="120" list="cancer-origins"')}<datalist id="cancer-origins">${['Lung', 'Breast', 'Pancreas', 'Liver', 'Colorectal', 'Rectum', 'Brain', 'Melanoma', 'Sarcoma', 'Hodgkin lymphoma', 'Non-Hodgkin lymphoma', 'Renal', 'Prostate', 'Ovarian', 'Head and neck', 'Bladder', 'Gastric'].map(name => `<option value="${name}">`).join('')}</datalist><label class="form-label">Imaging<select name="modality">${options([['CT', 'CT'], ['MR', 'MRI']], project?.modality || 'CT')}</select></label></div>
      ${field('Annotation targets', 'target', project?.target || 'Primary tumor and metastases', 'required maxlength="300"')}${field('Allowed lesion sites (comma-separated)', 'lesion_sites', project?.lesion_sites?.join(', ') || '')}
      <label class="form-label">Annotation guidelines<textarea name="guidelines" rows="8" required minlength="10" maxlength="20000" placeholder="Define inclusion criteria, target lesions and organs, contour boundaries, and completion criteria.">${escape(project?.guidelines || '')}</textarea></label>
      <p class="small-note">Organize projects by cancer of origin. Lesion sites and organ targets belong in the protocol. Each new reading stores its guideline version; existing readings are not silently changed.</p><button class="primary">${project ? 'Save new guideline version' : 'Create project'}</button></form>`);
    $('project-form').onsubmit = action(async event => {
      event.preventDefault(); const data = Object.fromEntries(new FormData(event.target)); data.lesion_sites = split(data.lesion_sites);
      if (project) {data.version = project.version; data.color = project.color;}
      await api(project ? `/api/projects/${project.id}` : '/api/projects', data, project ? 'PUT' : 'POST');
      $('modal').close(); await refresh(); toast(project ? 'Project updated. Existing readings retain their instructions.' : 'Project created. Assign members to grant access.');
    });
  }

  async function manageMembers(project) {
    const members = await api(`/api/projects/${project.id}/members`);
    showModal(`${project.name} / access`, `<p class="small-note">Accounts outside this project cannot open its cases. Administrators have workspace-wide access.</p><div class="membership-list">${members.map(user => `<label><input type="checkbox" data-member="${user.id}" ${user.enabled ? 'checked' : ''} ${user.role === 'admin' ? 'disabled' : ''}><span>${escape(user.name)}<small>${escape(user.role.replaceAll('_', ' '))}</small></span></label>`).join('')}</div>`);
    document.querySelectorAll('[data-member]').forEach(input => input.onchange = action(async () => {
      input.disabled = true;
      try {await api(`/api/projects/${project.id}/members/${input.dataset.member}`, {enabled: input.checked}, 'PUT'); toast('Project access updated.');}
      catch (error) {input.checked = !input.checked; throw error;}
      finally {input.disabled = false;}
    }));
  }

  function downloadJson(name, data) {
    const url = URL.createObjectURL(new Blob([JSON.stringify(data, null, 2)], {type: 'application/json'}));
    const link = document.createElement('a'); link.href = url; link.download = name; link.click();
    setTimeout(() => URL.revokeObjectURL(url), 1000);
  }

  $('content').addEventListener('click', action(async event => {
    const button = event.target.closest('[data-platform-action]'); if (!button) return;
    const command = button.dataset.platformAction;
    const row = catalog.items.find(item => item.id === button.dataset.id);
    const project = state.data.projects.find(item => item.id === button.dataset.id);
    if (command === 'use-dataset') {
      const result = await api(`/api/catalog/${button.dataset.id}/use`, {});
      const missing = result.gaps.length ? result.gaps.join(', ') : 'rien à signaler';
      state.tab = 'cohorts';
      await refresh();
      toast(result.created ? `Cohorte créée. Encore : ${missing}.` : `Cohorte déjà ouverte. Encore : ${missing}.`);
      return;
    }
    if (command === 'dataset-new') return editDataset();
    if (command === 'dataset-edit') return editDataset(row);
    if (command === 'cohort') return showCohort(row);
    if (command === 'catalog-import') return importJson('Import OncoRadar catalog', '/api/catalog-import');
    if (command === 'oncoradar-sync') return syncOncoRadar();
    if (command === 'totalseg') return showTotalseg(row);
    if (command === 'project-new') return editProject();
    if (command === 'project-edit') return editProject(project);
    if (command === 'project-members') return manageMembers(project);
    if (command === 'project-manifest') return downloadJson(`project-${project.id}.json`, await api(`/api/projects/${project.id}/manifest`));
    if (command === 'discover') {await api('/api/catalog-jobs', {registry: button.dataset.registry}); toast('Discovery queued. Only public catalog metadata will be fetched.');}
    if (command === 'previous') catalog.page--;
    if (command === 'next') catalog.page++;
    return renderDatasets();
  }));
  return {renderDatasets};
}
