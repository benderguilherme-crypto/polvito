// Le DOM reçoit du texte uniquement : ni HTML de modèle ni JSON affiché.
const $ = (id) => document.getElementById(id);
let state, lastRevision = -1, initialized = false, sending = false, disconnected = false, stopped = false;
let catalogSignature = '', mode = null, planId = null, selectionDirty = false;
// Mode « Modifier un projet » : la session Potato du projet garde l'état ; ici, affichage et décisions.
let workMode = false, workRevision = -1, workShown = null, recentSignature = '';
const selected = () => [...document.querySelectorAll('#models input:checked')].map(x => x.value);
const busy = () => state && (state.connections_checking || ['preparing', 'running'].includes(state.phase));
function error(text) { $('error').textContent = text; $('error').hidden = !text; }
async function api(path, data) {
  const response = await fetch('/api/' + path, data === undefined ? {signal: AbortSignal.timeout(5000)} : {
    signal: AbortSignal.timeout(10000),
    method: 'POST', headers: {'Content-Type': 'application/json'}, body: JSON.stringify(data)
  });
  const value = await response.json();
  if (!response.ok) throw new Error(value.error || 'La connexion au service local a échoué.');
  return value;
}
function count() { $('count').textContent = selected().length + ' sélectionné(s)'; }
function selectionChanged() {
  count();
  if (state && state.phase === 'confirmation') {
    selectionDirty = true; $('confirm').disabled = true;
    $('consent').checked = false; $('paid').checked = false;
    error('Votre sélection a changé. Envoyez votre demande pour préparer un nouveau plan.');
  }
}
// La fraîcheur est recalculée à chaque contrôle HTTP, même sans nouvel événement.
function renderSteps() {
  $('steps').replaceChildren();
  state.steps.forEach(step => {
    const row = document.createElement('li'), detail = document.createElement('span');
    row.textContent = (step.status === 'completed' ? '✓ ' : step.status === 'running' && busy() ? '◉ ' : '! ') + step.label;
    const elapsed = Number.isFinite(step.elapsed_seconds) ? Math.floor(step.elapsed_seconds) + ' s écoulées' : '';
    const limit = Number.isFinite(step.timeout_seconds) ? 'limite ' + step.timeout_seconds + ' s' : '';
    const stale = step.last_checked_at && Date.now() / 1000 - step.last_checked_at > 5;
    const status = step.status === 'running' && busy() ? (stale ? 'état du processus non confirmé récemment' : 'processus actif, réponse attendue') :
      step.status === 'stopping' ? 'limite atteinte, arrêt demandé' : step.status === 'stop_unconfirmed' ? 'arrêt non confirmé' :
      step.error_code === 'timeout' ? 'interrompu par Polvito : délai dépassé' : step.status !== 'completed' ? 'interrompu' : 'réponse reçue';
    detail.textContent = [step.model, step.files + ' fichier(s) reçus', elapsed, limit, status].filter(Boolean).join(' — ');
    row.append(detail); $('steps').append(row);
  });
}
function render(next) {
  const previousPhase = state && state.phase;
  state = next;
  const signature = JSON.stringify([state.mode, state.models]);
  if (!initialized || signature !== catalogSignature) {
    const choice = initialized && mode === state.mode ? selected() : (state.selected || []);
    $('project').textContent = state.project;
    $('mode').textContent = state.mode === 'demo' ? 'Démonstration sans frais' : 'Modèles réels';
    $('note').textContent = state.mode === 'demo' ? 'Modèles simulés. Aucun appel payant. Votre projet reste intact.' : 'Après votre accord, les données autorisées peuvent être transmises aux fournisseurs IA externes sélectionnés. Appels potentiellement payants.';
    $('privacy').textContent = state.mode === 'demo' ? 'Démonstration locale, sans envoi aux fournisseurs IA.' : 'Service local ; données autorisées transmises aux fournisseurs IA externes après votre accord.';
    $('models').replaceChildren();
    state.models.forEach((model) => {
      const label = document.createElement('label'); label.className = 'model';
      const input = document.createElement('input'); input.type = 'checkbox'; input.value = model.id;
      input.checked = choice.includes(model.id); input.addEventListener('change', selectionChanged);
      const text = document.createElement('span'), name = document.createElement('strong'), detail = document.createElement('small');
      name.textContent = model.label || model.model;
      detail.textContent = state.mode === 'demo' ? 'Exécutant simulé' :
        (model.provider || model.family || '') + ' · ' + (model.qualification_label || 'Qualification à vérifier') +
        '\n' + (model.connection?.label || 'Connexion non vérifiée');
      text.append(name, detail); label.append(input, text); $('models').append(label);
    }); initialized = true; catalogSignature = signature; mode = state.mode; count();
  }
  $('mode-controls').hidden = !state.modes;
  $('execution-mode').value = workMode ? 'work' : state.mode;
  $('execution-mode').disabled = busy() || sending;
  [...$('execution-mode').options].forEach(option => option.disabled = !(state.modes || []).includes(option.value));
  $('check-connections').hidden = state.mode !== 'live';
  $('check-connections').disabled = busy() || sending;
  $('connection-status').textContent = state.mode === 'demo' ? '' : state.connections_checking ?
    'Vérification des sessions en cours, sans génération…' : 'Ces contrôles ne valident ni le quota ni l’accès effectif au modèle. Un essai réel demande votre accord.';
  $('send').disabled = busy() || sending; $('prompt').disabled = busy(); $('stop').disabled = busy();
  document.querySelectorAll('#models input, #paths').forEach(e => e.disabled = busy());
  $('connection').textContent = 'Connecté';
  renderSteps();
  if (state.revision === lastRevision) return renderWork();
  lastRevision = state.revision;
  if (planId !== (state.plan?.id || null)) {
    planId = state.plan?.id || null; selectionDirty = false;
    $('consent').checked = false; $('paid').checked = false; $('confirm').disabled = false;
  }
  const nearBottom = $('scroll').scrollHeight - $('scroll').scrollTop - $('scroll').clientHeight < 160;
  $('welcome').hidden = state.messages.length > 1;
  state.messages.forEach(message => {
    if (document.getElementById(message.id)) return;
    const article = document.createElement('article'); article.id = message.id; article.className = 'message ' + message.role;
    const author = document.createElement('div'), text = document.createElement('div');
    author.className = 'author'; author.textContent = message.role === 'user' ? 'Vous' : 'Polvito';
    text.className = 'text'; text.textContent = message.text; article.append(author, text); $('messages').append(article);
  });
  $('confirmation').hidden = state.phase !== 'confirmation';
  if (state.plan) {
    $('scope').textContent = 'Projet : ' + state.workspace + '\nPérimètre : ' + state.plan.paths.join(', ') + '\nMéthode : ' + state.plan.title + '\nAppels prévus : ' + state.plan.calls;
    $('paid-label').hidden = state.mode !== 'live';
  }
  const labels = {preparing: 'Préparation de la copie isolée', running: 'Exécution observée', finished: 'Parcours terminé', blocked: 'Exécution bloquée'};
  $('progress').hidden = !labels[state.phase]; $('phase').textContent = labels[state.phase] || '';
  if (!workMode && (nearBottom || state.phase === 'confirmation' || (['preparing', 'running'].includes(previousPhase) && ['finished', 'blocked'].includes(state.phase)))) {
    requestAnimationFrame(() => $('scroll').scrollTo({top: $('scroll').scrollHeight, behavior: 'instant'}));
  }
  renderWork();
}
function workBusy() { const w = state && state.work; return !!(w && w.workspace && !w.closed && w.busy); }
function renderWork() {
  const work = state.work;
  $('work-controls').hidden = !workMode; $('analysis-controls').hidden = workMode;
  $('work').hidden = !workMode;
  if (workMode) { $('messages').hidden = true; $('confirmation').hidden = true; $('progress').hidden = true; }
  else { $('messages').hidden = false; $('space-hint').textContent = 'Analyse en lecture seule'; return; }
  $('space-hint').textContent = 'Modification vérifiée, appliquée après votre approbation';
  if (!work) return;
  const open = !!work.workspace && !work.closed;
  $('welcome').hidden = open || work.messages.length > 0;
  $('project').textContent = work.project ? work.project + (work.closed ? ' (session fermée)' : '') : 'Aucun projet ouvert';
  $('mode').textContent = 'Modifier un projet';
  $('note').textContent = 'Rien n’est lancé ni écrit dans le projet sans votre décision explicite.';
  $('prompt').placeholder = open ? 'Décrivez la modification ou posez une question sur le résultat…' : 'Ouvrez d’abord un projet à gauche.';
  $('prompt').disabled = !open || work.busy; $('send').disabled = !open || work.busy || sending;
  $('work-open').disabled = workBusy(); $('stop').disabled = workBusy() || busy();
  const signature = JSON.stringify(work.recent || []);
  if (signature !== recentSignature) {
    recentSignature = signature; $('work-recent').replaceChildren();
    (work.recent || []).forEach(path => { const o = document.createElement('option'); o.value = path; $('work-recent').append(o); });
    if (!$('work-path').value && work.recent && work.recent.length) $('work-path').value = work.recent[0];
  }
  if (work.revision === workRevision && workShown === work.workspace) return;
  const nearBottom = $('scroll').scrollHeight - $('scroll').scrollTop - $('scroll').clientHeight < 200;
  if (workShown !== work.workspace) { $('work-messages').replaceChildren(); workShown = work.workspace; }
  workRevision = work.revision;
  work.messages.forEach(message => {
    let article = document.getElementById('w-' + message.id);
    if (!article) {
      article = document.createElement('article'); article.id = 'w-' + message.id; article.className = 'message ' + message.role;
      const author = document.createElement('div'); author.className = 'author'; author.textContent = message.role === 'user' ? 'Vous' : 'Polvito';
      const text = document.createElement('div'); text.className = 'text';
      const data = document.createElement('pre'); data.className = 'data'; data.hidden = true;
      article.append(author, text, data); $('work-messages').append(article);
    }
    article.children[1].textContent = message.text;
    article.children[2].textContent = message.data || ''; article.children[2].hidden = !message.data;
  });
  $('work-progress').hidden = !work.progress.length;
  $('work-busy').textContent = work.busy ? '— Polvito travaille…' : '';
  $('work-log').textContent = work.progress.slice(-300).join('\n');
  const pending = work.pending;
  $('work-question').hidden = !pending;
  if (pending) {
    $('work-question-text').textContent = pending.question;
    $('work-approve').textContent = pending.buttons[0]; $('work-refuse').textContent = pending.buttons[1];
    $('work-consents').hidden = !pending.launch;
    if ($('work-question').dataset.token !== pending.token) { $('work-consent').checked = false; $('work-paid').checked = false; $('work-question').dataset.token = pending.token; }
    const review = work.review; $('work-review').hidden = !review;
    if (review) {
      $('work-files').replaceChildren();
      [['créé', review.files.created], ['modifié', review.files.modified], ['supprimé', review.files.deleted]].forEach(([label, paths]) => paths.forEach(path => {
        const li = document.createElement('li'); li.textContent = label + ' : ' + path; $('work-files').append(li); }));
      const passed = review.tests.filter(t => t.verdict === 'passed').length;
      $('work-tests').textContent = 'Tests du projet : ' + passed + '/' + review.tests.length + ' recettes réussies' +
        (review.tests.length ? ' (' + review.tests.map(t => t.recipe + (t.summary ? ' : ' + t.summary : '')).join(' ; ') + ')' : '') + '.';
      $('work-verification').textContent = 'Rédigé par ' + review.writer + '. Vérification indépendante : ' + review.reviewer + ', verdict ' + (review.review_verdict || 'absent') + (review.independent ? '.' : ' — non indépendante.');
      $('work-diff').textContent = review.diff + (review.diff_truncated ? '\n[… diff tronqué : potato report]' : '');
    }
  }
  if (nearBottom || pending) requestAnimationFrame(() => $('scroll').scrollTo({top: $('scroll').scrollHeight, behavior: 'instant'}));
}
async function workAnswer(approve) {
  const pending = state.work && state.work.pending; if (!pending) return;
  if (approve && pending.launch && !($('work-consent').checked && $('work-paid').checked)) return error('Cochez les deux accords avant d’autoriser ce lancement.');
  $('work-approve').disabled = $('work-refuse').disabled = true; error('');
  try { render(await api('work/answer', {token: pending.token, approve, consent: $('work-consent').checked, paid: $('work-paid').checked})); }
  catch(e) { error(e.message); } finally { $('work-approve').disabled = $('work-refuse').disabled = false; }
}

