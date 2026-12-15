import {collectDirectoryEntries, classifyFiles, hiddenPath} from '/import-files.mjs?v=dicom-import-1';
import {PLANE_AXES, zoomTransform, wheelPixels, nextFocus, isTextEditing, UndoQueue, ViewerFullscreen} from '/viewer-controls.mjs?v=fullscreen-1';
import {workflowState, STATUS_LABELS} from '/annotation-workflow.mjs?v=nodules-1';
import {jobNoduleLabel, previewLabel, selectedNodule} from '/nodule-controls.mjs?v=nodules-1';
import {DIAMETER_PRESETS, createEditSettings, normalizeDiameter, strokeSpec, sphereSectionRadius} from '/mask-editing.mjs?v=mask-tools-1';
import {createLongitudinal} from '/assets/longitudinal.mjs?v=organs-20';

const $ = (id) => document.getElementById(id);
const embedded = new URLSearchParams(location.search).get('embedded') === '1';
if (embedded) document.body.classList.add('embedded-viewer');
function clinicalCopy() {
  if (!embedded) return;
  const replace = value => value.replace(/\b[Nn]odules?\b/g, word => word[0] === 'N' ? word.replace('Nodule', 'Lesion') : word.replace('nodule', 'lesion'))
    .replaceAll('Self-selected test identity, not a clinical signature.', 'Authenticated demo account; not a clinical signature.')
    .replaceAll('Local test attribution only.', 'Authenticated revision attribution.')
    .replaceAll('CT + all lesions', 'Image + all lesions')
    .replaceAll('CT image', 'image').replaceAll('CT selected', 'image selected');
  const walker = document.createTreeWalker(document.body, NodeFilter.SHOW_TEXT);
  while (walker.nextNode()) {
    const node = walker.currentNode;
    if (!node.parentElement.closest('script,style,pre') && node.nodeValue.trim()) node.nodeValue = replace(node.nodeValue);
  }
  for (const element of document.querySelectorAll('[title],[aria-label]')) for (const attribute of ['title','aria-label']) {
    if (element.hasAttribute(attribute)) element.setAttribute(attribute, replace(element.getAttribute(attribute)));
  }
}
const state = {page: "cases", cases: [], id: null, meta: null, volume: null, mask: null,
  proposal: null, preview: false, box: null, tool: "crosshair", cross: [0, 0, 0],
  model: null, job: null, busy: false, loading: false, overlay: true, undo: [], importEntries: [],
  window: {width: 1500, level: -600}, epoch: 0, activePlane: "axial", focusedPlane: null,
  editSettings: createEditSettings(), brushHover: null, identity: null,
  selectedNodule: null, jobs: [], runningJobId: null, noduleBoxes: {}, noduleColors: {},
  hiddenNodules: new Set(), displayVersion: 0, organs: null, organColors: {}, organNames: {}, soloOrgan: null, organVisible: true,
  segmentationFile: false, infoVisible: false, infoNotes: null, infoMask: null, infoRegistered: null, infoStudy: null};
let identityId = 'reviewer';
try {identityId = localStorage.getItem('lung-test-identity') || identityId;} catch {}
const views = [...document.querySelectorAll(".viewport")].map((node) => ({
  node, plane: node.dataset.plane, canvas: node.querySelector("canvas"),
  slider: node.querySelector("input"), zoom: 1, pan: [0, 0], transform: null,
  bitmap: document.createElement("canvas"), lesions: document.createElement("canvas"), drag: null,
}));
let toastTimer, pollTimer, renderPending = false;
let pendingPoint = null, pointTimer, pointSave = null, liveStroke = null;
const undoQueue = new UndoQueue(() => !state.busy && !state.loading && !pendingPoint && !views.some((v) => v.drag), undo);

async function api(path, options = {}) {
  const response = await fetch(path, {cache: "no-store", ...options,
    headers: {"X-Annotation-Actor": identityId, ...options.headers}});
  if (!response.ok) {
    let detail = `Request failed (${response.status})`;
    try { const data = await response.json(); detail = typeof data.detail === "string" ? data.detail : JSON.stringify(data.detail); } catch {}
    const error = new Error(detail); error.status = response.status; throw error;
  }
  return response;
}
async function json(path, options) { return (await api(path, options)).json(); }
function post(path, payload) { return json(path, {method: "POST", headers: {"Content-Type": "application/json"}, body: JSON.stringify(payload)}); }
function base(id = state.id) { return `/api/lung/studies/${id}`; }
function notify(message, error = false) {
  clearTimeout(toastTimer); $("toast").textContent = message; $("toast").classList.toggle("error", error);
  $("toast").hidden = false; toastTimer = setTimeout(() => $("toast").hidden = true, error ? 11000 : 4500);
}
function handle(error) { notify(error.message || String(error), true); }
function task(fn) { return (...args) => { Promise.resolve().then(() => fn(...args)).catch(handle); }; }

let fullscreenTarget = document.documentElement;
try {
  // Expand the same-origin workspace too, not only the iframe's existing rectangle.
  if (embedded && window.frameElement?.id === 'viewer') fullscreenTarget = parent.document.documentElement;
} catch { /* A standalone/cross-origin viewer can still request its own fullscreen. */ }
const fullscreen = new ViewerFullscreen(fullscreenTarget, ({active, expanded, pending}) => {
  document.documentElement.classList.toggle('annotation-fullscreen', active);
  const button = $('toggle-fullscreen');
  button.disabled = pending;
  button.classList.toggle('active', active);
  button.setAttribute('aria-pressed', String(active));
  button.querySelector('span').textContent = active ? (expanded ? 'Exit expanded view' : 'Exit full screen') : 'Full screen';
  button.title = active ? 'Return to workspace (Esc or F)' : 'Enter full screen (F)';
  requestRender();
}, () => notify('Browser full screen is unavailable here. Annotation view expanded; press Esc to return.'));
$('toggle-fullscreen').addEventListener('click', () => fullscreen.toggle().catch(handle));
window.addEventListener('pagehide', () => fullscreen.destroy().catch(() => {}));

function showPage(page) {
  if (page !== 'annotate' && fullscreen.active) fullscreen.exit().catch(handle);
  state.page = page;
  document.querySelectorAll(".page").forEach((el) => el.hidden = el.id !== `page-${page}`);
  document.querySelectorAll(".tabs [data-page]").forEach((el) => el.classList.toggle("selected", el.dataset.page === page));
  if (page === "annotate") requestRender();
}
document.querySelectorAll("[data-page]").forEach((el) => el.addEventListener("click", () => {
  showPage(el.dataset.page); if (el.dataset.page === "cases") task(loadCases)();
}));

async function loadCases() {
  state.cases = (await json("/api/worklist")).items;
  $("case-count").textContent = state.cases.length;
  renderCases();
}
function renderCases() {
  const query = $("case-search").value.toLowerCase();
  const filter = $("case-status").value;
  const rows = state.cases.filter((row) => [row.patient_id, row.description, row.accession_number].join(" ").toLowerCase().includes(query)
    && (!filter || row.modality === "CT" && row.annotation_status === filter));
  $("status-summary").replaceChildren();
  for (const [status, label] of Object.entries(STATUS_LABELS)) {
    const badge = document.createElement("span"); badge.className = `status-badge annotation-${status}`;
    badge.textContent = `${label} ${state.cases.filter((row) => row.modality === 'CT' && row.annotation_status === status).length}`;
    $("status-summary").append(badge);
  }
  $("cases-body").replaceChildren();
  $("empty-cases").hidden = state.cases.length > 0;
  $("no-matching-cases").hidden = !state.cases.length || !!rows.length;
  for (const row of rows) {
    const tr = document.createElement("tr");
    const status = row.modality === "CT" ? row.annotation_status || "new" : row.status;
    for (const value of [row.patient_id || row.study_id.slice(0, 8), row.description || row.body_part || "Imaging study", row.modality || "CT", STATUS_LABELS[status] || status.replaceAll("_", " ")]) {
      const td = document.createElement("td"); td.textContent = value; tr.append(td);
    }
    tr.lastChild.className = `annotation-${status}`;
    if (row.annotation_event?.actor) tr.lastChild.title = `${row.annotation_event.actor.name} / ${row.annotation_event.actor.role.replaceAll('_', ' ')}`;
    const td = document.createElement("td"); const button = document.createElement("button");
    button.className = "open-case"; button.textContent = row.modality === "CT" ? "Open case" : "Open PACS";
    button.addEventListener("click", task(() => row.modality === "CT" ? openCase(row.study_id) : location.assign(`/index.html?study_id=${row.study_id}`)));
    td.append(button);
    if (row.modality === "CT" && ["completed", "approved"].includes(status)) {
      const exportButton = document.createElement("button"); exportButton.className = "open-case";
      exportButton.textContent = "Export"; exportButton.addEventListener("click", task(() => openExport(row.study_id)));
      td.append(exportButton);
    }
    tr.append(td); $("cases-body").append(tr);
  }
}
$("case-search").addEventListener("input", renderCases);
$("case-status").addEventListener("change", renderCases);
$("refresh-cases").addEventListener("click", task(loadCases));

async function openCase(id) {
  if (state.busy || state.loading) return notify("Wait for the current edit or load to finish.");
  await flushPendingPoint();
  undoQueue.clear();
  const epoch = ++state.epoch; state.loading = true; clearTimeout(pollTimer);
  state.id = id; state.meta = null; state.segmentationFile = false; state.volume = null; state.mask = null; state.reference = null; state.proposal = null;
  state.preview = false; state.box = null; state.job = null; state.undo = []; state.brushHover = null;
  state.jobs = []; state.runningJobId = null; state.selectedNodule = null;
  state.organs = null; state.organColors = {}; state.organNames = {}; state.soloOrgan = null;
  state.infoVisible = false; state.infoNotes = null; state.infoMask = null; state.infoRegistered = null; state.infoStudy = null;
  const infoButton = $("toggle-info"); if (infoButton) infoButton.classList.remove("active");
  const infoPanel = $("dataset-info"); if (infoPanel) infoPanel.hidden = true;
  const organHold = $("organ-hold"); if (organHold) organHold.hidden = true;
  state.hiddenNodules = new Set(); state.noduleBoxes = {}; renderNodules();
  $("viewer-empty").hidden = false; $("viewer-empty").querySelector("h2").textContent = "Loading CT volume...";
  showPage("annotate"); updateControls();
  try {
    let meta = await json(base());
    const response = await api(`${base()}/volume`);
    const volume = meta.transfer_dtype === 'float32-le' ? new Float32Array(await response.arrayBuffer()) : new Int16Array(await response.arrayBuffer());
    if (epoch !== state.epoch) return;
    if (volume.length !== meta.size_xyz.reduce((a, b) => a * b, 1)) throw new Error("CT transfer size mismatch");
    if (meta.annotation_status === "new") {
      try {await post(`${base()}/open`, {version: meta.version});}
      catch (error) {if (error.status !== 409) throw error;}
      meta = await json(base());
    }
    state.meta = meta; state.volume = volume; state.jobs = meta.jobs; syncSegmentation();
    syncCaseStatus();
    state.cross = meta.size_xyz.map((n) => Math.floor(n / 2));
    await loadMask();
    const row = state.cases.find((item) => item.study_id === id);
    const name = row?.patient_id || id.slice(0, 8);
    $("study-title").textContent = name; $("case-tab").textContent = name;
    $("study-subtitle").textContent = `${meta.size_xyz[2]} slices / ${meta.modality || 'CT'}`;
    if (meta.modality === 'MR') {
      state.window = {width: Math.max(1, meta.display_range[1] - meta.display_range[0]), level: (meta.display_range[0] + meta.display_range[1]) / 2};
    } else if (!row?.description?.includes('lung')) state.window = {width: 400, level: 40};
    $('window-width').value = state.window.width; $('window-level').value = state.window.level;
    $('window-preset').value = meta.modality === 'MR' ? 'custom' : row?.description?.includes('lung') ? 'lung' : 'soft';
    $("geometry-info").textContent = `${meta.size_xyz.join(" x ")} voxels. Spacing: ${meta.spacing_xyz.map((n) => n.toFixed(2)).join(" / ")} mm. Native acquisition grid; oblique acquisitions are not resampled into anatomical MPR.`;
    views.forEach((view) => {view.zoom = 1; view.pan = [0, 0];});
    reconcileNodules();
    const center = activeNodule()?.centroid_xyz;
    if (center) state.cross = center.map(Math.round);
    const head = meta.history.find((rev) => rev.id === meta.revision_id);
    if (head) state.undo = [head.parent_id];
    $("viewer-empty").hidden = true;
    loadOrgans().catch(() => {});
    loadReference().catch(() => {});
    history.replaceState({}, "", `/viewer?study_id=${id}${embedded ? '&embedded=1' : ''}`);
    state.runningJobId = null;
  } catch (error) {
    $("viewer-empty").querySelector("h2").textContent = "Unable to open this CT";
    state.volume = null; throw error;
  } finally { state.loading = false; updateControls(); renderHistory(); requestRender(); }
}

