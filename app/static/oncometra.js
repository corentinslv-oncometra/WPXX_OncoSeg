import {platformWorkspace} from '/assets/platform-workspace.mjs?v=datasets-20';
const $ = id => document.getElementById(id);
const escape = value => String(value ?? '').replace(/[&<>"']/g, c => ({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));
const roleName = value => ({admin:'Administrateur', reviewer:'Radiologue', junior_annotator:'Annotateur', senior_annotator:'Annotateur senior'}[value] || value);
const statusName = value => ({new:'À annoter', in_progress:'Annotation en cours', completed:'À valider', approved:'Validé', queued:'En attente', running:'En cours', succeeded:'Extrait', failed:'Échec'}[value] || value);
const badge = value => `<span class="status ${escape(value)}">${escape(statusName(value))}</span>`;
const state = {user:null, data:null, tab:'datasets', project:'', query:'', status:'', assignment:null, jobs:[], users:[], browse:null, ai:{}, aiTimer:0};
let toastTimer;
let detectionRunning=false;
let trackingRunning=false;
async function api(path, data, method) {
  const options = {method:method || (data ? 'POST':'GET'), credentials:'same-origin', headers:{}};
  if (data instanceof FormData) options.body = data;
  else if (data) {options.headers['Content-Type']='application/json'; options.body=JSON.stringify(data);}
  const response=await fetch(path,options);
  const result=await response.json();
  if(!response.ok){if(response.status===401 && !path.endsWith('/login')) showLogin();throw new Error(typeof result.detail==='string'?result.detail:JSON.stringify(result.detail));}
  return result;
}
function toast(text,error=false){clearTimeout(toastTimer);$('toast').textContent=text;$('toast').classList.toggle('error',error);$('toast').hidden=false;toastTimer=setTimeout(()=>$('toast').hidden=true,error?10000:4500);}
function action(fn){return (...args)=>Promise.resolve().then(()=>fn(...args)).catch(error=>toast(error.message,true));}
function showLogin(){$('login-screen').hidden=false;$('workspace').hidden=true;state.user=null;}
function reviewAccess(){return ['reviewer','admin'].includes(state.user?.role);}
function heading(title,subtitle,buttons=''){return `<div class="page-heading"><div><h1>${escape(title)}</h1>${subtitle?`<p>${escape(subtitle)}</p>`:''}</div><div class="actions">${buttons}</div></div>`;}
function cohortProjects(){return (state.data?.projects||[]).filter(project=>project.dataset);}
function assignableCohorts(){return cohortProjects().filter(project=>cohortStatus(project).label==='Images prêtes');}
function projectName(id){const project=state.data.projects.find(p=>p.id===id);return project?`${project.name} ${project.modality==='MR'?'IRM':'CT'}`:id;}
function projectOptions(all=true, selected=state.project){return `${all?'<option value="">Toutes les cohortes</option>':''}${cohortProjects().map(p=>`<option value="${p.id}" ${p.id===selected?'selected':''}>${escape(projectName(p.id))}</option>`).join('')}`;}
function showModal(title,html){$('modal-title').textContent=title;$('modal-body').innerHTML=html;$('modal').showModal();}
function pendingCount(){
  const ids=new Set(cohortProjects().map(project=>project.id));
  return state.data.cases.filter(item=>ids.has(item.project_id) && !state.data.assignments.some(row=>row.case_id===item.id && row.status==='approved')).length;
}
async function refresh(render=true){state.data=await api('/api/workspace');$('work-count').textContent=pendingCount();$('storage-status').textContent=state.data.storage==='ephemeral'?'Stockage temporaire':'Stockage local';if(render && state.tab!=='annotation') await showTab(state.tab);}
async function showTab(tab){if(state.user?.role!=='admin' && (tab==='datasets'||tab==='admin')) tab='cohorts';state.tab=tab;const selected=tab==='annotation'?'review':tab;document.querySelectorAll('[data-tab]').forEach(button=>button.classList.toggle('selected',button.dataset.tab===selected));$('annotation-page').hidden=tab!=='annotation';$('content').hidden=tab==='annotation';if(tab!=='annotation'){hideDetection();hideTracking();exitFollowMode();}if(tab==='annotation')return;const renders={datasets:platform.renderDatasets,cohorts:renderCohorts,review:renderReview,admin:renderAdmin};await renders[tab]();}

function cohortStatus(project){
  if(!project.cases) return {id:'failed', label:'Images non importées'};
  if(project.cases && project.approved===project.cases) return {id:'approved', label:'Validé'};
  if(project.completed) return {id:'completed', label:'À valider'};
  return {id:'new', label:'Images prêtes'};
}
function cohortGaps(project){
  const gaps=[];
  if(project.dataset.commercial_use!=='permitted') gaps.push('licence non tranchée');
  if(!project.cases) gaps.push('images non importées');
  if(project.dataset.segmentations!==true && !project.approved) gaps.push('pas de masque');
  return gaps;
}
function aiLine(status){
  if(!status || status.state==='idle') return '';
  if(status.state==='running') return `${status.done}/${status.total || '…'} · ${status.detail || 'Segmentation en cours'}`;
  return status.error || status.detail || '';
}
async function loadAiStatus(){
  if(state.user?.role!=='admin') return;
  const projects=cohortProjects().filter(project=>project.modality==='CT');
  await Promise.all(projects.map(async project=>{
    try{state.ai[project.id]=await api(`/api/projects/${project.id}/ai-segmentation`);}
    catch(_error){/* The row stays usable if the status call fails. */}
  }));
}
function watchAi(){
  clearInterval(state.aiTimer);
  const running=Object.entries(state.ai).filter(([,status])=>status?.state==='running');
  if(!running.length) return;
  state.aiTimer=setInterval(action(async()=>{
    if(state.tab!=='cohorts'){clearInterval(state.aiTimer);return;}
    let finished=false;
    for(const [id, previous] of running){
      if(previous.state!=='running') continue;
      const status=await api(`/api/projects/${id}/ai-segmentation`);
      state.ai[id]=status;
      const node=document.querySelector(`[data-ai-status="${CSS.escape(id)}"]`);
      if(node){node.hidden=!aiLine(status);node.textContent=aiLine(status);}
      const button=document.querySelector(`[data-ai-project="${CSS.escape(id)}"]`);
      if(button) button.disabled=status.state==='running';
      if(status.state!=='running') finished=true;
    }
    if(!Object.values(state.ai).some(status=>status?.state==='running')) clearInterval(state.aiTimer);
    if(finished){await refresh(false);if(state.tab==='cohorts')await renderCohorts();}
  }), 4000);
}
async function renderCohorts(){
  await loadAiStatus();
  const cohorts=cohortProjects();
  const rows=cohorts.map(project=>{
    const status=cohortStatus(project);
    const gaps=cohortGaps(project);
    const ai=state.ai[project.id];
    const running=ai?.state==='running';
    const aiButton=state.user.role==='admin' && project.modality==='CT'
      ? `<button class="primary" data-ai-project="${escape(project.id)}" ${running?'disabled':''}>AI segmentation</button><small data-ai-status="${escape(project.id)}" ${aiLine(ai)?'':'hidden'}>${escape(aiLine(ai))}</small>`
      : '';
    const manage=state.user.role==='admin'
      ? `${aiButton}<button data-browse-project="${project.id}">Choisir un patient</button><button data-import-project="${project.id}">Importer des fichiers</button>`
      : '';
    const remove=state.user.role==='admin'
      ? `<button class="danger icon-delete" data-delete-project="${escape(project.id)}" aria-label="Supprimer" title="Supprimer"><svg viewBox="0 0 24 24" aria-hidden="true"><path d="M4 7h16M9 7V4h6v3M7 7l1 13h8l1-13M10 11v6m4-6v6"/></svg></button>`
      : '';
    return `<tr><td><strong>${escape(project.name)}</strong><small>${escape(project.dataset.name)} · ${project.modality==='MR'?'IRM':'CT'}</small>${gaps.length?`<small>Encore : ${escape(gaps.join(', '))}</small>`:''}</td><td><span class="status ${status.id}">${escape(status.label)}</span></td><td>${project.cases}</td><td>${project.approved}</td><td><div class="row-actions">${manage}${project.cases?`<button data-project="${project.id}">Voir les examens</button>`:''}${remove}</div></td></tr>`;
  }).join('');
  const admin=state.user.role==='admin';
  $('content').innerHTML=heading('Cohortes',admin?'Les cohortes ouvertes à partir du catalogue.':'Les cohortes qui vous sont affectées.')+`<section class="table-panel">${cohorts.length?`<div class="table-scroll"><table><thead><tr><th>Cohorte</th><th>État</th><th>Images</th><th>Validés</th><th></th></tr></thead><tbody>${rows}</tbody></table></div>`:'<div class="empty"><h2>Aucune cohorte</h2><p>'+(admin?'Choisissez un dataset exploitable.':'Aucune cohorte ne vous est encore affectée.')+'</p></div>'}</section>${admin?'<p class="small-note">AI segmentation envoie les examens CT un par un sur un GPU Kaggle. Dès que la segmentation d’un examen est revenue, ses masques sont rangés dans la visionneuse. Le segment SEG déjà présent est conservé pour la comparaison. Les masques déjà calculés ne sont pas relancés.</p>':''}`;
  watchAi();
}

function filters(){return `<div class="filters"><input id="filter-query" aria-label="Chercher un examen" placeholder="Chercher un examen" value="${escape(state.query)}"><select id="filter-project" aria-label="Cohorte">${projectOptions()}</select><select id="filter-status" aria-label="État"><option value="">Tous les états</option>${['new','in_progress','completed','approved'].map(s=>`<option value="${s}" ${state.status===s?'selected':''}>${statusName(s)}</option>`).join('')}</select></div>`;}
function queueRows(){
  const ids=new Set(cohortProjects().map(project=>project.id));
  return state.data.cases.filter(item=>ids.has(item.project_id)).map(item=>{
    const related=state.data.assignments.filter(row=>row.case_id===item.id);
    const mine=related.find(row=>row.user_id===state.user.id && row.kind==='reader');
    const status=mine?.status || (related.some(row=>row.status==='approved')?'approved':related.some(row=>row.status==='completed')?'completed':'new');
    return {case:item, mine, related, status};
  }).filter(row=>(!state.project||row.case.project_id===state.project)&&(!state.status||row.status===state.status)&&(row.case.patient_id.toLowerCase().includes(state.query.toLowerCase())));
}
function wireFilters(){for(const name of ['query','project','status'])$(`filter-${name}`)?.addEventListener(name==='query'?'input':'change',event=>{state[name]=event.target.value;renderQueue();});}
function renderQueue(){
  const visible=queueRows();
  $('queue-rows').innerHTML=visible.length?`<div class="table-scroll"><table><thead><tr><th>Examen</th><th>Cohorte</th><th>Proposition</th><th>État</th><th></th></tr></thead><tbody>${visible.map(row=>{
    const pending=row.related.find(item=>item.user_id!==state.user.id && item.status==='completed');
    const adjudicate=row.related.find(item=>item.user_id!==state.user.id && ['completed','approved'].includes(item.status));
    let actions='';
    if(!row.mine) actions+=`<button class="primary" data-begin="${row.case.id}">Annoter</button>`;
    else if(['new','in_progress'].includes(row.mine.status)) actions+=`<button class="primary" data-open="${row.mine.id}">Annoter</button>`;
    else actions+=`<button data-open="${row.mine.id}">Ouvrir</button>`;
    if(reviewAccess() && pending) actions+=`<button class="primary" data-approve="${pending.id}">Approuver</button><button data-return="${pending.id}">Renvoyer</button><button data-adjudicate="${pending.id}">Arbitrer</button>`;
    else if(reviewAccess() && adjudicate && adjudicate.status==='approved') actions+=`<button data-adjudicate="${adjudicate.id}">Arbitrer</button>`;
    return `<tr><td><strong>${escape(row.case.patient_id)}</strong><small>${escape(row.case.source?.sequence||row.case.modality||'')}</small></td><td>${escape(projectName(row.case.project_id))}</td><td>Aucune<small>Annotation manuelle</small></td><td>${badge(row.status)}</td><td><div class="row-actions">${actions}</div></td></tr>`;
  }).join('')}</tbody></table></div>`:`<div class="empty"><h2>${cohortProjects().length?'Aucun examen':'Aucune cohorte ouverte'}</h2><p>${cohortProjects().length?'Importez les images d’une cohorte pour les faire annoter.':'Les examens apparaissent ici une fois une cohorte ouverte et ses images importées.'}</p></div>`;
}
function renderReview(){
  if(!$('queue-rows')){
    $('content').innerHTML=heading('À valider','Chaque examen montre la proposition du modèle. Sans proposition, le radiologue annote le masque, puis valide.')+`<section class="table-panel">${filters()}<div id="queue-rows"></div></section><p class="small-note">Approuver, renvoyer et arbitrer sont les actions de cette file. Une lecture ne peut pas être approuvée par son auteur.</p>`;
    wireFilters();
  }
  renderQueue();
}
function browsePosition(patientId, timepointId){
  const patients=state.browse?.catalog?.patients||[];
  const patientIndex=patients.findIndex(item=>item.id===patientId);
  if(patientIndex<0) return null;
  const timepoints=patients[patientIndex].timepoints;
  const timeIndex=timepoints.findIndex(item=>item.id===timepointId);
  if(timeIndex<0) return null;
  const neighbor=step=>{
    const target=patientIndex+step;
    if(target<0||target>=patients.length) return null;
    const times=patients[target].timepoints;
    const chosen=Math.min(timeIndex, times.length-1);
    return {patient_id:patients[target].id, timepoint_id:times[chosen].id};
  };
  return {patient_id:patientId, timepoint_id:timepointId, label:timepoints[timeIndex].label,
    patient_index:patientIndex, patient_count:patients.length, timepoint_index:timeIndex, timepoint_count:timepoints.length,
    previous_timepoint:timeIndex>0?{patient_id:patientId, timepoint_id:timepoints[timeIndex-1].id}:null,
    next_timepoint:timeIndex+1<timepoints.length?{patient_id:patientId, timepoint_id:timepoints[timeIndex+1].id}:null,
    previous_patient:neighbor(-1), next_patient:neighbor(1)};
}
function segMark(timepoint){
  if(timepoint.seg_used) return {text:'SEG présent · utilisé', cls:'used'};
  if(timepoint.seg_present) return {text:'SEG présent · non utilisé', cls:'unused'};
  if(timepoint.seg_present===false) return {text:'SEG absent', cls:'absent'};
  return {text:'SEG…', cls:'absent'};
}
async function loadPatientSeg(patientId){
  const browse=state.browse;
  const patient=browse?.catalog?.patients.find(item=>item.id===patientId);
  if(!patient) return;
  const rows=await api(`/api/projects/${browse.projectId}/local-catalog/patient?path=${encodeURIComponent(browse.path)}&patient_id=${encodeURIComponent(patientId)}`);
  const byId=Object.fromEntries(rows.map(item=>[item.id, item]));
  for(const timepoint of patient.timepoints){
    const row=byId[timepoint.id];
    if(!row) continue;
    timepoint.seg_present=!!row.seg_present;
    timepoint.seg_used=!!row.seg_used;
  }
}
function renderBrowseNav(){
  const nav=$('browse-nav');
  const position=state.browse&&browsePosition(state.browse.patientId, state.browse.timepointId);
  if(!nav) return;
  if(!position){nav.hidden=true;return;}
  Object.assign(state.browse, position);
  nav.hidden=false;
  const menu=$('browse-menu');
  const panel=$('browse-panel');
  menu.textContent=position.patient_id;
  menu.title=`Patient ${position.patient_index + 1} / ${position.patient_count}`;
  menu.setAttribute('aria-expanded', state.browse.panelOpen?'true':'false');
  panel.hidden=!state.browse.panelOpen;
  if(!state.browse.panelOpen){panel.replaceChildren();return;}
  const patients=state.browse.catalog.patients;
  const expanded=state.browse.expandedPatient||'';
  panel.innerHTML=patients.map(patient=>{
    const open=patient.id===expanded;
    const times=open?`<div class="browse-times">${patient.timepoints.map(timepoint=>{
      const mark=segMark(timepoint);
      const current=patient.id===state.browse.patientId&&timepoint.id===state.browse.timepointId;
      return `<button type="button" class="browse-time${current?' current':''}" data-browse-time="${escape(timepoint.id)}" data-browse-owner="${escape(patient.id)}"><span class="browse-time-label">${escape(timepoint.label)}</span><span class="seg-state ${mark.cls}">${escape(mark.text)}</span></button>`;
    }).join('')}</div>`:'';
    return `<button type="button" class="browse-patient${patient.id===state.browse.patientId?' current':''}${open?' expanded':''}" data-browse-patient="${escape(patient.id)}" aria-expanded="${open?'true':'false'}">${escape(patient.id)}<span>${open?'▾':'▸'}</span></button>${times}`;
  }).join('');
}
function renderPatientPicker(){
  const host=$('local-status');
  const browse=state.browse;
  if(!host||!browse?.catalog) return;
  const patient=browse.catalog.patients.find(item=>item.id===browse.patientId)||browse.catalog.patients[0];
  browse.patientId=patient.id;
  if(!patient.timepoints.some(item=>item.id===browse.timepointId)) browse.timepointId=patient.timepoints[0].id;
  host.innerHTML=`<label class="form-label">Personne<select id="browse-patient">${browse.catalog.patients.map(item=>`<option value="${escape(item.id)}" ${item.id===browse.patientId?'selected':''}>${escape(item.id)} · ${item.timepoints.length} temps</option>`).join('')}</select></label><label class="form-label">Temps<select id="browse-time">${patient.timepoints.map(item=>`<option value="${escape(item.id)}" ${item.id===browse.timepointId?'selected':''}>${escape(item.label)}</option>`).join('')}</select></label><button type="button" id="browse-open" class="primary">Ouvrir cet examen</button>`;
  $('browse-patient').onchange=()=>{browse.patientId=$('browse-patient').value;browse.timepointId='';renderPatientPicker();};
  $('browse-time').onchange=()=>{browse.timepointId=$('browse-time').value;};
  $('browse-open').onclick=action(()=>openBrowsed());
}
let importClock = 0;
function showImportProgress(title, status){
  const panel=$('import-live');
  if(panel){
    panel.hidden=false;
    $('import-progress-title').textContent=title;
    paintImportProgress(status);
    startImportClock();
    panel.scrollIntoView({block:'nearest'});
    return;
  }
  if($('import-progress-title')) $('import-progress-title').textContent=title;
  if($('import-dialog')&&!$('import-dialog').open) $('import-dialog').showModal();
  paintImportProgress(status);
  startImportClock();
}
function paintImportProgress(status){
  const detail=$('import-progress-detail');
  if(!detail) return;
  detail.textContent=status.message||status.detail||'';
  const known=typeof status.percent==='number';
  const percent=known?Math.max(0,Math.min(100,Math.round(status.percent))):0;
  const bar=$('import-progress-bar');
  $('import-progress-percent').textContent=known?`${percent} %`:'En cours';
  bar.parentElement.classList.toggle('indeterminate', !known);
  bar.style.width=known?`${percent}%`:'';
  const error=$('import-progress-error');
  error.hidden=!status.error;
  error.textContent=status.error||'';
}
function startImportClock(){
  const node=$('import-progress-time');
  if(!node) return;
  const started=Date.now();
  node.hidden=false;
  const tick=()=>{
    const seconds=Math.floor((Date.now()-started)/1000);
    const text=[Math.floor(seconds/3600), Math.floor((seconds%3600)/60), seconds%60].map(value=>String(value).padStart(2,'0')).join(':');
    node.textContent=`Temps écoulé ${text}`;
  };
  tick();
  clearInterval(importClock);
  importClock=setInterval(tick, 1000);
}
function closeImportProgress(){
  clearInterval(importClock);
  importClock=0;
  const clock=$('import-progress-time');
  if(clock) clock.hidden=true;
  const panel=$('import-live');
  if(panel) panel.hidden=true;
  if($('import-dialog')?.open) $('import-dialog').close();
}
function wait(ms){return new Promise(resolve=>setTimeout(resolve, ms));}
async function watchCatalogScan(projectId, path){
  showImportProgress('Ajout du dataset', {message:'Lecture du dossier…', percent:0});
  let status=await api(`/api/projects/${projectId}/local-catalog/scan`, {path});
  paintImportProgress(status);
  while(status.state==='running'){
    await wait(700);
    status=await api(`/api/projects/${projectId}/local-catalog/scan?path=${encodeURIComponent(path)}`);
    paintImportProgress(status);
  }
  if(status.state!=='done'||!status.catalog){
    const message=status.error||status.message||'La lecture du dossier a échoué.';
    paintImportProgress({...status, error:message, state:'failed'});
    throw new Error(message);
  }
  return status.catalog;
}
function uploadImport(data, onProgress){
  return new Promise((resolve, reject)=>{
    const xhr=new XMLHttpRequest();
    xhr.open('POST', '/api/import');
    xhr.withCredentials=true;
    xhr.upload.onprogress=event=>{
      if(!event.lengthComputable||!event.total) return;
      const ratio=event.loaded/event.total;
      onProgress({percent:Math.round(ratio*85), message:`Envoi des fichiers… ${Math.round(ratio*100)} %`});
    };
    xhr.upload.onload=()=>onProgress({percent:90, message:'Lecture des séries…'});
    xhr.onload=()=>{
      let result={};
      try{result=JSON.parse(xhr.responseText||'{}');}catch{_}
      if(xhr.status<200||xhr.status>=300){
        reject(new Error(typeof result.detail==='string'?result.detail:'L’import a échoué.'));
        return;
      }
      resolve(result);
    };
    xhr.onerror=()=>reject(new Error('L’envoi des fichiers a échoué.'));
    xhr.send(data);
  });
}
async function loadPatientPicker(form){
  if(!form.deidentified.checked) throw new Error('Confirmez que les images sont dé-identifiées.');
  const projectId=new FormData(form).get('project_id');
  const path=$('local-path').value.trim();
  if(!path) throw new Error('Indiquez le dossier des images.');
  $('local-status').textContent='Lecture des patients…';
  const catalog=await watchCatalogScan(projectId, path);
  if(!catalog.patients.length){
    paintImportProgress({message:'Aucun volume dans ce dossier.', error:'Aucun volume dans ce dossier.'});
    throw new Error('Aucun volume dans ce dossier.');
  }
  closeImportProgress();
  state.browse={projectId, path, catalog, patientId:catalog.patients[0].id, timepointId:catalog.patients[0].timepoints[0].id};
  renderPatientPicker();
}
function browseDataset(projectId){
  showModal('Choisir un examen',`<form id="import-form"><p class="small-note">Un seul patient et un seul temps sont chargés. La liste Patients dans la visionneuse ouvre les autres temps.</p><label class="form-label">Dossier des images<input id="local-path" value="" placeholder="C:\\Users\\...\\NIFTI" spellcheck="false"></label><p class="small-note">Le dossier est lu là où il se trouve, sur cet ordinateur.</p><input type="hidden" name="project_id" value="${escape(projectId)}"><label class="form-label"><span><input name="deidentified" type="checkbox" required> Ces images sont dé-identifiées et autorisées pour cette cohorte.</span></label><div id="local-status" class="small-note"></div><button class="primary">Afficher les patients</button></form>`);
  $('import-form').onsubmit=action(async event=>{event.preventDefault();await loadPatientPicker(event.target);});
}
async function openBrowsed(target){
  const browse=state.browse;
  if(!browse) throw new Error('Choisissez d’abord un patient.');
  const patientId=target?.patient_id||$('browse-patient')?.value||browse.patientId;
  const timepointId=target?.timepoint_id||$('browse-time')?.value||browse.timepointId;
  if($('browse-menu')) $('browse-menu').textContent='Ouverture…';
  if($('browse-open')){$('browse-open').disabled=true;$('browse-open').textContent='Ouverture…';}
  showImportProgress('Ouverture de l’examen', {message:'Lecture du volume. Le masque déjà calculé est posé s’il existe.'});
  let result;
  try{
    result=await api(`/api/projects/${browse.projectId}/local-catalog/open`,{path:browse.path,patient_id:patientId,timepoint_id:timepointId});
  }catch(error){
    paintImportProgress({message:'L’examen n’a pas pu être ouvert.', error:error.message});
    if($('browse-open')){$('browse-open').disabled=false;$('browse-open').textContent='Ouvrir cet examen';}
    throw error;
  }
  closeImportProgress();
  state.browse={...browse, ...result, patientId:result.patient_id, timepointId:result.timepoint_id};
  if($('modal')?.open) $('modal').close();
  await refresh(false);
  await openAssignment(result.study_id);
}
function renderSegState(source){
  const seg=$('seg-state');
  if(!seg) return;
  if(!source || source.seg_present==null){seg.hidden=true;return;}
  seg.hidden=false;
  seg.classList.remove('used','unused','absent');
  if(source.seg_used){seg.textContent='SEG présent · utilisé';seg.classList.add('used');}
  else if(source.seg_present){seg.textContent='SEG présent · non utilisé';seg.classList.add('unused');}
  else{seg.textContent='SEG absent';seg.classList.add('absent');}
}
function rememberBrowse(row, source){
  const panelOpen=!!state.browse?.panelOpen;
  const expandedPatient=state.browse?.expandedPatient||'';
  const apply=()=>{
    if(state.assignment?.id!==row.id) return;
    state.browse.patientId=source.local_patient;
    state.browse.timepointId=source.local_timepoint;
    state.browse.panelOpen=panelOpen;
    if(!state.browse.expandedPatient) state.browse.expandedPatient=source.local_patient;
    renderBrowseNav();
    if(!state.browse.panelOpen) return;
    const shown=state.browse.expandedPatient;
    loadPatientSeg(shown).then(()=>{if(state.assignment?.id===row.id) renderBrowseNav();}).catch(()=>{});
  };
  if(state.browse&&state.browse.path===source.local_path&&state.browse.catalog){apply();return;}
  api(`/api/projects/${row.project_id}/local-catalog?path=${encodeURIComponent(source.local_path)}`).then(catalog=>{
    if(state.assignment?.id!==row.id) return;
    state.browse={projectId:row.project_id, path:source.local_path, catalog, panelOpen, expandedPatient};
    apply();
  }).catch(()=>{});
}
async function openAssignment(id){
  let row=state.data.assignments.find(a=>a.id===id);if(!row){await refresh(false);row=state.data.assignments.find(a=>a.id===id);}
  if(!row)throw new Error('Lecture introuvable');state.assignment=row;
  $('assignment-context').textContent=`${projectName(row.project_id)} / ${row.reader}${row.user_id===state.user.id?'':' / lecture seule'}`;
  const exam=state.data.cases.find(item=>item.id===row.case_id);
  const source=exam?.source;
  renderSegState(source);
  $('viewer').src=`/viewer?study_id=${id}&embedded=1`;
  await showTab('annotation');
  followStored=false;
  setTrackLabel();
  rememberStoredTracking(id);
  watchDetection(id);
  if(source?.local_path&&source.local_patient&&source.local_timepoint) rememberBrowse(row, source);
  else renderBrowseNav();
}
function projectChecks(selected){
  const projects=assignableCohorts();
  if(!projects.length) return '<p class="small-note">Aucune cohorte n’a l’état Images prêtes.</p>';
  const chosen=new Set(selected||[]);
  return projects.map(project=>`<label class="form-label"><span><input type="checkbox" name="projects" value="${escape(project.id)}" ${chosen.has(project.id)?'checked':''}> ${escape(project.name)} <small>${project.modality==='MR'?'IRM':'CT'}</small></span></label>`).join('');
}
async function renderAdmin(){
  state.users=await api('/api/users');
  const rows=state.users.map(user=>{
    const access=user.role==='admin'?'Toutes les cohortes':`<button data-user-cohorts="${escape(user.id)}">Cohortes</button>`;
    return `<tr><td>${escape(user.name)}</td><td>${escape(user.username)}</td><td>${escape(roleName(user.role))}</td><td>${access}</td></tr>`;
  }).join('');
  $('content').innerHTML=heading('Comptes','Création des radiologues et affectation des cohortes.','<button class="primary" data-action="add-user">Créer un radiologue</button>')+`<section class="table-panel"><table><thead><tr><th>Nom</th><th>Identifiant</th><th>Rôle</th><th>Accès</th></tr></thead><tbody>${rows}</tbody></table></section>`;
}
async function assignReader(caseId){state.users=await api('/api/users');showModal('Assigner un lecteur',`<form id="assign-form"><label class="form-label">Lecteur<select name="reader">${state.users.map(u=>`<option value="${u.id}">${escape(u.name)} / ${escape(roleName(u.role))}</option>`).join('')}</select></label><button class="primary">Assigner</button></form>`);$('assign-form').onsubmit=action(async event=>{event.preventDefault();await api(`/api/cases/${caseId}/assign`,{user_id:new FormData(event.target).get('reader')});$('modal').close();await refresh();toast('Lecteur assigné.');});}
function addUser(){showModal('Créer un radiologue',`<form id="user-form"><label class="form-label">Nom<input name="name" required maxlength="120"></label><label class="form-label">Identifiant<input name="username" required pattern="[a-z0-9][a-z0-9._-]{2,79}" autocomplete="off"></label><label class="form-label">Mot de passe temporaire<input name="password" type="password" required minlength="12" autocomplete="new-password"></label><label class="form-label">Rôle<select name="role"><option value="reviewer" selected>Radiologue</option><option value="junior_annotator">Annotateur</option><option value="senior_annotator">Annotateur senior</option><option value="admin">Administrateur</option></select></label>${projectChecks([])}<p class="small-note">Seules les cohortes à l’état Images prêtes peuvent être affectées. Transmettez le mot de passe en privé.</p><button class="primary">Créer le compte</button></form>`);$('user-form').onsubmit=action(async event=>{event.preventDefault();const form=new FormData(event.target);await api('/api/users',{name:form.get('name'),username:form.get('username'),password:form.get('password'),role:form.get('role'),projects:form.getAll('projects')});$('modal').close();await renderAdmin();toast('Compte créé.');});}
async function editCohorts(userId){
  const account=state.users.find(item=>item.id===userId);
  if(!account||account.role==='admin') return;
  showModal(`Cohortes de ${account.name}`,`<form id="cohort-form">${projectChecks(account.projects)}<p class="small-note">Décochez une cohorte pour la retirer de ce compte.</p><button class="primary">Enregistrer</button></form>`);
  $('cohort-form').onsubmit=action(async event=>{
    event.preventDefault();
    const chosen=new Set(new FormData(event.target).getAll('projects'));
    const current=new Set(account.projects||[]);
    for(const project of assignableCohorts()){
      const enabled=chosen.has(project.id);
      if(enabled===current.has(project.id)) continue;
      await api(`/api/projects/${project.id}/members/${userId}`,{enabled},'PUT');
      if(enabled) current.add(project.id); else current.delete(project.id);
    }
    $('modal').close();
    await renderAdmin();
    toast('Cohortes mises à jour.');
  });
}
function importImages(cohortItem=null, projectId=''){
  const cohorts=cohortProjects();
  if(!cohorts.length) return toast('Ouvrez d’abord un dataset.', true);
  const selected=projectId||state.project||cohorts[0].id;
  showModal('Importer des images',`<form id="import-form"><div id="import-live" hidden><h3 id="import-progress-title">Import</h3><p id="import-progress-detail"></p><p id="import-progress-percent" class="detection-percent">0 %</p><div class="detection-track" aria-hidden="true"><span id="import-progress-bar"></span></div><p id="import-progress-error" class="error" hidden></p></div><label class="form-label">Cohorte<select name="project_id">${projectOptions(false, selected)}</select></label><label class="form-label">Identifiant d’examen<input name="patient_id" maxlength="120" value="${escape(cohortItem?.patient_id||'')}" ${cohortItem?'readonly':''} placeholder="ex. COHORTE-012"></label>${cohortItem?`<input type="hidden" name="cohort_item_id" value="${cohortItem.id}">`:''}<div id="drop-zone" class="drop-zone">Déposez des fichiers DICOM, un dossier, une archive ZIP ou un volume NIfTI<label>Choisir des fichiers<input id="upload-files" type="file" multiple></label><label>Choisir un dossier<input id="upload-folder" type="file" multiple webkitdirectory></label><p id="file-count">Aucun fichier</p></div><p class="small-note">Le dépôt depuis le navigateur est limité à 256 Mo.</p><label class="form-label">Dossier des images<input id="local-path" value="" placeholder="C:\\Users\\...\\NIFTI" spellcheck="false"></label><div id="local-status" class="small-note">Indiquez le dossier sur cet ordinateur, puis affichez les examens. Rien n’est recopié dans data.</div><label class="form-label"><span><input name="deidentified" type="checkbox" required> Ces images sont dé-identifiées et autorisées pour cette cohorte.</span></label><button type="submit" id="import-local" class="primary">Choisir un patient</button><button type="submit" id="upload-submit">Importer la sélection</button></form>`);
  let files=[];
  function selectedFiles(list){files=[...list];$('file-count').textContent=`${files.length} fichier${files.length>1?'s':''}`;}
  $('upload-files').onchange=event=>selectedFiles(event.target.files);
  $('upload-folder').onchange=event=>{
    selectedFiles(event.target.files);
    const count=files.length;
    const tooBig=count>3000;
    showImportProgress('Dossier sélectionné', {
      percent:100,
      message:`${count} fichiers retenus.`,
      error:tooBig?'Ce dossier dépasse la limite du navigateur : 3 000 fichiers et 256 Mo. Indiquez son chemin dans Dossier des images, puis cliquez sur Choisir un patient.':'',
    });
  };
  const zone=$('drop-zone');zone.ondragover=event=>event.preventDefault();zone.ondrop=action(async event=>{event.preventDefault();const {collectDirectoryEntries}=await import('/import-files.mjs');const entries=[...event.dataTransfer.items].map(item=>item.webkitGetAsEntry?.()).filter(Boolean);if(entries.length){const result=await collectDirectoryEntries(entries);selectedFiles(result.map(item=>item.file));}else selectedFiles(event.dataTransfer.files);});
  $('import-form').onsubmit=action(async event=>{
    event.preventDefault();
    const submitter=event.submitter;
    if(submitter&&submitter.id==='upload-submit'){
      showImportProgress('Import de la sélection', {message:'Préparation de l’envoi…', percent:0});
      await wait(30);
      if(!files.length){
        paintImportProgress({message:'Aucun fichier sélectionné.', error:'Sélectionnez des images, ou choisissez un patient.'});
        throw new Error('Sélectionnez des images, ou choisissez un patient.');
      }
      if(files.length>3000){
        paintImportProgress({percent:100, message:`${files.length} fichiers retenus.`, error:'Cette sélection est trop grande pour le navigateur. Indiquez le chemin du dossier, puis cliquez sur Choisir un patient.'});
        throw new Error('Cette sélection est trop grande. Choisissez un patient et un temps.');
      }
      let bytes=0;
      for(let index=0;index<files.length;index++){
        bytes+=files[index].size;
        if(index%2000===0){
          paintImportProgress({percent:Math.round(index/files.length*10), message:`Vérification des fichiers… ${index} / ${files.length}`});
          await wait(0);
        }
      }
      if(bytes>256*1024*1024){
        paintImportProgress({percent:100, message:`${files.length} fichiers retenus.`, error:'Cette sélection dépasse 256 Mo. Indiquez le chemin du dossier, puis cliquez sur Choisir un patient.'});
        throw new Error('Cette sélection est trop grande. Choisissez un patient et un temps.');
      }
      const data=new FormData(event.target);
      if(!String(data.get('patient_id')||'').trim()) throw new Error('Indiquez un identifiant d’examen.');
      for(const file of files) data.append('files',file,file.webkitRelativePath||file.name);
      $('upload-submit').disabled=true;$('upload-submit').textContent='Import…';
      showImportProgress('Import de la sélection', {message:'Envoi des fichiers…', percent:0});
      try{
        await uploadImport(data, paintImportProgress);
        paintImportProgress({message:'Import terminé.', percent:100});
        closeImportProgress();
        $('modal').close();
        await refresh();
        toast('Images importées.');
      }catch(error){
        paintImportProgress({message:'L’import s’est arrêté.', error:error.message});
        throw error;
      }finally{if($('upload-submit')){$('upload-submit').disabled=false;$('upload-submit').textContent='Importer la sélection';}}
      return;
    }
    await loadPatientPicker(event.target);
  });
}

const platform=platformWorkspace({state,api,escape,showModal,action,toast,refresh,importImages});

$('content').addEventListener('click',action(async event=>{
  const button=event.target.closest('button');if(!button||button.dataset.platformAction)return;
  if(button.dataset.aiProject){
    const project=cohortProjects().find(item=>item.id===button.dataset.aiProject);
    showModal('AI segmentation',`<form id="ai-form"><p>TotalSegmentator va parcourir tous les examens CT de ${escape(project?.name||'cette cohorte')}. Chaque examen part seul sur un GPU Kaggle. Ses masques sont rangés dans la visionneuse dès le retour du calcul, avant l’examen suivant. Les masques déjà présents sont repris.</p><button class="primary">Lancer</button></form>`);
    $('ai-form').onsubmit=action(async event=>{
      event.preventDefault();
      const status=await api(`/api/projects/${button.dataset.aiProject}/ai-segmentation`,{});
      state.ai[button.dataset.aiProject]=status;
      $('modal').close();
      await renderCohorts();
      toast('Segmentation IA lancée.');
    });
    return;
  }
  if(button.dataset.project){state.project=button.dataset.project;state.status='';state.query='';return showTab('review');}
  if(button.dataset.browseProject)return browseDataset(button.dataset.browseProject);
  if(button.dataset.importProject)return importImages(null, button.dataset.importProject);
  if(button.dataset.deleteProject){
    const project=cohortProjects().find(item=>item.id===button.dataset.deleteProject);
    showModal('Supprimer la cohorte',`<form id="delete-cohort-form"><p>La cohorte <strong>${escape(project?.name||'cette cohorte')}</strong> est retirée, avec les examens ouverts et leurs annotations.</p><p>Le dataset reste dans Datasets exploitables. La cohorte pourra être rouverte ensuite.</p><button class="danger">Supprimer</button></form>`);
    $('delete-cohort-form').onsubmit=action(async event=>{
      event.preventDefault();
      await api(`/api/projects/${button.dataset.deleteProject}`,null,'DELETE');
      $('modal').close();
      if(state.project===button.dataset.deleteProject) state.project='';
      await refresh();
      toast('Cohorte supprimée. Le dataset est toujours dans Datasets exploitables.');
    });
    return;
  }
  if(button.dataset.begin){const row=await api(`/api/cases/${button.dataset.begin}/assign`,{});await refresh(false);return openAssignment(row.id);}
  if(button.dataset.open)return openAssignment(button.dataset.open);
  if(button.dataset.assign)return assignReader(button.dataset.assign);
  if(button.dataset.userCohorts)return editCohorts(button.dataset.userCohorts);
  if(button.dataset.adjudicate){const row=await api(`/api/assignments/${button.dataset.adjudicate}/adjudicate`,{});await refresh(false);return openAssignment(row.id);}
  if(button.dataset.approve){const row=state.data.assignments.find(a=>a.id===button.dataset.approve);showModal('Approuver cette lecture ?',`<form id="approve-form"><p>${escape(row.patient_id)} / ${escape(row.reader)}</p><label class="form-label"><span><input type="checkbox" required> J’ai revu le masque sur les coupes concernées.</span></label><button class="primary">Approuver</button></form>`);$('approve-form').onsubmit=action(async e=>{e.preventDefault();await api(`/api/lung/studies/${row.id}/approve`,{version:row.version,revision_id:row.revision_id,reviewed:true});$('modal').close();await refresh();toast('Lecture approuvée.');});return;}
  if(button.dataset.return){const row=state.data.assignments.find(a=>a.id===button.dataset.return);showModal('Renvoyer au radiologue',`<form id="return-form"><label class="form-label">Corrections demandées<input name="comment" required maxlength="1000"></label><button class="primary">Renvoyer</button></form>`);$('return-form').onsubmit=action(async e=>{e.preventDefault();await api(`/api/assignments/${row.id}/return`,{version:row.version,comment:new FormData(e.target).get('comment')});$('modal').close();await refresh();toast('Lecture renvoyée.');});return;}
  const actions={'add-user':addUser};if(actions[button.dataset.action])return actions[button.dataset.action]();
}));
$('navigation').addEventListener('click',action(async event=>{const button=event.target.closest('[data-tab]');if(button){if(button.dataset.tab!=='annotation')await refresh(false);await showTab(button.dataset.tab);}}));
$('modal-close').onclick=()=>$('modal').close();
$('back-worklist').onclick=action(async()=>{await refresh(false);await showTab('review');});
$('browse-menu').onclick=action(async()=>{
  if(!state.browse?.catalog) return;
  state.browse.panelOpen=!state.browse.panelOpen;
  if(state.browse.panelOpen){
    state.browse.expandedPatient=state.browse.expandedPatient||state.browse.patientId;
    if(state.browse.expandedPatient) await loadPatientSeg(state.browse.expandedPatient);
  }
  renderBrowseNav();
});
$('browse-panel').onclick=action(async event=>{
  const patient=event.target.closest('[data-browse-patient]');
  if(patient){
    const id=patient.dataset.browsePatient;
    state.browse.expandedPatient=state.browse.expandedPatient===id?'':id;
    if(state.browse.expandedPatient) await loadPatientSeg(id);
    renderBrowseNav();
    return;
  }
  const timepoint=event.target.closest('[data-browse-time]');
  if(timepoint) await openBrowsed({patient_id:timepoint.dataset.browseOwner, timepoint_id:timepoint.dataset.browseTime});
});
document.addEventListener('click', event=>{
  if(!state.browse?.panelOpen||event.target.closest('#browse-nav')) return;
  state.browse.panelOpen=false;
  renderBrowseNav();
});
$('refresh-assignment').onclick=action(async()=>{await refresh(false);await openAssignment(state.assignment.id);});
function huText(value){return Number(value).toLocaleString('fr-FR',{maximumFractionDigits:1});}
let detectionTimer=0;
let detectionSeen='';
let trackingTimer=0;
let trackingSeen='';
let trackingDismissed=false;
let longitudinalActive=false;
let followStored=false;
let detectionClock=null;
let detectionTick=0;
let detectionDismissed=false;
let detectionStatus=null;
function formatDuration(seconds){
  const total=Math.max(0,Math.floor(seconds));
  const hours=Math.floor(total/3600);
  const minutes=Math.floor(total%3600/60);
  const rest=total%60;
  const pad=value=>String(value).padStart(2,'0');
  return `${pad(hours)}:${pad(minutes)}:${pad(rest)}`;
}
function rememberClock(status){
  const frozen=status.state!=='running';
  if(typeof status.elapsed_s==='number') detectionClock={elapsed:status.elapsed_s, at:performance.now(), frozen};
  else if(!detectionClock) detectionClock={elapsed:0, at:performance.now(), frozen};
  else detectionClock.frozen=frozen;
}
function shownElapsed(){
  if(!detectionClock) return 0;
  if(detectionClock.frozen) return detectionClock.elapsed;
  return detectionClock.elapsed+(performance.now()-detectionClock.at)/1000;
}
function paintDetectionClock(){
  const node=$('detection-time');
  if(node) node.textContent=`Temps écoulé ${formatDuration(shownElapsed())}`;
}
function renderDetection(status){
  const running=status.state==='running';
  const titles={running:'Détection en cours',error:'Détection interrompue',cancelled:'Détection annulée',done:'Détection terminée'};
  $('detection-title').textContent=titles[status.state]||'Détection';
  $('detection-detail').textContent=status.detail||(running?'Préparation de l’examen…':'');
  const known=typeof status.percent==='number';
  const percent=known?Math.max(0,Math.min(100,Math.round(status.percent))):0;
  $('detection-percent').textContent=known?`${percent} %`:'Calcul en cours';
  $('detection-bar').style.width=known?`${percent}%`:'40%';
  const error=$('detection-error');
  error.hidden=!status.error;
  error.textContent=status.error||'';
  rememberClock(status);
  paintDetectionClock();
  const dice=$('detection-dice');
  if(!running && typeof status.dice==='number'){
    dice.hidden=false;
    dice.textContent=`Score Dice ${status.dice.toLocaleString('fr-FR',{minimumFractionDigits:2,maximumFractionDigits:2})}`;
  }else{dice.hidden=true;dice.textContent='';}
  const cancel=$('detection-cancel');
  if(cancel){cancel.hidden=!running;cancel.disabled=false;}
  window.clearInterval(detectionTick);
  if(running) detectionTick=window.setInterval(paintDetectionClock,1000);
}
function openDetection(status){
  detectionDismissed=false;
  if(!$('detection-dialog').open) $('detection-dialog').showModal();
  renderDetection(status);
}
function hideDetection(){
  window.clearInterval(detectionTick);
  if($('detection-dialog').open) $('detection-dialog').close();
}
function closeDetection(){
  detectionDismissed=true;
  hideDetection();
}
function detectionButtons(){
  return ['assignment-detect','assignment-detect-local','assignment-detect-kaggle'].map(id=>$(id)).filter(Boolean);
}
function setDetectMenu(open){
  const panel=$('detect-panel');
  const button=$('assignment-detect');
  if(!panel||!button) return;
  panel.hidden=!open;
  button.setAttribute('aria-expanded',open?'true':'false');
}
function workBusy(){
  return detectionRunning||trackingRunning;
}
function syncWorkButtons(){
  const busy=workBusy();
  for(const button of detectionButtons()) button.disabled=button.id==='assignment-detect'?trackingRunning:busy;
  const track=$('assignment-track');
  if(track) track.disabled=detectionRunning;
  const detect=$('assignment-detect');
  if(detect&&detectionRunning) detect.title='Afficher la détection en cours';
}
function showDetection(status){
  detectionStatus=status;
  detectionRunning=status.state==='running';
  if(detectionRunning) setDetectMenu(false);
  for(const button of detectionButtons()){
    if(button.id!=='assignment-detect') button.title=status.error||status.detail||button.dataset.title||'';
  }
  syncWorkButtons();
}
async function watchDetection(id){
  window.clearTimeout(detectionTimer);
  if(!state.assignment||state.assignment.id!==id) return;
  try{
    const status=await api(`/api/studies/${id}/autoseg`);
    if(state.assignment?.id!==id) return;
    showDetection(status);
    if(status.state==='running'){
      detectionTimer=window.setTimeout(()=>watchDetection(id),1500);
      if(!detectionDismissed) openDetection(status);
      else if($('detection-dialog').open) renderDetection(status);
    }
    if(['done','error','cancelled'].includes(status.state)&&$('detection-dialog').open) renderDetection(status);
    if(status.state==='cancelled'&&detectionSeen==='running') toast('Détection annulée.');
    if(status.state==='done'){
      $('viewer').contentWindow?.postMessage({type:'oncometra:load-organs',seeded:!!status.seeded},location.origin);
      if(detectionSeen==='running') toast(status.detail||'Organes affichés. Maintenez 3 secondes sur un organe pour ne garder que lui.');
    }
    if(status.state==='error'&&detectionSeen==='running'&&status.error) toast(status.error,true);
    detectionSeen=status.state;
  }catch(error){
    if(state.assignment?.id===id) for(const button of detectionButtons()) button.title=error.message;
  }
}
function startDetection(device){
  return action(async()=>{
    if(!state.assignment||workBusy()) return;
    setDetectMenu(false);
    const detail=device==='kaggle'?'Préparation de l’envoi vers un GPU Kaggle…':'Préparation de la détection locale…';
    openDetection({state:'running', detail, percent:1, elapsed_s:0});
    const status=await api(`/api/studies/${state.assignment.id}/autoseg`,{device});
    showDetection(status);
    openDetection(status);
    watchDetection(state.assignment.id);
  });
}
$('assignment-detect').onclick=()=>{
  if(detectionRunning){
    openDetection(detectionStatus||{state:'running', detail:'Détection en cours…'});
    return;
  }
  if($('assignment-detect').disabled) return;
  setDetectMenu($('detect-panel').hidden);
};
$('assignment-detect-local').onclick=startDetection('cpu');
$('assignment-detect-kaggle').onclick=startDetection('kaggle');
document.addEventListener('click',event=>{
  const menu=$('detect-menu');
  if(menu&&!menu.contains(event.target)) setDetectMenu(false);
});
let trackingClock=null;
let trackingTick=0;
function rememberTrackingClock(status){
  const frozen=status.state!=='running';
  if(typeof status.elapsed_s==='number') trackingClock={elapsed:status.elapsed_s, at:performance.now(), frozen};
  else if(!trackingClock) trackingClock={elapsed:0, at:performance.now(), frozen};
  else trackingClock.frozen=frozen;
}
function paintTrackingClock(){
  const node=$('tracking-time');
  if(!node||!trackingClock) return;
  const seconds=trackingClock.frozen?trackingClock.elapsed:trackingClock.elapsed+(performance.now()-trackingClock.at)/1000;
  node.textContent=`Temps écoulé ${formatDuration(seconds)}`;
}
function renderTracking(status){
  const running=status.state==='running';
  const titles={running:'Suivi en cours',error:'Suivi interrompu',done:'Suivi terminé'};
  $('tracking-title').textContent=titles[status.state]||'Suivi des lésions';
  $('tracking-detail').textContent=status.detail||(running?'Préparation du suivi…':'');
  const known=typeof status.percent==='number';
  const percent=known?Math.max(0,Math.min(100,Math.round(status.percent))):0;
  $('tracking-percent').textContent=known?`${percent} %`:'Calcul en cours';
  $('tracking-bar').style.width=known?`${percent}%`:'40%';
  rememberTrackingClock(status);
  paintTrackingClock();
  window.clearInterval(trackingTick);
  if(running) trackingTick=window.setInterval(paintTrackingClock,1000);
  const error=$('tracking-error');
  error.hidden=!status.error;
  error.textContent=status.error||'';
  const table=$('tracking-table');
  const rows=(status.lesions||[]).map(item=>`<tr><td>${escape(item.time_id)}</td><td>${escape(item.lesion_id)}</td><td>${escape(item.status)}</td><td>${item.volume_cm3??'—'}</td><td>${item.long_axis_axial_mm??'—'}</td><td>${item.hu_mean??'—'}</td><td>${item.couinaud??'—'}</td></tr>`).join('');
  table.hidden=running||!status.lesions;
  table.innerHTML=rows?`<table><thead><tr><th>Date</th><th>N°</th><th>Statut</th><th>Volume cm³</th><th>Axe axial mm</th><th>UH</th><th>Couinaud</th></tr></thead><tbody>${rows}</tbody></table>`:'';
  if(!running&&status.lesions&&!rows){
    table.hidden=false;
    table.innerHTML='<p>Aucune lésion hépatique sur les examens détectés.</p>';
  }
}
function openTracking(status){
  trackingRunning=status.state==='running';
  syncWorkButtons();
  if(trackingDismissed){
    if($('tracking-dialog').open) renderTracking(status);
    return;
  }
  if(!$('tracking-dialog').open) $('tracking-dialog').showModal();
  renderTracking(status);
}
function hideTracking(){
  trackingDismissed=true;
  window.clearInterval(trackingTick);
  if($('tracking-dialog').open) $('tracking-dialog').close();
}
async function watchTracking(id){
  window.clearTimeout(trackingTimer);
  if(!state.assignment||state.assignment.id!==id) return;
  try{
    const status=await api(`/api/studies/${id}/lesion-tracking`);
    if(state.assignment?.id!==id) return;
    openTracking(status);
    if(status.state==='running') trackingTimer=window.setTimeout(()=>watchTracking(id),1500);
    if(status.stored){followStored=true;setTrackLabel();}
    if(status.state==='done'&&trackingSeen==='running'){
      followStored=true;
      setTrackLabel();
      toast(status.detail||'Suivi terminé.');
      enterFollowMode().catch(error=>toast(error.message,true));
    }
    if(status.state==='error'&&trackingSeen==='running'&&status.error) toast(status.error,true);
    trackingSeen=status.state;
  }catch(error){
    if(state.assignment?.id===id) $('assignment-track').title=error.message;
  }
}
function setTrackLabel(){
  const button=$('assignment-track');
  if(!button) return;
  button.textContent=followStored?'Suivi lésions':'Suivre';
}
async function rememberStoredTracking(id){
  try{
    const status=await api(`/api/studies/${id}/lesion-tracking`);
    if(state.assignment?.id!==id) return;
    followStored=!!status.stored;
  }catch{
    if(state.assignment?.id!==id) return;
    followStored=false;
  }
  setTrackLabel();
}
function setFollowMode(active){
  longitudinalActive=active;
  const button=$('assignment-track');
  if(!button) return;
  button.classList.toggle('active',active);
  button.setAttribute('aria-pressed',active?'true':'false');
  button.title=active?'Revenir aux vues axiale, coronale et sagittale.':'Affiche le suivi longitudinal des lésions, une date par panneau.';
  setTrackLabel();
}
function exitFollowMode(){
  if(!longitudinalActive) return;
  $('viewer').contentWindow?.postMessage({type:'oncometra:longitudinal',enter:false},location.origin);
  setFollowMode(false);
}
async function enterFollowMode(){
  if(!state.assignment) return;
  const bundle=await api(`/api/studies/${state.assignment.id}/longitudinal`);
  const frame=$('viewer').contentWindow;
  if(!frame) throw new Error('La visionneuse n’est pas ouverte.');
  frame.postMessage({type:'oncometra:longitudinal',enter:true,bundle},location.origin);
  followStored=true;
  setFollowMode(true);
  hideTracking();
}
function startTracking(){
  return action(async()=>{
    if(!state.assignment||detectionRunning) return;
    setDetectMenu(false);
    if(longitudinalActive){exitFollowMode();return;}
    trackingDismissed=false;
    if(trackingRunning){
      const status=await api(`/api/studies/${state.assignment.id}/lesion-tracking`);
      openTracking(status);
      watchTracking(state.assignment.id);
      return;
    }
    try{await enterFollowMode();return;}catch(error){if(!['Aucun suivi enregistré pour ce patient.','Le suivi existe, mais aucun examen n’est ouvert pour l’afficher.','Le suivi existe, mais aucune image de ces examens n’est disponible.','Le suivi enregistré n’a pas de position recalée.'].includes(error.message)) throw error;}
    openTracking({state:'running',detail:'Préparation du suivi…',percent:4,elapsed_s:0,lesions:[]});
    try{
      const status=await api(`/api/studies/${state.assignment.id}/lesion-tracking`,{});
      openTracking(status);
      watchTracking(state.assignment.id);
    }catch(error){
      trackingRunning=false;
      syncWorkButtons();
      hideTracking();
      throw error;
    }
  });
}
$('import-progress-close').onclick=closeImportProgress;
$('detection-close').onclick=closeDetection;
$('tracking-close').onclick=hideTracking;
$('assignment-track').onclick=startTracking();
$('detection-cancel').onclick=action(async()=>{
  if(!state.assignment) return;
  $('detection-cancel').disabled=true;
  const status=await api(`/api/studies/${state.assignment.id}/autoseg/cancel`,{});
  showDetection(status);
  renderDetection(status);
  watchDetection(state.assignment.id);
});
$('assignment-organs').onclick=action(async()=>{
  if(!state.assignment) return;
  const result=await api(`/api/studies/${state.assignment.id}/organs`);
  const rows=(result.organs||[]).map(item=>`<tr><td>${escape(item.label)}</td><td>${item.volume_mm3>=1000?`${(item.volume_mm3/1000).toLocaleString('fr-FR',{maximumFractionDigits:1})} cm³`:`${Math.round(item.volume_mm3).toLocaleString('fr-FR')} mm³`}</td><td>${huText(item.hu_mean)}</td><td>${huText(item.hu_median)}</td><td>${huText(item.hu_std)}</td><td>${huText(item.hu_min)}</td><td>${huText(item.hu_max)}</td><td>${huText(item.hu_p05)}</td><td>${huText(item.hu_p95)}</td></tr>`).join('');
  showModal('Organes et HU',`<p class="small-note">${escape(result.cancer||'')} · ${escape(result.tumor_note||'Les valeurs sont en unités Hounsfield, calculées dans chaque organe.')}</p><div class="table-scroll organs-table"><table><thead><tr><th>Organe</th><th>Volume</th><th>Moyenne</th><th>Médiane</th><th>Écart-type</th><th>Min</th><th>Max</th><th>P5</th><th>P95</th></tr></thead><tbody>${rows||'<tr><td colspan="9">Aucun organe mesuré.</td></tr>'}</tbody></table></div>`);
});
$('assignment-guidelines').onclick=()=>showModal(`Protocole / version ${state.assignment.project_version||'—'}`,`<div class="guideline-copy">${escape(state.assignment.guidelines||'Aucun protocole enregistré pour cette lecture.')}</div>`);
window.addEventListener('message',action(async event=>{
  if(event.origin!==location.origin||event.source!==$('viewer').contentWindow) return;
  if(event.data?.type==='oncometra:longitudinal-state'){setFollowMode(!!event.data.active);return;}
  if(event.data?.type!=='oncometra:annotation-updated') return;
  await refresh(false);
  const row=state.data.assignments.find(a=>a.id===event.data.studyId);
  if(row&&row.id===state.assignment?.id) state.assignment=row;
}));
$('logout').onclick=action(async()=>{await api('/api/auth/logout',{});$('viewer').src='about:blank';showLogin();});
$('login-form').onsubmit=async event=>{event.preventDefault();$('login-error').textContent='';try{state.user=await api('/api/auth/login',Object.fromEntries(new FormData(event.target)));event.target.reset();await boot();}catch(error){$('login-error').textContent=error.message;}};
async function boot(){
  state.user=await api('/api/auth/me');
  $('login-screen').hidden=true;$('workspace').hidden=false;
  $('user-name').textContent=state.user.name;
  $('user-role').textContent=roleName(state.user.role);
  $('user-avatar').textContent=state.user.name.split(/\s+/).filter(Boolean).map(part=>part[0]).join('').slice(0,2).toUpperCase()||'U';
  document.querySelectorAll('[data-admin]').forEach(el=>el.hidden=state.user.role!=='admin');
  if(state.user.role==='admin'){if(!['datasets','cohorts','review','admin','annotation'].includes(state.tab))state.tab='datasets';}
  else if(!['cohorts','review','annotation'].includes(state.tab))state.tab='cohorts';
  await refresh();
}
boot().catch(error=>{showLogin();if(error.message!=='Sign in to continue')$('login-error').textContent=error.message;});