$('composer').addEventListener('submit', async event => {
  event.preventDefault();
  if (workMode) {
    if (workBusy() || sending || !$('prompt').value.trim()) return;
    sending = true; $('send').disabled = true; error('');
    try { const next = await api('work/message', {text: $('prompt').value}); $('prompt').value = ''; render(next); }
    catch(e) { error(e.message); } finally { sending = false; }
    return;
  }
  if (busy() || sending || !$('prompt').value.trim()) return;
  sending = true; $('send').disabled = true; error('');
  try {
    const next = await api('message', {text: $('prompt').value, models: selected(), paths: $('paths').value.split('\n').map(s => s.trim()).filter(Boolean)});
    $('prompt').value = ''; $('consent').checked = false; $('paid').checked = false; render(next);
    $('scroll').scrollTop = $('scroll').scrollHeight;
  } catch(e) { error(e.message); }
  finally { sending = false; $('send').disabled = busy(); }
});
$('prompt').addEventListener('keydown', e => { if (e.key === 'Enter' && !e.shiftKey && !e.isComposing) { e.preventDefault(); $('composer').requestSubmit(); } });
$('example').addEventListener('click', () => { $('prompt').value = 'Analyse mon projet et trouve les problèmes importants.'; $('prompt').focus(); });
$('confirm').addEventListener('click', async () => {
  if (selectionDirty) return error('Envoyez votre demande pour actualiser le plan.');
  if (!$('consent').checked) return error('Cochez l’autorisation de lecture avant de lancer l’analyse.');
  $('confirm').disabled = true; error('');
  try { render(await api('confirm', {plan_id: state.plan.id, consent: $('consent').checked, paid: $('paid').checked})); }
  catch(e) { error(e.message); } finally { $('confirm').disabled = false; }
});
$('work-approve').addEventListener('click', () => workAnswer(true));
$('work-refuse').addEventListener('click', () => workAnswer(false));
$('work-open').addEventListener('click', async () => {
  $('work-open').disabled = true; error('');
  try { workRevision = -1; render(await api('work/open', {path: $('work-path').value})); }
  catch(e) { error(e.message); } finally { $('work-open').disabled = workBusy(); }
});
$('paths').addEventListener('input', selectionChanged);
$('execution-mode').addEventListener('change', async () => {
  workMode = $('execution-mode').value === 'work'; workRevision = -1; error('');
  if (workMode || $('execution-mode').value === state.mode) { lastRevision = -1; return render(state); }
  sending = true; $('execution-mode').disabled = true; error('');
  try { render(await api('mode', {mode: $('execution-mode').value})); }
  catch(e) { error(e.message); $('execution-mode').value = state.mode; }
  finally { sending = false; $('execution-mode').disabled = busy(); }
});
$('check-connections').addEventListener('click', async () => {
  $('check-connections').disabled = true; error('');
  try { render(await api('connections', {})); }
  catch(e) { error(e.message); }
  finally { $('check-connections').disabled = busy(); }
});
$('toggle').addEventListener('click', () => { const open = document.body.classList.toggle('show-models'); $('toggle').setAttribute('aria-expanded', String(open)); });
$('stop').addEventListener('click', async () => {
  try {
    await api('stop', {}); stopped = true; $('mode').textContent = 'Service arrêté';
    $('prompt').disabled = true; $('send').disabled = true; $('stop').disabled = true;
    $('confirmation').hidden = true; $('progress').hidden = true;
    error('Service arrêté. Pour revenir, double-cliquez sur « Ouvrir Polvito.command ». Les journaux sont conservés.');
  } catch(e) { error(e.message); }
});
async function start() {
  const token = location.hash.slice(1); history.replaceState(null, '', '/');
  try { if (token) await api('access', {token}); render(await api('state')); }
  catch(e) { error(e.message); $('mode').textContent = 'Accès privé'; return; }
  async function poll() {
    if (stopped) return;
    try { const next = await api('state'); if (disconnected) { lastRevision = -1; error(''); } render(next); disconnected = false; }
    catch(e) {
      disconnected = true; $('connection').textContent = 'Connexion perdue'; $('phase').textContent = 'État non vérifiable : connexion au service perdue';
      document.querySelectorAll('#steps li span').forEach(e => e.textContent = e.textContent.replace(' — en cours', ' — état actuel inconnu'));
      error('Le service local ne répond plus. L’état d’exécution ne peut pas être confirmé. Rouvrez Polvito si nécessaire.');
    }
    setTimeout(poll, 600);
  }
  setTimeout(poll, 600);
}
start();