async function loadOrgans() {
  if (!state.id || !state.volume) return;
  state.aiDetected = false;
  state.lesionDice = null;
  renderLesionDice();
  let info;
  try { info = await json(`/api/studies/${state.id}/organ-overlay`); }
  catch (error) { if (error.status === 404) return; throw error; }
  const response = await api(`/api/studies/${state.id}/organ-overlay/voxels`);
  const labels = new Uint16Array(await response.arrayBuffer());
  if (!state.volume || labels.length !== state.volume.length) return;
  state.organs = labels;
  state.organColors = Object.fromEntries(info.legend.map((item) => [item.id, item.color]));
  state.organNames = Object.fromEntries(info.legend.map((item) => [item.id, item.label]));
  state.aiDetected = Boolean(info.ai_detected);
  state.lesionDice = typeof info.dice === "number" ? info.dice : null;
  state.soloOrgan = null;
  state.displayVersion++;
  const chip = $("organ-hold");
  if (chip) {chip.hidden = true; chip.textContent = "";}
  if (state.tool === "crosshair") setTool("crosshair");
  updateTumorMarks();
  updateCompareHint();
  updateOrganBox();
  renderLesionDice();
  requestRender();
}
function renderLesionDice() {
  const node = $("lesion-dice");
  if (!node) return;
  const tumor = (state.meta?.nodules || []).some(isRecordedTumor);
  if (!tumor || typeof state.lesionDice !== "number") { node.hidden = true; node.textContent = ""; return; }
  node.hidden = false;
  node.textContent = `Score Dice ${state.lesionDice.toLocaleString("fr-FR", {minimumFractionDigits: 2, maximumFractionDigits: 2})}`;
}
const ORGAN_BOX_GREEN = "#39FF14";
async function loadReference() {
  state.reference = null;
  if (!state.id || !state.volume || !state.segmentationFile) return;
  let response;
  try { response = await api(`/api/studies/${state.id}/segmentation`); }
  catch (error) { if (error.status === 404) return; throw error; }
  const labels = new Uint8Array(await response.arrayBuffer());
  if (!state.volume || labels.length !== state.volume.length) return;
  state.reference = labels;
  state.displayVersion++;
  updateTumorMarks();
  updateOrganBox();
  requestRender();
}
function updateOrganBox() {
  state.organBoxes = [];
  if (!state.organs || !state.meta) return;
  const [xSize, ySize, zSize] = state.meta.size_xyz;
  const organs = state.organs;
  const reference = state.reference;
  const neighbors = [[1, 0, 0], [-1, 0, 0], [0, 1, 0], [0, -1, 0], [0, 0, 1], [0, 0, -1]];
  const owners = new Map();
  let seen = 0;
  for (let z = 0; z < zSize; z++) {
    for (let y = 0; y < ySize; y++) {
      const row = (z * ySize + y) * xSize;
      for (let x = 0; x < xSize; x++) {
        const index = row + x;
        const aiHere = state.organVisible && organs[index] === 65000;
        const segHere = state.overlay && reference && reference[index] > 0;
        if (!(aiHere || segHere)) continue;
        if ((seen++ % 4) !== 0) continue;
        let owner = organs[index];
        if (!owner || owner === 65000) {
          const around = new Map();
          for (const [dx, dy, dz] of neighbors) {
            const nx = x + dx, ny = y + dy, nz = z + dz;
            if (nx < 0 || ny < 0 || nz < 0 || nx >= xSize || ny >= ySize || nz >= zSize) continue;
            const organ = organs[offset(nx, ny, nz)];
            if (!organ || organ === 65000) continue;
            around.set(organ, (around.get(organ) || 0) + 1);
          }
          owner = 0;
          let best = 0;
          for (const [label, count] of around) if (count > best) { owner = label; best = count; }
        }
        if (owner) owners.set(owner, (owners.get(owner) || 0) + 1);
      }
    }
  }
  state.organBoxes = [...owners.entries()]
    .sort((a, b) => b[1] - a[1])
    .map(([label]) => ({label, name: state.organNames?.[label] || "Organe"}));
}
function isRecordedTumor(nodule) {
  const name = (nodule.name || "").toLowerCase();
  const color = nodule.color || [];
  return name === "tumeur" || name === "tumor" || (color[0] === 220 && color[1] === 38 && color[2] === 38);
}
function lesionKind(nodule) {
  if (!nodule) return "";
  if (nodule.origin === "ai" || nodule.origin === "reference" || nodule.origin === "brush") return nodule.origin;
  const name = (nodule.name || "").trim().toLowerCase();
  if (name === "ai lesion detection") return "ai";
  if (name === "tumeur" || name === "tumor") return "reference";
  return "brush";
}
function brushNodules() {
  return (state.meta?.nodules || []).filter((nodule) => lesionKind(nodule) === "brush");
}
function brushLabelForEdit() {
  const drawn = brushNodules();
  const selected = drawn.find((nodule) => nodule.label === state.selectedNodule);
  if (selected) return selected.label;
  return drawn.length ? drawn[drawn.length - 1].label : null;
}
function updateCompareHint() {
  const hint = $("compare-hint");
  if (!hint) return;
  const hasSegment = state.segmentationFile && (state.meta?.nodules || []).some(isRecordedTumor);
  hint.hidden = !(hasSegment && state.organNames[65000]);
}
function updateTumorMarks() {
  const boxes = views.map((view) => view.node.querySelector(".tumor-marks"));
  if (!state.meta || !state.volume) {boxes.forEach((box) => box && box.replaceChildren()); return;}
  const [xSize, ySize, zSize] = state.meta.size_xyz;
  const sagittal = new Uint8Array(xSize), coronal = new Uint8Array(ySize), axial = new Uint8Array(zSize);
  const organs = state.organs, reference = state.reference;
  for (let z = 0; z < zSize; z++) {
    for (let y = 0; y < ySize; y++) {
      const row = (z * ySize + y) * xSize;
      for (let x = 0; x < xSize; x++) {
        const index = row + x;
        const aiHere = state.organVisible && organs && organs[index] === 65000;
        const segHere = state.overlay && reference && reference[index] > 0;
        if (!(aiHere || segHere)) continue;
        sagittal[x] = 1; coronal[y] = 1; axial[z] = 1;
      }
    }
  }
  const flagsByPlane = {axial, coronal, sagittal};
  views.forEach((view, index) => {
    const box = boxes[index];
    if (!box) return;
    box.replaceChildren();
    const flags = flagsByPlane[view.plane];
    const count = flags.length, max = Math.max(count - 1, 1);
    const paint = (from, to) => {
      const mark = document.createElement("i");
      const span = Math.max((to - from) / max * 100, 100 / count);
      let left = from / max * 100;
      if (left + span > 100) left = 100 - span;
      mark.style.left = `${left}%`;
      mark.style.width = `${span}%`;
      mark.title = from === to ? `Coupe ${from + 1}` : `Coupes ${from + 1}–${to + 1}`;
      box.append(mark);
    };
    let start = -1;
    for (let i = 0; i < count; i++) {
      if (flags[i] && start < 0) start = i;
      else if (!flags[i] && start >= 0) {paint(start, i - 1); start = -1;}
    }
    if (start >= 0) paint(start, count - 1);
  });
}
let organHoldToken = 0, organHoldScreen = null;
function cancelOrganHold() { organHoldToken++; organHoldScreen = null; }
function armOrganHold(view, point, event) {
  cancelOrganHold();
  if (!state.organs || !state.organVisible || state.tool !== "crosshair") return;
  const xyz = point3(view.plane, ...point.map(Math.round));
  const label = state.organs[offset(xyz[0], xyz[1], xyz[2])] || 0;
  const token = ++organHoldToken;
  organHoldScreen = [event.clientX, event.clientY];
  setTimeout(() => {
    if (token !== organHoldToken) return;
    organHoldToken++;
    const next = !label || state.soloOrgan === label ? null : label;
    if (next === state.soloOrgan) return;
    state.soloOrgan = next;
    state.displayVersion++;
    const chip = $("organ-hold");
    const name = state.organNames[state.soloOrgan] || "Organe";
    if (chip) {
      chip.hidden = !state.soloOrgan;
      chip.textContent = state.soloOrgan ? `${name} seul — maintenez 3 s pour réafficher les autres` : "";
    }
    notify(state.soloOrgan ? `${name} seul.` : "Tous les organes sont de nouveau affichés.");
    requestRender();
  }, 3000);
}
async function loadMask() {
  const mask = state.meta.revision_id
    ? new Uint8Array(await (await api(`${base()}/mask?revision_id=${state.meta.revision_id}`)).arrayBuffer())
    : new Uint8Array(state.volume.length);
  if (state.volume && mask.length !== state.volume.length) throw new Error("Mask transfer size mismatch");
  state.mask = mask;
  updateTumorMarks();
  updateCompareHint();
  updateOrganBox();
}
async function reloadDraft() {
  state.meta = await json(base());
  state.jobs = state.meta.jobs;
  syncSegmentation();
  await loadMask(); reconcileNodules(); syncCaseStatus(); renderHistory(); updateControls(); requestRender();
}
function syncCaseStatus() {
  const row = state.cases.find((item) => item.study_id === state.id);
  if (row) {row.annotation_status = state.meta.annotation_status; row.annotation_event = state.meta.review_history[0];}
  renderCases();
}
function validPrompt() {return !!state.box && state.box.box_xyxy[2] > state.box.box_xyxy[0] && state.box.box_xyxy[3] > state.box.box_xyxy[1];}
function workflow() {return workflowState({meta: state.meta, job: state.job, jobs: state.jobs, preview: state.preview,
  hasBox: validPrompt(), modelAvailable: state.model?.available, noduleLabel: state.selectedNodule});}

function activeNodule() {return selectedNodule(state.meta, state.selectedNodule);}
function selectJob() {
  const previousId = state.job?.id;
  state.job = state.jobs.find((job) => jobNoduleLabel(job) === state.selectedNodule) || null;
  if (previousId !== state.job?.id) {state.proposal = null; state.preview = false;}
}
function nodulePrompt() {
  if (state.noduleBoxes[state.selectedNodule]) return state.noduleBoxes[state.selectedNodule];
  const prompt = state.job?.prompt;
  return Array.isArray(prompt?.box_xyxy) ? {plane: prompt.plane || 'axial', frame_index: prompt.frame_index, box_xyxy: [...prompt.box_xyxy]} : null;
}
function reconcileNodules() {
  const previous = state.selectedNodule;
  if (!activeNodule()) state.selectedNodule = state.meta?.nodules[0]?.label ?? null;
  selectJob();
  if (previous !== state.selectedNodule || !state.box) state.box = nodulePrompt();
  state.noduleColors = Object.fromEntries((state.meta?.nodules || []).map((nodule) => [nodule.label, nodule.color]));
  state.displayVersion++; renderNodules(); renderLesionDice();
}
function selectNodule(label, jump = true) {
  if (state.busy || state.loading || pendingPoint || pointSave || views.some((view) => view.drag)) return;
  if (!selectedNodule(state.meta, label)) return;
  if (state.selectedNodule !== null) state.noduleBoxes[state.selectedNodule] = state.box;
  state.selectedNodule = label; state.preview = false; state.proposal = null; state.brushHover = null;
  state.hiddenNodules.delete(label); selectJob(); state.box = nodulePrompt();
  if (jump && activeNodule().centroid_xyz) state.cross = activeNodule().centroid_xyz.map(Math.round);
  state.displayVersion++; renderNodules(); updateControls(); requestRender();
}
function renderNodules() {
  const nodules = state.meta?.nodules || [];
  $("nodule-list").replaceChildren(); $("nodule-select").replaceChildren();
  $("nodule-count").textContent = nodules.length;
  for (const nodule of nodules) {
    const option = document.createElement('option'); option.value = nodule.label; option.textContent = nodule.id;
    $("nodule-select").append(option);
    const row = document.createElement('div'); row.className = 'nodule-row';
    row.classList.toggle('selected', nodule.label === state.selectedNodule);
    row.style.setProperty('--nodule-color', `rgb(${nodule.color.join(',')})`);
    const button = document.createElement('button'); button.dataset.selectNodule = nodule.label;
    button.setAttribute('aria-pressed', nodule.label === state.selectedNodule);
    button.title = `Select and locate ${nodule.id}`;
    const name = document.createElement('strong'); name.textContent = `${nodule.id} / ${nodule.name}`;
    const detail = document.createElement('span'); detail.textContent = nodule.voxel_count ? `${nodule.volume_ml.toFixed(3)} mL` : 'Empty / annotation needed';
    button.append(name, detail); button.addEventListener('click', () => selectNodule(nodule.label));
    const visibility = document.createElement('button'); visibility.className = 'nodule-visibility';
    visibility.dataset.noduleVisibility = nodule.label;
    visibility.textContent = state.hiddenNodules.has(nodule.label) ? 'Show' : 'Hide';
    visibility.setAttribute('aria-label', `${visibility.textContent} ${nodule.id}`);
    visibility.addEventListener('click', () => {
      if (state.hiddenNodules.has(nodule.label)) state.hiddenNodules.delete(nodule.label); else state.hiddenNodules.add(nodule.label);
      state.displayVersion++; renderNodules(); updateControls(); requestRender();
    });
    row.append(button, visibility); $("nodule-list").append(row);
  }
  if (!nodules.length) {const option = document.createElement('option'); option.value = ''; option.textContent = 'None'; $("nodule-select").append(option);}
  const add = document.createElement('option'); add.value = '__new'; add.textContent = 'Add nodule...'; $("nodule-select").append(add);
  $("nodule-select").value = state.selectedNodule ?? '';
  $("nodules-summary").textContent = state.meta ? `${nodules.length} nodule(s) / ${nodules.reduce((sum, nodule) => sum + nodule.volume_ml, 0).toFixed(3)} mL total. Select a row to locate; only the selected nodule is edited.` : 'Select a CT case.';
}
async function addNodule() {
  if ($("add-nodule").disabled) return;
  const result = await mutate(`${base()}/nodules`, {});
  if (result) {selectNodule(result.nodule_label, false); setTool('brush'); notify(`N${result.nodule_label} added. Paint its mask; other lesions are preserved.`);}
}
$("add-nodule").addEventListener('click', task(addNodule));
$("nodule-select").addEventListener('change', task(async () => {
  const value = $("nodule-select").value; $("nodule-select").value = state.selectedNodule ?? '';
  if (value === '__new') await addNodule(); else selectNodule(Number(value));
}));

function axes(plane) { return PLANE_AXES[plane]; }
function selectView(plane) {
  state.activePlane = plane;
  views.forEach((v) => v.node.classList.toggle("selected-view", v.plane === plane));
  for (const [id, label] of [["zoom-in", "Zoom in"], ["zoom-out", "Zoom out"]]) $(id).title = `${label}: ${plane} view`;
}
function focusView(plane) {
  state.brushHover = null;
  state.focusedPlane = plane;
  $("viewports").classList.toggle("single", !!plane);
  views.forEach((v) => v.node.classList.toggle("focused-view", v.plane === plane));
  $("toggle-mpr").classList.toggle("active", !plane);
  $("toggle-mpr").textContent = plane ? "All planes" : "Focus view";
  if (plane) selectView(plane);
  requestRender();
}
function zoomView(view, factor, event) {
  if (!state.volume || view.drag) return;
  state.brushHover = null;
  const rect = view.canvas.getBoundingClientRect();
  const anchor = event ? [event.clientX - rect.left - rect.width / 2, event.clientY - rect.top - rect.height / 2] : [0, 0];
  Object.assign(view, zoomTransform(view.zoom, view.pan, factor, anchor));
  selectView(view.plane); requestRender();
}
function displaySigns(plane) {
  const [a, b] = axes(plane), d = state.meta.direction;
  // Radiological display for standard axis-aligned scans; preserve native voxel indexing.
  return [d[a * 3 + a] < 0 ? -1 : 1, (d[b * 3 + b] < 0 ? -1 : 1) * (plane === "axial" ? 1 : -1)];
}
function offset(x, y, z) { return (z * state.meta.size_xyz[1] + y) * state.meta.size_xyz[0] + x; }
function point3(plane, u, v) { const result = [...state.cross]; const [a, b] = axes(plane); result[a] = u; result[b] = v; return result; }
const longitudinal = createLongitudinal({
  view: $('longitudinal-view'),
  inspector: $('follow-inspector'),
  windowing: () => state.window,
  loadVolume: async (timeId) => {
    const response = await api(`/api/studies/${state.id}/longitudinal/volume?time=${encodeURIComponent(timeId)}`);
    return {volume: new Float32Array(await response.arrayBuffer())};
  },
  loadLabels: async (timeId) => new Uint16Array(await (await api(`/api/studies/${state.id}/longitudinal/labels?time=${encodeURIComponent(timeId)}`)).arrayBuffer()),
  onChange: (active) => {
    document.body.classList.toggle('longitudinal-mode', active);
    if (embedded) parent.postMessage({type: 'oncometra:longitudinal-state', active}, location.origin);
  },
  onError: handle,
  onRenumber: async (lesionId, number) => {
    const path = `/api/studies/${state.id}/longitudinal/number`;
    let bundle;
    try {
      bundle = await post(path, {lesion_id: lesionId, number, swap: false});
    } catch (error) {
      if (error.status !== 409) throw error;
      if (!window.confirm(error.message)) return null;
      bundle = await post(path, {lesion_id: lesionId, number, swap: true});
    }
    const change = bundle.renumber;
    if (change?.swapped) notify(`N${change.from} et N${change.to} ont été échangés pour toutes les dates.`);
    else if (change) notify(`N${change.from} est devenu N${change.to} pour toutes les dates.`);
    return bundle;
  },
});
function requestRender() {
  if (renderPending) return;
  renderPending = true;
  requestAnimationFrame(() => {
    renderPending = false;
    if (state.page !== 'annotate') return;
    if (longitudinal.active()) longitudinal.redraw();
    else views.forEach(renderView);
  });
}
function orientation(axis, sign) {
  const d = state.meta.direction;
  const vector = [d[axis], d[3 + axis], d[6 + axis]].map((v) => v * sign);
  return vector.map((v, i) => ({v, i})).filter(({v}) => Math.abs(v) > .2).sort((a, b) => Math.abs(b.v) - Math.abs(a.v))
    .map(({v, i}) => (v >= 0 ? ["L", "P", "S"] : ["R", "A", "I"])[i]).join("");
}
function renderView(view) {
  const rect = view.canvas.getBoundingClientRect();
  if (!rect.width || !rect.height) return;
  const dpr = Math.min(devicePixelRatio || 1, 2);
  view.canvas.width = Math.round(rect.width * dpr); view.canvas.height = Math.round(rect.height * dpr);
  const ctx = view.canvas.getContext("2d"); ctx.scale(dpr, dpr);
  ctx.fillStyle = "#050809"; ctx.fillRect(0, 0, rect.width, rect.height);
  if (!state.volume || !state.meta) return;
  const [a, b, normal] = axes(view.plane);
  const width = state.meta.size_xyz[a], height = state.meta.size_xyz[b];
  const [signX, signY] = displaySigns(view.plane);
  const displayX = (u) => signX < 0 ? width - 1 - u : u;
  const displayY = (v) => signY < 0 ? height - 1 - v : v;
  const slice = state.cross[normal];
  view.slider.max = state.meta.size_xyz[normal] - 1; view.slider.value = slice;
  const source = view.bitmap;
  const tumorRed = [220, 0, 0];
  const aiCyan = [0, 188, 255];
  const opacityControl = $("overlay-opacity");
  if (opacityControl && opacityControl.dataset.lesionsOpaque !== "1") {
    opacityControl.max = "1";
    opacityControl.value = "1";
    opacityControl.dataset.lesionsOpaque = "1";
  }
  const opacity = state.overlay ? Number(opacityControl.value) : 0;
  const low = state.window.level - state.window.width / 2;
  const boxes = state.organBoxes || [];
  const outlineKey = boxes.map((item) => item.label).join(",");
  const overlay = state.preview ? state.proposal : state.mask;
  const targetLabel = state.preview ? jobNoduleLabel(state.job) : null;
  const maskColors = {...state.noduleColors, 256: [255, 102, 94], 257: [245, 186, 85]};
  const aiLabels = new Set((state.meta.nodules || []).filter((nodule) => lesionKind(nodule) === "ai").map((nodule) => nodule.label));
  const aiHidden = [...aiLabels].some((label) => state.hiddenNodules.has(label));
  const rasterKey = [state.volume, state.mask, overlay, opacity, low, state.window.width, slice,
    state.preview, targetLabel, state.displayVersion, signX, signY,
    state.organs, state.soloOrgan, state.organVisible, state.segmentationFile, state.reference, outlineKey,
    state.infoVisible, state.infoMask, state.infoRegistered];
  // Zoom, pan and crosshair changes reuse the raster instead of windowing every voxel again.
  if (!view.rasterKey || rasterKey.some((value, i) => value !== view.rasterKey[i])) {
    source.width = width; source.height = height;
    const lesions = view.lesions;
    lesions.width = width; lesions.height = height;
    const bctx = source.getContext("2d"); const pixels = bctx.createImageData(width, height);
    const lctx = lesions.getContext("2d"); const lesionPixels = lctx.createImageData(width, height);
    const outlines = new Map(boxes.map((item) => [item.label, {name: item.name, points: []}]));
    const volumeSize = state.meta.size_xyz;
    for (let v = 0; v < height; v++) for (let u = 0; u < width; u++) {
      let x, y, z; const nativeU = displayX(u), nativeV = displayY(v);
      if (normal === 2) {x = nativeU; y = nativeV; z = slice;} else if (normal === 1) {x = nativeU; y = slice; z = nativeV;} else {x = slice; y = nativeU; z = nativeV;}
      const index = offset(x, y, z), p = (v * width + u) * 4;
      let value = Math.max(0, Math.min(255, (state.volume[index] - low) * 255 / state.window.width));
      if (state.infoVisible && state.infoRegistered) value = value * .72 + state.infoRegistered[index] * .28;
      const label = previewLabel(state.mask?.[index] || 0, state.preview && overlay?.[index], targetLabel);
      const showMask = Boolean(label) && !aiLabels.has(label) && !state.hiddenNodules.has(label) && opacity > 0;
      const maskColor = maskColors[label] || [104, 237, 182];
      const organ = state.organs ? state.organs[index] : 0;
      const infoLabel = state.infoVisible && state.infoMask ? state.infoMask[index] : 0;
      const organIsTumor = organ === 65000;
      const showOrgan = state.organVisible && organ && !organIsTumor && (!state.soloOrgan || organ === state.soloOrgan);
      const showAi = state.organVisible && organIsTumor && !aiHidden && (!state.soloOrgan || state.soloOrgan === 65000);
      const showSeg = Boolean(state.overlay && state.reference && state.reference[index] > 0 && opacity > 0);
      let lesionColor = null;
      if (showMask) lesionColor = maskColor;
      else if (showAi && showSeg) lesionColor = aiCyan.map((channel, i) => Math.round((channel + tumorRed[i]) / 2));
      else if (showAi) lesionColor = aiCyan;
      else if (showSeg) lesionColor = tumorRed;
      let red = value, green = value, blue = value;
      const organColor = showOrgan && !organIsTumor ? state.organColors[organ] : null;
      const organAlpha = organColor ? (state.soloOrgan ? .62 : .42) : 0;
      if (organAlpha) {
        red = value * (1 - organAlpha) + organColor[0] * organAlpha;
        green = value * (1 - organAlpha) + organColor[1] * organAlpha;
        blue = value * (1 - organAlpha) + organColor[2] * organAlpha;
      }
      if (infoLabel === 3) {
        const lung = [90, 160, 190];
        red = red * .65 + lung[0] * .35;
        green = green * .65 + lung[1] * .35;
        blue = blue * .65 + lung[2] * .35;
      }
      pixels.data[p] = red; pixels.data[p + 1] = green; pixels.data[p + 2] = blue;
      pixels.data[p + 3] = 255;
      if (infoLabel === 1) lesionColor = [245, 176, 66];
      else if (infoLabel === 2) lesionColor = [168, 120, 230];
      if (lesionColor) {
        const infoPoint = infoLabel === 1 || infoLabel === 2;
        const cover = infoPoint ? 1 : (showMask || (showSeg && !showAi) ? opacity : 1);
        lesionPixels.data[p] = lesionColor[0];
        lesionPixels.data[p + 1] = lesionColor[1];
        lesionPixels.data[p + 2] = lesionColor[2];
        lesionPixels.data[p + 3] = Math.round(cover * 255);
      }
      const marked = outlines.get(organ);
      if (marked) {
        let edge = false;
        for (const [da, db] of [[1, 0], [-1, 0], [0, 1], [0, -1]]) {
          let nx = x, ny = y, nz = z;
          if (a === 0) nx += da; else if (a === 1) ny += da; else nz += da;
          if (b === 0) nx += db; else if (b === 1) ny += db; else nz += db;
          const outside = nx < 0 || ny < 0 || nz < 0 || nx >= volumeSize[0] || ny >= volumeSize[1] || nz >= volumeSize[2];
          const neighbor = outside ? 0 : state.organs[offset(nx, ny, nz)];
          if (outside || (neighbor !== organ && neighbor !== 65000)) { edge = true; break; }
        }
        if (edge) marked.points.push(u, v);
      }
    }
    bctx.putImageData(pixels, 0, 0);
    lctx.putImageData(lesionPixels, 0, 0);
    view.organOutlines = [...outlines.values()];
    view.rasterKey = rasterKey;
  }
  const sx = state.meta.spacing_xyz[a], sy = state.meta.spacing_xyz[b];
  const scale = Math.max(.01, Math.min((rect.width - 36) / (width * sx), (rect.height - 90) / (height * sy))) * view.zoom;
  const dw = width * sx * scale, dh = height * sy * scale;
  const left = (rect.width - dw) / 2 + view.pan[0], top = (rect.height - dh) / 2 + view.pan[1];
  view.transform = {left, top, px: dw / width, py: dh / height, width, height, signX, signY};
  ctx.imageSmoothingEnabled = true; ctx.drawImage(source, left, top, dw, dh);
  ctx.imageSmoothingEnabled = false; ctx.drawImage(view.lesions, left, top, dw, dh);
  const cx = left + (displayX(state.cross[a]) + .5) * dw / width, cy = top + (displayY(state.cross[b]) + .5) * dh / height;
  ctx.save(); ctx.beginPath(); ctx.rect(left, top, dw, dh); ctx.clip();
  const drawn = (view.organOutlines || []).filter((item) => item.points.length);
  if (drawn.length && state.organVisible) {
    const px = dw / width, py = dh / height;
    const axial = view.plane === "axial";
    const radius = axial ? Math.max(px, py) * 2.4 : Math.max(1.15, Math.min(px, py) * 0.95);
    ctx.save();
    ctx.globalAlpha = 1;
    ctx.fillStyle = ORGAN_BOX_GREEN;
    ctx.strokeStyle = ORGAN_BOX_GREEN;
    ctx.lineWidth = radius * 2;
    ctx.lineCap = "round";
    ctx.lineJoin = "round";
    ctx.font = "700 12px sans-serif";
    ctx.textAlign = "left";
    for (const item of drawn) {
      const seen = new Set();
      let labelU = item.points[0], labelV = item.points[1];
      for (let i = 0; i < item.points.length; i += 2) {
        const u = item.points[i], v = item.points[i + 1];
        seen.add(`${u},${v}`);
        if (v < labelV) { labelU = u; labelV = v; }
      }
      ctx.beginPath();
      for (let i = 0; i < item.points.length; i += 2) {
        const u = item.points[i], v = item.points[i + 1];
        const x = left + (u + .5) * px, y = top + (v + .5) * py;
        if (!axial) {
          for (const [du, dv] of [[1, 0], [0, 1]]) {
            if (!seen.has(`${u + du},${v + dv}`)) continue;
            ctx.moveTo(x, y);
            ctx.lineTo(left + (u + du + .5) * px, top + (v + dv + .5) * py);
          }
        }
        ctx.moveTo(x + radius, y);
        ctx.arc(x, y, radius, 0, Math.PI * 2);
      }
      if (axial) ctx.fill();
      else { ctx.stroke(); ctx.fill(); }
      ctx.fillText(item.name, left + (labelU + .5) * px + radius + 4, top + (labelV + .5) * py);
    }
    ctx.restore();
    ctx.imageSmoothingEnabled = false;
    ctx.drawImage(view.lesions, left, top, dw, dh);
  }
  if (state.infoVisible && state.infoNotes?.points) {
    ctx.font = "700 13px sans-serif";
    ctx.textAlign = "left";
    for (const point of state.infoNotes.points) {
      if (!point.ijk) continue;
      const distance = Math.abs(slice - point.ijk[normal]) * state.meta.spacing_xyz[normal];
      if (distance > 4) continue;
      const u = displayX(point.ijk[a]);
      const v = displayY(point.ijk[b]);
      ctx.fillStyle = point.color || "#f5b042";
      ctx.fillText(String(point.number), left + (u + .5) * dw / width + 8, top + (v + .5) * dh / height - 6);
    }
  }
  ctx.strokeStyle = "#77bbd57a"; ctx.lineWidth = .7; ctx.beginPath();
  ctx.moveTo(cx, top); ctx.lineTo(cx, cy - 9); ctx.moveTo(cx, cy + 9); ctx.lineTo(cx, top + dh);
  ctx.moveTo(left, cy); ctx.lineTo(cx - 9, cy); ctx.moveTo(cx + 9, cy); ctx.lineTo(left + dw, cy); ctx.stroke();
  if (state.box && view.plane === (state.box.plane || "axial") && state.box.frame_index === slice) {
    const [x0, y0, x1, y1] = state.box.box_xyxy;
    ctx.strokeStyle = "#f0be63"; ctx.lineWidth = 1.3; ctx.setLineDash([5, 4]);
    ctx.strokeRect(left + (displayX(x0) + .5) * dw / width, top + (displayY(y0) + .5) * dh / height, (x1 - x0) * dw / width * signX, (y1 - y0) * dh / height * signY);
    ctx.setLineDash([]);
  }
  const strokePreview = view.drag?.points ? view.drag : liveStroke?.plane === view.plane ? liveStroke : pendingPoint?.view === view ? pendingPoint.drag : null;
  if (strokePreview?.points && strokePreview.spec) {
    const spacing = state.meta.spacing_xyz;
    const distance = (slice - strokePreview.slice) * spacing[normal];
    const samePlane = strokePreview.plane === view.plane && slice === strokePreview.slice;
    const radiusMm = strokePreview.spec.spherical
      ? sphereSectionRadius(strokePreview.spec.radius_mm, distance)
      : samePlane ? strokePreview.spec.radius_mm : null;
    if (radiusMm) {
      const nodule = (state.meta.nodules || []).find((item) => item.label === strokePreview.noduleLabel);
      const color = strokePreview.tool === "erase" ? [244, 135, 118] : nodule && isRecordedTumor(nodule) ? tumorRed : (nodule?.color || [104, 237, 182]);
      ctx.fillStyle = strokePreview.tool === "erase" ? "rgba(244,135,118,.45)" : `rgb(${color.join(",")})`;
      const radiusPx = radiusMm * scale;
      for (const [u, v] of strokePreview.points) {
        ctx.beginPath();
        ctx.arc(left + (displayX(u) + .5) * dw / width, top + (displayY(v) + .5) * dh / height, radiusPx, 0, Math.PI * 2);
        ctx.fill();
      }
    }
  }
  if (state.brushHover && isEditTool() && !state.preview && !state.meta.confirmation && !state.busy) {
    const spec = views.find((v) => v.drag?.points)?.drag.spec || strokeSpec(state.tool, state.editSettings);
    const center = state.brushHover.center;
    const distance = (slice - center[normal]) * state.meta.spacing_xyz[normal];
    const radius = spec.spherical ? sphereSectionRadius(spec.radius_mm, distance) :
      state.brushHover.plane === view.plane && distance === 0 ? spec.radius_mm : null;
    if (radius !== null && radius > 0) {
      const x = left + (displayX(center[a]) + .5) * dw / width;
      const y = top + (displayY(center[b]) + .5) * dh / height;
      ctx.strokeStyle = spec.erase ? "#ff9d8c" : `rgb(${(activeNodule()?.color || [104, 237, 182]).join(',')})`; ctx.lineWidth = 1.2;
      ctx.setLineDash(spec.spherical ? [4, 3] : []);
      ctx.beginPath(); ctx.arc(x, y, radius * scale, 0, Math.PI * 2); ctx.stroke(); ctx.setLineDash([]);
      if (state.brushHover.plane === view.plane) {
        ctx.fillStyle = ctx.strokeStyle; ctx.font = "10px monospace";
        ctx.fillText(`${spec.spherical ? "Sphere" : "Circle"} ${spec.radius_mm * 2} mm`, x + radius * scale + 6, y - 6);
      }
    }
  }
  ctx.restore();
  const scaleMm = dw / scale > 100 ? 50 : 10;
  ctx.strokeStyle = "#819294"; ctx.lineWidth = 1; ctx.beginPath(); ctx.moveTo(rect.width - 22 - scaleMm * scale, rect.height - 55); ctx.lineTo(rect.width - 22, rect.height - 55); ctx.stroke();
  ctx.font = "9px monospace"; ctx.fillStyle = "#90a0a1"; ctx.textAlign = "right"; ctx.fillText(`${scaleMm} mm`, rect.width - 22, rect.height - 61);
  view.node.querySelector(".plane-position").textContent = `${slice + 1} / ${state.meta.size_xyz[normal]}`;
  view.node.querySelector(".view-info").textContent = `${width} x ${height}   ${sx.toFixed(2)} x ${sy.toFixed(2)} mm   ${Math.round(view.zoom * 100)}%`;
  for (const [pos, axis, sign] of [["left", a, -signX], ["right", a, signX], ["top", b, -signY], ["bottom", b, signY]]) view.node.querySelector(`.orient.${pos}`).textContent = orientation(axis, sign);
}
function pixel(view, event, clamp = false) {
  if (!view.transform) return null;
  const rect = view.canvas.getBoundingClientRect(), t = view.transform;
  let u = (event.clientX - rect.left - t.left) / t.px - .5, v = (event.clientY - rect.top - t.top) / t.py - .5;
  if (!clamp && (u < -.5 || v < -.5 || u >= t.width - .5 || v >= t.height - .5)) return null;
  u = Math.max(0, Math.min(t.width - 1, u)); v = Math.max(0, Math.min(t.height - 1, v));
  return [t.signX < 0 ? t.width - 1 - u : u, t.signY < 0 ? t.height - 1 - v : v];
}
function setTool(tool) {
  if (state.meta?.confirmation && ["box", "brush", "erase"].includes(tool)) return notify("Reopen the completed or approved case before editing.");
  if (tool === "box" && lesionKind(activeNodule()) !== "brush") return notify("Sélectionnez une lésion dessinée au pinceau.");
  if (tool === "erase" && brushLabelForEdit() == null) return notify("Il n'y a pas de lésion dessinée à effacer.");
  const shown = tool === "brush" || tool === "erase" ? brushLabelForEdit() : state.selectedNodule;
  if (shown != null && state.hiddenNodules.delete(shown)) {state.displayVersion++; renderNodules();}
  state.tool = tool; state.brushHover = null;
  document.querySelectorAll("[data-tool]").forEach((el) => {el.classList.toggle("active", el.dataset.tool === tool); el.setAttribute("aria-pressed", el.dataset.tool === tool);});
  views.forEach((view) => view.canvas.style.cursor = tool === "pan" ? "grab" : tool === "zoom" ? "zoom-in" : "crosshair");
  $("interaction-hint").textContent = {brush: "Paint: add voxels | Pinch: zoom | Cmd/Ctrl+Z: undo", erase: "Paint: remove voxels | Pinch: zoom | Cmd/Ctrl+Z: undo", pan: "Drag: pan | Pinch: zoom | Double-click: focus/restore", zoom: "Drag up/down or scroll: zoom | +/-: zoom selected view | Fit: reset", crosshair: state.organs ? "Maintenez 3 s sur un organe pour ne garder que sa couleur." : "Double-click: focus/restore | Pinch: zoom | Scroll: slice | Cmd/Ctrl+Z: undo"}[tool];
  updateControls(); requestRender();
}
function isEditTool() {return ["brush", "erase"].includes(state.tool);}
function updateEditControls(ready) {
  $("edit-options").hidden = !isEditTool();
  if (!isEditTool()) return;
  const selected = state.editSettings[state.tool];
  $("edit-options").classList.toggle("erasing", state.tool === "erase");
  $("edit-tool-name").textContent = state.tool === "erase" ? "Erase" : "Brush";
  $("edit-diameter").value = selected.diameter; $("edit-size-slider").value = selected.diameter;
  $("edit-scope").textContent = state.preview ? "Accept the preview before editing" : selected.shape === "sphere" ? "3D: affects adjacent slices" : "2D: current slice only";
  for (const button of document.querySelectorAll("[data-edit-shape]")) {
    const active = button.dataset.editShape === selected.shape;
    button.classList.toggle("active", active); button.setAttribute("aria-pressed", active);
  }
  for (const button of document.querySelectorAll("[data-edit-diameter]")) {
    const active = Number(button.dataset.editDiameter) === selected.diameter;
    button.classList.toggle("active", active); button.setAttribute("aria-pressed", active);
  }
  for (const el of $("edit-options").querySelectorAll("button,input")) el.disabled = !ready || !!state.meta?.confirmation || !activeNodule();
}
function changeEditSetting(key, value) {
  if (!isEditTool() || !state.volume || state.busy || state.loading || pendingPoint || pointSave || views.some((v) => v.drag) || state.meta?.confirmation) return;
  state.editSettings[state.tool][key] = value;
  updateControls(); requestRender();
}
for (const diameter of DIAMETER_PRESETS) {
  const button = document.createElement("button"); button.textContent = diameter;
  button.dataset.editDiameter = diameter; button.setAttribute("aria-label", `${diameter} mm diameter`);
  button.addEventListener("click", () => changeEditSetting("diameter", diameter)); $("size-presets").append(button);
}
for (const button of document.querySelectorAll("[data-edit-shape]")) button.addEventListener("click", () => changeEditSetting("shape", button.dataset.editShape));
$("edit-size-slider").addEventListener("input", () => changeEditSetting("diameter", normalizeDiameter($("edit-size-slider").value)));
$("edit-diameter").addEventListener("change", () => changeEditSetting("diameter", normalizeDiameter($("edit-diameter").value)));
document.querySelectorAll("[data-tool]").forEach((el) => el.addEventListener("click", () => setTool(el.dataset.tool)));
for (const view of views) {
  view.node.addEventListener("dblclick", (event) => {
    if (event.target.closest("input") || state.loading || state.busy) return;
    event.preventDefault(); cancelPendingPoint();
    focusView(nextFocus(state.focusedPlane, view.plane));
  });
  view.node.addEventListener("pointerdown", () => selectView(view.plane));
  view.slider.addEventListener("input", () => { if (!state.meta || state.busy || view.drag || pendingPoint) return; state.brushHover = null; selectView(view.plane); state.cross[axes(view.plane)[2]] = Number(view.slider.value); requestRender(); });
  view.canvas.addEventListener("wheel", (event) => {
    event.preventDefault(); if (!state.meta || state.busy || view.drag || pendingPoint || view.gestureScale) return;
    state.brushHover = null;
    selectView(view.plane);
    const delta = wheelPixels(event, view.canvas.clientHeight);
    if (event.ctrlKey || event.metaKey || event.shiftKey || state.tool === "zoom") zoomView(view, Math.exp(-Math.max(-100, Math.min(100, delta)) * .01), event);
    else {
      if (!view.wheelTime || event.timeStamp - view.wheelTime > 160 || Math.sign(delta) !== Math.sign(view.wheelRemainder)) view.wheelRemainder = 0;
      view.wheelTime = event.timeStamp; view.wheelRemainder += delta;
      const steps = Math.trunc(view.wheelRemainder / 24);
      view.wheelRemainder -= steps * 24;
      const axis = axes(view.plane)[2]; state.cross[axis] = Math.max(0, Math.min(state.meta.size_xyz[axis] - 1, state.cross[axis] + steps));
    }
    requestRender();
  }, {passive: false});
  view.canvas.addEventListener("gesturestart", (event) => {event.preventDefault(); view.gestureScale = 1;}, {passive: false});
  view.canvas.addEventListener("gesturechange", (event) => {
    event.preventDefault();
    if (view.gestureScale && event.scale > 0) zoomView(view, event.scale / view.gestureScale, event);
    view.gestureScale = event.scale;
  }, {passive: false});
  view.canvas.addEventListener("gestureend", (event) => {event.preventDefault(); view.gestureScale = null;}, {passive: false});
  view.canvas.addEventListener("pointerdown", (event) => {
    if (event.button !== 0) return;
    const previousClick = view.lastClick;
    view.lastClick = {time: event.timeStamp, x: event.clientX, y: event.clientY};
    // PointerEvent.detail is zero in some browsers; identify the second click before a dot can be saved.
    if (event.detail >= 2 || (previousClick && event.timeStamp - previousClick.time < 600 &&
      Math.hypot(event.clientX - previousClick.x, event.clientY - previousClick.y) < 5)) {cancelPendingPoint(); cancelOrganHold(); return;}
    if (!state.volume || state.busy || state.loading || event.button !== 0) return;
    if (state.meta?.confirmation && ["box", "brush", "erase"].includes(state.tool)) return notify("Reopen the case before editing.");
    if (state.tool === "box" && lesionKind(activeNodule()) !== "brush") return notify("Sélectionnez une lésion dessinée au pinceau.");
    if (state.tool === "erase" && brushLabelForEdit() == null) return notify("Il n'y a pas de lésion dessinée à effacer.");
    let noduleLabel = state.selectedNodule;
    if (state.tool === "brush" || state.tool === "erase") {
      noduleLabel = brushLabelForEdit();
      if (noduleLabel != null && noduleLabel !== state.selectedNodule) {
        state.selectedNodule = noduleLabel;
        selectNodule(noduleLabel, false);
      }
    }
    if (pendingPoint) task(flushPendingPoint)();
    const point = pixel(view, event, ["pan", "zoom"].includes(state.tool)); if (!point) return;
    if (["brush", "erase"].includes(state.tool) && state.preview) return notify("Choose Use result & edit before painting, or Undo to return to your saved mask.");
    if (noduleLabel != null && state.hiddenNodules.delete(noduleLabel)) {state.displayVersion++; renderNodules();}
    view.canvas.setPointerCapture(event.pointerId);
    view.drag = {start: point, screen: [event.clientX, event.clientY], pan: [...view.pan], zoom: view.zoom, tool: state.tool,
      plane: view.plane, noduleLabel, previousBox: state.box, slice: state.cross[axes(view.plane)[2]]};
    if (isEditTool()) {view.drag.points = [point]; view.drag.spec = strokeSpec(state.tool, state.editSettings); state.brushHover = {plane: view.plane, center: point3(view.plane, ...point)};}
    if (state.tool === "crosshair") {state.cross = point3(view.plane, ...point.map(Math.round)); armOrganHold(view, point, event);}
    if (state.tool === "box") state.box = {plane: view.plane, frame_index: view.drag.slice, box_xyxy: [...point, ...point]};
    requestRender(); updateControls();
  });
  view.canvas.addEventListener("pointermove", (event) => {
    if (organHoldScreen && Math.hypot(event.clientX - organHoldScreen[0], event.clientY - organHoldScreen[1]) > 4) cancelOrganHold();
    if (state.volume && isEditTool() && !state.preview && !state.meta?.confirmation && !state.busy) {
      const hover = pixel(view, event);
      state.brushHover = hover ? {plane: view.plane, center: point3(view.plane, ...hover)} : null;
      requestRender();
    }
    if (!view.drag) return;
    const point = pixel(view, event, true), drag = view.drag;
    if (drag.tool === "pan") view.pan = drag.pan.map((v, i) => v + [event.clientX, event.clientY][i] - drag.screen[i]);
    if (drag.tool === "zoom") Object.assign(view, zoomTransform(drag.zoom, drag.pan, Math.exp((drag.screen[1] - event.clientY) * .01)));
    if (drag.tool === "crosshair") state.cross = point3(view.plane, ...point.map(Math.round));
    if (drag.tool === "box") state.box.box_xyxy = [Math.min(drag.start[0], point[0]), Math.min(drag.start[1], point[1]), Math.max(drag.start[0], point[0]), Math.max(drag.start[1], point[1])];
    if (drag.points && drag.points.length < 500) {
      const last = drag.points.at(-1);
      if (Math.hypot(point[0] - last[0], point[1] - last[1]) >= .4) drag.points.push(point);
    }
    requestRender();
  });
  view.canvas.addEventListener("pointerup", task(async (event) => {
    cancelOrganHold();
    const drag = view.drag; if (!drag) return;
    if (view.canvas.hasPointerCapture(event.pointerId)) view.canvas.releasePointerCapture(event.pointerId);
    view.drag = null;
    if (Math.hypot(event.clientX - drag.screen[0], event.clientY - drag.screen[1]) >= 3) view.lastClick = null;
    if (drag.tool === "box" && Math.hypot(event.clientX - drag.screen[0], event.clientY - drag.screen[1]) < 3) state.box = drag.previousBox;
    if (drag.points) {
      const payload = {plane: view.plane, slice_index: drag.slice, points: drag.points,
        nodule_label: drag.noduleLabel, ...drag.spec};
      if (drag.points.length === 1) {
        pendingPoint = {view, drag, payload, url: `${base()}/strokes`};
        // Defer point-only edits so a double-click focuses the view without painting a dot.
        pointTimer = setTimeout(task(flushPendingPoint), 600);
      } else {
        liveStroke = drag;
        requestRender();
        try {await pointSave; await paintDrawnStroke(payload, drag);} finally {liveStroke = null; requestRender();}
      }
    }
    if (drag.tool === 'crosshair') {
      const label = state.mask[offset(...state.cross)];
      if (label && label !== state.selectedNodule && !state.hiddenNodules.has(label)) selectNodule(label, false);
    }
    updateControls(); requestRender();
    task(() => undoQueue.drain())();
  }));
  view.canvas.addEventListener("pointercancel", () => {view.drag = null; state.brushHover = null; updateControls(); requestRender();});
  view.canvas.addEventListener("pointerleave", () => {state.brushHover = null; requestRender();});
  new ResizeObserver(requestRender).observe(view.canvas);
}

function cancelPendingPoint() {clearTimeout(pointTimer); pendingPoint = null; updateControls(); requestRender();}
async function paintDrawnStroke(payload, preview) {
  let body = payload;
  if (body.nodule_label == null) {
    const created = await mutate(`${base()}/nodules`, {});
    if (!created?.nodule_label) return false;
    body = {...payload, nodule_label: created.nodule_label};
    state.selectedNodule = created.nodule_label;
    reconcileNodules();
    notify(`N${created.nodule_label} ajoutée. Le trait est enregistré sur cette lésion.`);
  }
  if (preview) {liveStroke = preview; requestRender();}
  return mutate(`${base()}/strokes`, body);
}
async function flushPendingPoint() {
  if (!pendingPoint) return pointSave;
  const edit = pendingPoint; cancelPendingPoint();
  const previous = pointSave;
  const save = (async () => {await previous; await paintDrawnStroke(edit.payload);})();
  pointSave = save;
  try {await save;} finally {if (pointSave === save) pointSave = null; updateControls(); task(() => undoQueue.drain())();}
}

async function mutate(url, payload, recordUndo = true) {
  if (state.busy || !state.meta) return false;
  state.busy = true; updateControls(); const previous = state.meta.revision_id;
  try {
    const beforeCount = (state.meta.nodules || []).find((nodule) => nodule.label === payload.nodule_label)?.voxel_count;
    const result = await post(url, {version: state.meta.version, ...payload});
    if (recordUndo) state.undo.push(previous);
    state.preview = false; await reloadDraft();
    const afterCount = (result.nodules || []).find((nodule) => nodule.label === payload.nodule_label)?.voxel_count;
    if (payload.points && !payload.erase && beforeCount != null && afterCount === beforeCount) {
      notify("Ce trait est déjà sur la lésion. Il ne modifie pas le masque.");
    }
    if (result.protected_other_nodules) notify(`Other nodules were protected. The stroke only changed N${payload.nodule_label}.`);
    return result;
  } catch (error) {
    if (error.status === 409) {state.undo = []; await reloadDraft();}
    throw error;
  } finally {state.busy = false; updateControls(); requestRender(); task(() => undoQueue.drain())();}
}
async function undo() {
  if (state.busy) return;
  if (state.meta?.confirmation) {
    if (!workflow().canUndoReview) return notify("Only a reviewer can undo approval.");
    await changeReview(workflow().approved ? "undo-approval" : "reopen"); return;
  }
  if (state.preview) {state.preview = false; updateControls(); requestRender(); notify("Preview closed. The saved mask is unchanged."); return;}
  if (!state.undo.length) return;
  const target = state.undo.at(-1);
  const label = state.meta.history.find((revision) => revision.id === state.meta.revision_id)?.details.nodule_label;
  await mutate(target ? `${base()}/restore/${target}` : `${base()}/restore-initial`, {}, false);
  if (label && selectedNodule(state.meta, label)) selectNodule(label, true);
  state.undo.pop(); updateControls();
}
function requestUndo() {
  if (pendingPoint) {cancelPendingPoint(); updateControls(); return undoQueue.drain();}
  return undoQueue.request();
}
$("undo").addEventListener("click", task(requestUndo));
$("workflow-undo").addEventListener("click", task(requestUndo));

function updateControls() {
  const ready = !!state.volume && !state.busy && !state.loading && !pendingPoint && !pointSave && !views.some((v) => v.drag);
  const flow = workflow(), {confirmed} = flow;
  const readOnly = state.meta?.permissions?.annotate === false && !confirmed;
  const nodule = activeNodule();
  const drawn = lesionKind(nodule) === "brush";
  const anyDrawn = brushNodules().length > 0;
  $("add-nodule").disabled = !ready || confirmed || readOnly || !state.meta?.can_add_nodule;
  $("nodule-select").disabled = !ready;
  $("nodule-select").querySelector('option[value="__new"]')?.toggleAttribute('disabled', $("add-nodule").disabled);
  for (const button of document.querySelectorAll('[data-select-nodule], [data-nodule-visibility]')) button.disabled = !ready;
  $("test-identity").disabled = state.busy || state.loading || !!pendingPoint || !!pointSave || views.some((v) => v.drag);
  updateEditControls(ready);
  for (const button of document.querySelectorAll("[data-delete-mask]")) button.disabled = !ready || confirmed || readOnly || state.preview || !drawn;
  $("delete-nodule").textContent = drawn ? `Delete ${nodule.id}` : 'Delete nodule mask';
  $("delete-mask-note").textContent = confirmed ? "Reopen the case before deleting a nodule."
    : state.preview ? "Return to the saved mask before deleting it."
    : lesionKind(nodule) === "ai" ? "La lésion détectée par l’IA ne peut pas être supprimée."
    : nodule && !drawn ? "Seule une lésion dessinée au pinceau peut être supprimée."
    : "Supprime uniquement la lésion dessinée au pinceau. La détection IA reste en place.";
  $("confirm-case").hidden = confirmed;
  $("confirm-case").disabled = !ready || !flow.canConfirm;
  $("confirm-case").classList.toggle("primary", flow.canConfirm);
  $("approve-case").hidden = !flow.canApprove; $("approve-case").disabled = !ready;
  $("reopen-case").hidden = !flow.canReopen; $("reopen-case").disabled = !ready;
  $("workflow-hint").textContent = state.loading ? "Loading CT..." : !state.meta ? "Select a CT case to begin." : state.busy ? "Saving or loading mask. Please wait..." : flow.hint;
  $("workflow-bar").classList.toggle("confirmed", confirmed);
  document.querySelectorAll("[data-step]").forEach((el) => {el.classList.toggle("complete", Number(el.dataset.step) < flow.step); if (Number(el.dataset.step) === flow.step) el.setAttribute("aria-current", "step"); else el.removeAttribute("aria-current");});
  $("undo").disabled = !state.volume || state.loading || (!state.undo.length && !state.busy && !pendingPoint && !views.some((v) => v.drag) && !state.preview && !confirmed);
  if (confirmed && !flow.canUndoReview) $("undo").disabled = true;
  $("workflow-undo").disabled = $("undo").disabled;
  $("workflow-undo").textContent = flow.approved ? "Undo approval" : flow.completed ? "Undo completion" : state.preview ? "Close preview" : "Undo";
  for (const el of document.querySelectorAll('[data-tool="brush"], [data-tool="erase"], [data-tool="box"]')) {
    const tool = el.dataset.tool;
    el.disabled = confirmed || readOnly || (tool === "erase" && !anyDrawn) || (tool === "box" && !drawn);
  }
  for (const id of ["zoom-in", "zoom-out"]) $(id).disabled = !ready;
  $("export-mask").disabled = !ready || !confirmed;
  $("export-mask").title = confirmed ? "Download the completed or approved revision" : "Mark the task Completed to export the case";
  $("download-dicom").disabled = !ready || !state.meta?.original_dicom_available;
  $("dicom-source-note").textContent = !state.meta
    ? state.loading ? "Loading source metadata..." : "Select a case to check source DICOM availability."
    : state.meta.original_dicom_available
    ? "Original DICOM instances and metadata. Edited mask excluded."
    : "Source DICOM unavailable. Reimport DICOM files to enable download; NIfTI-only imports have no DICOM source.";
  $("save-state").textContent = state.loading ? "Loading CT..." : state.busy ? "Processing..." : state.meta ? `${STATUS_LABELS[state.meta.annotation_status]} / v${state.meta.version}` : "No case open";
  $("confirmation-note").hidden = !confirmed;
  $("confirmation-note").textContent = confirmed ? `${STATUS_LABELS[state.meta.annotation_status]}. Last action: ${state.meta.confirmation.action.replaceAll('_', ' ')} by ${state.meta.confirmation.actor?.name || 'legacy unattributed user'} / ${new Date(state.meta.confirmation.created_at).toLocaleString()}. Mask ${state.meta.revision_id.slice(0, 8)}. Self-selected test identity, not a clinical signature.` : "";
  document.querySelector(".target-card").classList.toggle("preview", state.preview);
  $("revision-tag").textContent = `v${state.meta?.version || 0}`;
  const volume = state.preview ? state.job?.result?.volume_ml : nodule?.volume_ml;
  $("selected-nodule-name").textContent = nodule ? `${nodule.id} / ${nodule.name}` : 'No nodule selected';
  document.querySelector('.target-card .mask-dot').style.background = state.preview ? '#f0be63' : `rgb(${(nodule?.color || [104,237,182]).join(',')})`;
  $("mask-volume").textContent = volume === undefined ? "No saved mask" : `${volume.toFixed(3)} mL / ${state.preview ? "unsaved preview" : "selected nodule"}`;
  if (undoQueue.pending && !undoQueue.running && undoQueue.canRun()) task(() => undoQueue.drain())();
  clinicalCopy();
}
function renderHistory() {
  const rows = state.meta?.history || []; $("history-count").textContent = rows.length; $("history-list").replaceChildren();
  for (const row of rows) {
    const item = document.createElement("div"); item.className = "history-item";
    const text = document.createElement("span"); text.textContent = `${row.kind.replaceAll("-", " ")}${row.details.nodule_label ? ' N' + row.details.nodule_label : ''} / ${row.details.volume_ml.toFixed(3)} mL total`;
    const detail = document.createElement("small"); detail.textContent = `${row.id.slice(0, 8)} / ${row.details.actor?.name || 'Legacy / unattributed'} / ${new Date(row.created_at).toLocaleTimeString()}`; text.append(detail);
    const button = document.createElement("button"); button.textContent = row.id === state.meta.revision_id ? "Current" : "Restore";
    button.disabled = row.id === state.meta.revision_id || !!state.meta.confirmation;
    button.addEventListener("click", task(async () => { if (confirm("Restore ALL nodules from this case snapshot? The current snapshot remains in history.")) await mutate(`${base()}/restore/${row.id}`, {}); }));
    item.append(text, button); $("history-list").append(item);
  }
  $("review-history").replaceChildren();
  for (const event of state.meta?.review_history || []) {
    const item = document.createElement("p"); item.className = "review-event";
    item.textContent = `${event.action.replaceAll('_', ' ')} / ${event.actor?.name || 'Legacy / unattributed'}${event.actor ? ' (' + event.actor.role.replaceAll('_', ' ') + ')' : ''} / v${event.version} / ${event.revision_id ? 'mask ' + event.revision_id.slice(0, 8) : 'no mask yet'} / ${new Date(event.created_at).toLocaleString()}`;
    $("review-history").append(item);
  }
}


let deleteTarget = null;
for (const button of document.querySelectorAll("[data-delete-mask]")) button.addEventListener("click", () => {
  if (button.disabled) return;
  deleteTarget = {studyId: state.id, version: state.meta.version, nodule_label: state.selectedNodule};
  const nodule = activeNodule();
  $("delete-mask-summary").textContent = `${$("study-title").textContent} / ${nodule.id} / ${nodule.volume_ml.toFixed(3)} mL. All other nodule masks will be preserved.`;
  $("delete-mask-dialog").showModal();
});
$("delete-mask-close").addEventListener("click", () => $("delete-mask-dialog").close());
$("delete-mask-form").addEventListener("submit", (event) => {
  event.preventDefault();
  if (!deleteTarget || deleteTarget.studyId !== state.id || state.busy) return;
  task(async () => {
    $("delete-mask-submit").disabled = true;
    try {
      if (await mutate(`${base()}/delete-mask`, {version: deleteTarget.version, nodule_label: deleteTarget.nodule_label})) {
        state.brushHover = null;
        if (!activeNodule()) setTool('crosshair');
        notify(`N${deleteTarget.nodule_label} deleted. Other nodules and CT are unchanged. Cmd/Ctrl+Z restores it.`);
      }
    } finally {$("delete-mask-submit").disabled = false; $("delete-mask-dialog").close();}
  })();
});

let confirmationTarget = null;
function openReview(action) {
  if (action === 'approve' ? !workflow().canApprove : $("confirm-case").disabled) return;
  confirmationTarget = {studyId: state.id, version: state.meta.version, revision_id: state.meta.revision_id, action};
  const current = state.meta.history.find((row) => row.id === state.meta.revision_id);
  $("confirm-summary").textContent = `${$("study-title").textContent} / ${state.meta.nodules.length} nodules / ${current.details.volume_ml.toFixed(3)} mL total. ${state.meta.nodules.map((nodule) => `${nodule.id}: ${nodule.volume_ml.toFixed(3)} mL`).join('; ')}. Acting as ${state.identity.name} (${state.identity.role.replaceAll('_', ' ')}).`;
  $("review-heading").textContent = action === 'approve' ? 'Approve completed annotation' : 'Complete annotation';
  $("confirm-submit").textContent = action === 'approve' ? 'Approve case' : 'Mark completed';
  $("review-explanation").textContent = action === 'approve'
    ? 'Approval records the selected reviewer against this exact revision. In this test version, a reviewer may approve their own annotation. This is not independent review or a clinical signature.'
    : 'Completion covers ALL nodules in this saved case snapshot and enables export. Reopen or Undo completion to edit again. Reviewer approval is a separate step.';
  $("mask-reviewed").checked = false; $("confirm-dialog").showModal();
}
$("confirm-case").addEventListener("click", () => openReview('complete'));
$("approve-case").addEventListener("click", () => openReview('approve'));
$("confirm-close").addEventListener("click", () => $("confirm-dialog").close());
$("confirm-form").addEventListener("submit", (event) => {
  event.preventDefault();
  if (!$("confirm-form").reportValidity() || state.busy || confirmationTarget?.studyId !== state.id) return;
  task(async () => {
    $("confirm-submit").disabled = true;
    try {await changeReview(confirmationTarget.action, {...confirmationTarget, reviewed: $("mask-reviewed").checked});}
    finally {$("confirm-submit").disabled = false; $("confirm-dialog").close();}
  })();
});
$("reopen-case").addEventListener("click", task(() => changeReview("reopen")));
async function changeReview(action, payload = {version: state.meta?.version}) {
  if (state.busy || state.loading || pendingPoint || pointSave || views.some((v) => v.drag)) return;
  state.busy = true; updateControls();
  try {
    await post(`${base()}/${action}`, payload);
    state.meta = await json(base()); state.preview = false;
    state.jobs = state.meta.jobs; syncSegmentation(); reconcileNodules();
    if (action !== "reopen") setTool("crosshair");
    syncCaseStatus(); renderHistory();
    if (embedded) parent.postMessage({type: 'oncometra:annotation-updated', studyId: state.id}, location.origin);
    notify({complete: "Task completed. Export is available; reviewer approval is a separate step.",
      approve: "Task approved. Export this revision or Undo approval to return to Completed.",
      "undo-approval": "Approval undone. The mask is unchanged; status is Completed.",
      reopen: "Task reopened: In progress. The saved mask is unchanged and editable."}[action]);
  } catch (error) {if (error.status === 409) {state.undo = []; await reloadDraft();} throw error;}
  finally {state.busy = false; updateControls(); requestRender(); task(() => undoQueue.drain())();}
}
$("overlay-opacity").addEventListener("input", requestRender);
$("reset-view").addEventListener("click", () => {views.forEach((v) => {v.zoom = 1; v.pan = [0, 0];}); requestRender();});
$("toggle-mpr").addEventListener("click", () => focusView(state.focusedPlane ? null : state.activePlane));
$("zoom-in").addEventListener("click", () => zoomView(views.find((v) => v.plane === state.activePlane), 1.25));
$("zoom-out").addEventListener("click", () => zoomView(views.find((v) => v.plane === state.activePlane), 1 / 1.25));
function syncSegmentation() {
  state.segmentationFile = Boolean(state.meta?.segmentation_file);
  const button = $("toggle-overlay");
  if (!button) return;
  button.title = state.segmentationFile
    ? "Fichier SEG de l’examen, et lésions dessinées au pinceau."
    : "Lésions dessinées au pinceau. Aucun fichier SEG pour cet examen.";
}
function toggleOverlay() {state.overlay = !state.overlay; $("toggle-overlay").classList.toggle("active", state.overlay); requestRender();}
$("toggle-overlay").addEventListener("click", toggleOverlay);
function toggleOrgans() {state.organVisible = !state.organVisible; $("toggle-organs").classList.toggle("active", state.organVisible); if (!state.organVisible) {state.soloOrgan = null; const chip = $("organ-hold"); if (chip) chip.hidden = true;} requestRender();}
$("toggle-organs").addEventListener("click", toggleOrgans);
function infoText(value) {
  return String(value ?? "").replace(/[&<>"']/g, (character) => ({"&": "&amp;", "<": "&lt;", ">": "&gt;", "\"": "&quot;", "'": "&#39;"}[character]));
}
function paintDatasetInfo(notes) {
  const list = $("dataset-info-lines");
  list.innerHTML = (notes?.legend || []).map((line) => {
    const swatch = line.color ? `<i class="swatch" style="background:${infoText(line.color)}"></i>` : `<i class="swatch" style="background:transparent"></i>`;
    return `<li>${swatch}<span><b>${infoText(line.label)}</b> ${infoText(line.text)}</span></li>`;
  }).join("");
  $("dataset-info").hidden = !state.infoVisible;
}
async function loadDatasetInfo(studyId) {
  const notes = await json(`/api/studies/${studyId}/dataset-info`);
  if (state.id !== studyId) return;
  state.infoNotes = notes;
  state.infoStudy = studyId;
  state.infoMask = null;
  state.infoRegistered = null;
  paintDatasetInfo(notes);
  if (notes.mask) {
    const response = await api(`/api/studies/${studyId}/dataset-info/mask`);
    const labels = new Uint8Array(await response.arrayBuffer());
    if (state.id === studyId && labels.length === state.volume.length) state.infoMask = labels;
  }
  if (notes.registration) {
    api(`/api/studies/${studyId}/dataset-info/registered`).then(async (response) => {
      const pixels = new Uint8Array(await response.arrayBuffer());
      if (state.id !== studyId || pixels.length !== state.volume.length) return;
      state.infoRegistered = pixels;
      if (state.infoVisible) requestRender();
    }).catch(() => {});
  }
}
async function toggleInfo() {
  const button = $("toggle-info");
  if (!state.volume) return;
  if (state.infoVisible) {
    state.infoVisible = false;
    button.classList.remove("active");
    $("dataset-info").hidden = true;
    requestRender();
    return;
  }
  button.disabled = true;
  try {
    if (state.infoStudy !== state.id) await loadDatasetInfo(state.id);
  } finally {
    button.disabled = false;
  }
  if (!state.infoNotes) return;
  state.infoVisible = true;
  button.classList.add("active");
  paintDatasetInfo(state.infoNotes);
  requestRender();
}
$("toggle-info").addEventListener("click", task(toggleInfo));
$("toggle-inspector").addEventListener("click", () => {const hidden = $("annotation-layout").classList.toggle("no-inspector"); $("toggle-inspector").setAttribute("aria-expanded", !hidden); requestRender();});
if (innerWidth <= 760) {$("annotation-layout").classList.add("no-inspector"); $("toggle-inspector").setAttribute("aria-expanded", "false");}
$("export-mask").addEventListener("click", task(() => openExport(state.id)));
let exportTarget = null;
async function openExport(id) {
  const meta = await json(base(id));
  if (!["completed", "approved"].includes(meta.annotation_status)) throw new Error("Mark this task Completed before exporting. Refresh the worklist if its status changed.");
  exportTarget = meta;
  const row = state.cases.find((item) => item.study_id === id);
  $("export-summary").textContent = `${row?.patient_id || id.slice(0, 8)} / ${STATUS_LABELS[meta.annotation_status]} / v${meta.version} / ${meta.nodules.map((nodule) => nodule.id).join(', ')}. Exports include all nodules, even those hidden in the viewer.`;
  $("export-source-note").textContent = meta.original_dicom_available ? "Original DICOM will be included in the case package." : "NIfTI-only case: no source DICOM is available. The case package still includes CT and masks.";
  $("export-feedback").textContent = "";
  for (const link of document.querySelectorAll('[data-export]')) {
    link.hidden = link.dataset.export === 'dicom' && !meta.original_dicom_available;
    link.href = `${base(id)}/exports/${meta.revision_id}?version=${meta.version}&format=${link.dataset.export}`;
    link.setAttribute('download', '');
  }
  $("export-dialog").showModal();
}
$("export-close").addEventListener("click", () => $("export-dialog").close());
for (const link of document.querySelectorAll('[data-export]')) link.addEventListener('click', (event) => {
  event.preventDefault();
  task(async () => {
    const target = exportTarget, href = link.href;
    try {
      const current = await json(base(target.study_id));
      if (current.version !== target.version || current.revision_id !== target.revision_id || !['completed', 'approved'].includes(current.annotation_status)) throw new Error('This case changed. Close this dialog and reopen Export for the current revision.');
      const download = document.createElement('a'); download.href = href; download.download = ''; document.body.append(download); download.click(); download.remove();
      $("export-feedback").textContent = 'Download requested. Case packages may take a moment to prepare. Check your browser downloads.';
    } catch (error) {$("export-feedback").textContent = error.message; throw error;}
  })();
});
$("download-dicom").addEventListener("click", () => {
  if (state.meta?.original_dicom_available) location.assign(`/api/studies/${state.id}/dicom/download`);
});
$("window-preset").addEventListener("change", () => {
  const preset = {lung: [1500, -600], soft: [400, 50], bone: [1800, 400]}[$("window-preset").value];
  if (preset) {state.window = {width: preset[0], level: preset[1]}; $("window-width").value = preset[0]; $("window-level").value = preset[1]; requestRender();}
});
for (const id of ["window-width", "window-level"]) $(id).addEventListener("change", () => {
  state.window = {width: Math.max(1, Math.min(8000, Number($("window-width").value) || 1)), level: Math.max(-3000, Math.min(3000, Number($("window-level").value) || 0))};
  $("window-preset").value = "custom"; requestRender();
});
document.addEventListener("keydown", (event) => {
  if (document.querySelector("dialog[open]") || state.page !== "annotate") return;
  const key = event.key.toLowerCase();
  if (key === 'escape' && fullscreen.active) {event.preventDefault(); fullscreen.exit().catch(handle); return;}
  if (isTextEditing(event.target) || event.target.closest('select')) return;
  if ((event.ctrlKey || event.metaKey) && key === "z" && !event.shiftKey) {event.preventDefault(); task(requestUndo)(); return;}
  if (key === "escape" && state.focusedPlane) {event.preventDefault(); focusView(null); return;}
  if (views.some((v) => v.drag)) return;
  if (event.ctrlKey || event.metaKey || event.altKey) return;
  if (key === 'f' && !event.repeat) {event.preventDefault(); fullscreen.toggle().catch(handle); return;}
  const tool = {v: "crosshair", p: "brush", e: "erase", h: "pan", z: "zoom"}[key];
  if (key === "+" || key === "=" || key === "-") {event.preventDefault(); zoomView(views.find((v) => v.plane === state.activePlane), key === "-" ? .8 : 1.25);}
  if (tool) setTool(tool); if (key === "m") toggleOverlay();
});

function openImport() {$("import-dialog").showModal();}
$("import-open").addEventListener("click", openImport); $("empty-import").addEventListener("click", openImport);
$("import-close").addEventListener("click", () => {if (!state.loading) $("import-dialog").close();});
let selectionEpoch = 0, dragDepth = 0;
function selectImport(entries) {
  state.importEntries = []; $("import-submit").disabled = true; $("deidentified").checked = false;
  const filtered = entries.filter(({path}) => !hiddenPath(path));
  const {kind, totalBytes} = classifyFiles(filtered);
  state.importEntries = filtered;
  $("selected-files").textContent = `${filtered.length} file(s) / ${(totalBytes / 1024 / 1024).toFixed(1)} MB / ${kind === 'dicom' ? 'DICOM series import' : 'NIfTI volume'}\n${filtered.slice(0, 4).map(({path}) => path).join('\n')}${filtered.length > 4 ? '\n...' : ''}`;
  $("case-id-field").hidden = kind !== 'nifti'; $("import-status").textContent = '';
  $("import-submit").disabled = false;
}
for (const id of ['scan-file', 'scan-folder']) $(id).addEventListener('change', task(() => {
  if (state.loading) return;
  ++selectionEpoch;
  selectImport([...$(id).files].map((file) => ({file, path: file.webkitRelativePath || file.name})));
}));
function filesDragged(event) {return [...(event.dataTransfer?.types || [])].includes('Files');}
document.addEventListener('dragenter', (event) => {
  if (!filesDragged(event)) return; event.preventDefault(); dragDepth++;
  $("drop-overlay").hidden = $("import-dialog").open;
  $("dicom-dropzone").classList.add('drag-active');
});
document.addEventListener('dragover', (event) => {
  if (!filesDragged(event)) return; event.preventDefault(); event.dataTransfer.dropEffect = state.loading ? 'none' : 'copy';
});
document.addEventListener('dragleave', (event) => {
  if (!filesDragged(event)) return; event.preventDefault(); dragDepth = Math.max(0, dragDepth - 1);
  if (!dragDepth) {$("drop-overlay").hidden = true; $("dicom-dropzone").classList.remove('drag-active');}
});
document.addEventListener('drop', (event) => {
  if (!filesDragged(event)) return;
  event.preventDefault(); dragDepth = 0; $("drop-overlay").hidden = true; $("dicom-dropzone").classList.remove('drag-active');
  if (state.loading || state.busy) return notify('Wait for the current import or edit to finish.');
  // Capture handles synchronously; DataTransfer is protected after the drop event returns.
  const items = [...event.dataTransfer.items].filter((item) => item.kind === 'file');
  const roots = items.map((item) => item.webkitGetAsEntry?.());
  const fallback = [...event.dataTransfer.files].map((file) => ({file, path: file.name}));
  const epoch = ++selectionEpoch;
  openImport(); state.importEntries = []; $("import-submit").disabled = true; $("deidentified").checked = false;
  $("selected-files").textContent = 'Reading folder contents...';
  task(async () => {
    try {
      const entries = roots.length && roots.every(Boolean) ? await collectDirectoryEntries(roots, (count) => {
        if (epoch === selectionEpoch) $("selected-files").textContent = `Reading folder: ${count} file(s)...`;
      }) : fallback;
      if (epoch === selectionEpoch) selectImport(entries);
    } catch (error) {
      if (epoch === selectionEpoch) $("selected-files").textContent = `${error.message} Try the Choose folder control if your browser does not support folder drops.`;
      throw error;
    }
  })();
});
function uploadFiles(path, data) {
  return new Promise((resolve, reject) => {
    const xhr = new XMLHttpRequest(); xhr.open('POST', path); xhr.responseType = 'json';
    xhr.upload.onprogress = (event) => {
      if (!event.lengthComputable) return;
      const percent = Math.round(event.loaded / event.total * 100); $("upload-progress").value = percent;
      $("import-status").textContent = percent < 100 ? `Uploading ${percent}%...` : 'Upload complete. Extracting metadata, preserving DICOM originals, and converting series...';
    };
    xhr.onload = () => xhr.status >= 200 && xhr.status < 300 ? resolve(xhr.response) : reject(new Error(typeof xhr.response?.detail === 'string' ? xhr.response.detail : `Import failed (${xhr.status}).`));
    xhr.onerror = () => reject(new Error('Connection lost during import. Refresh the worklist before retrying to avoid duplicates.'));
    xhr.send(data);
  });
}
async function importSelected() {
  if (state.busy || state.loading || !$("import-form").reportValidity()) return;
  const {kind} = classifyFiles(state.importEntries);
  const data = new FormData();
  if (kind === 'dicom') state.importEntries.forEach(({file, path}) => data.append("dicom_files", file, path));
  else {const file = state.importEntries[0].file; data.append("baseline_scan", file); data.append("patient_id", $("import-case-id").value.trim() || `CT-${Date.now().toString().slice(-7)}`); data.append("modality", "CT"); data.append("description", "Research CT / " + file.name);}
  $("import-submit").disabled = true; $("import-close").disabled = true; $("import-status").textContent = 'Starting upload...'; state.loading = true;
  $("upload-progress").hidden = false; $("upload-progress").value = 0;
  try {
    const result = await uploadFiles(kind === 'dicom' ? "/api/dicom/bulk" : "/api/studies", data);
    await loadCases();
    const id = result.study_id || result.first_study_id;
    $("import-dialog").close(); state.loading = false;
    const row = state.cases.find((item) => item.study_id === id);
    if (id && row?.modality === 'CT') await openCase(id); else showPage("cases");
    notify(result.created_count ? `Imported ${result.created_count} DICOM series. Originals are available as ZIP downloads.` : 'CT imported.');
  } catch (error) {$("import-status").textContent = error.message; throw error;}
  finally {state.loading = false; $("import-submit").disabled = !state.importEntries.length; $("import-close").disabled = false; $("upload-progress").hidden = true; updateControls();}
}
$("import-form").addEventListener("submit", (event) => {event.preventDefault(); task(importSelected)();});
// Prevent Escape from dismissing a dialog while the upload request is in flight.
$("import-dialog").addEventListener("cancel", (event) => {if (state.loading) event.preventDefault();});

window.addEventListener("beforeunload", (event) => {if (state.busy || state.loading || pendingPoint || pointSave) {event.preventDefault(); event.returnValue = "";}});

async function init() {
  let identities;
  try {identities = await json('/api/lung/identities');}
  catch (error) {
    if (error.status !== 400) throw error;
    identityId = 'reviewer'; identities = await json('/api/lung/identities');
  }
  state.identity = identities.current;
  identityId = state.identity.id;
  $("test-identity").replaceChildren();
  for (const identity of identities.identities) {
    const option = document.createElement('option'); option.value = identity.id;
    option.textContent = `${identity.name} / ${identity.role.replaceAll('_', ' ')}`;
    $("test-identity").append(option);
  }
  $("test-identity").value = identityId;
  $("test-identity").title = identities.notice;
  clinicalCopy();
  state.model = {id: "none", available: false, modalities: []};
  $("connection").textContent = "Manual annotation";
  await loadCases();
  const initial = new URLSearchParams(location.search).get("study_id");
  if (initial) await openCase(initial); selectView(state.activePlane); setTool(state.tool); updateControls();
}
$("test-identity").addEventListener('change', task(async () => {
  const previousId = identityId, previousActor = state.identity;
  if (state.busy || state.loading || pendingPoint || pointSave || views.some((view) => view.drag)) {
    $("test-identity").value = identityId; return;
  }
  state.busy = true; identityId = $("test-identity").value; updateControls();
  try {
    state.identity = (await json('/api/lung/identities')).current;
    if (state.meta) {await reloadDraft(); state.undo = [];}
    try {localStorage.setItem('lung-test-identity', identityId);} catch {}
    notify(`Test identity: ${state.identity.name} / ${state.identity.role.replaceAll('_', ' ')}. Not an authenticated login.`);
  } catch (error) {
    identityId = previousId; state.identity = previousActor; $("test-identity").value = previousId; throw error;
  } finally {state.busy = false; updateControls();}
}));
window.addEventListener("message", (event) => {
  if (event.origin !== location.origin) return;
  if (event.data?.type === "oncometra:load-organs") {
    task(async () => {
      if (event.data.seeded) {
        await reloadDraft();
        const detected = (state.meta?.nodules || []).find((nodule) => nodule.name === "AI lesion detection");
        if (detected) selectNodule(detected.label);
      }
      await loadOrgans();
    })();
    return;
  }
  if (event.data?.type !== "oncometra:longitudinal") return;
  task(async () => {
    if (!event.data.enter) { longitudinal.exit(); return; }
    try { await longitudinal.enter(event.data.bundle); }
    catch (error) { longitudinal.exit(); throw error; }
  })();
});
task(init)();
