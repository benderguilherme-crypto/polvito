// Vérifie les textes du vrai rendu sans serveur, onglet ni modèle.
const assert = require('node:assert/strict');
const fs = require('node:fs');
const vm = require('node:vm');
const source = fs.readFileSync(require('node:path').join(__dirname, '../chat_ui/app.js'), 'utf8');
const start = source.indexOf('function renderSteps()');
const end = source.indexOf('function render(next)', start);
const rows = [];
const steps = {replaceChildren() { rows.length = 0; }, append(row) { rows.push(row); }};
const context = {
  state: {steps: []},
  busy: () => true,
  $: () => steps,
  document: {createElement() { return {textContent: '', append(child) { this.child = child; }}; }},
  Date, Number, Math,
};
vm.createContext(context);
vm.runInContext(source.slice(start, end), context);
function rendered(overrides = {}) {
  context.state.steps = [{status: 'running', label: 'Synthèse', model: 'Modèle local', files: 1,
    elapsed_seconds: 31, timeout_seconds: 600, last_checked_at: Date.now() / 1000, ...overrides}];
  vm.runInContext('renderSteps()', context);
  return rows[0].textContent + ' ' + rows[0].child.textContent;
}
assert.match(rendered(), /Synthèse.*31 s écoulées.*limite 600 s.*processus actif/);
assert.match(rendered({last_checked_at: Date.now() / 1000 - 10}), /état du processus non confirmé/);
assert.doesNotMatch(rendered({last_checked_at: Date.now() / 1000 - 10}), /processus actif/);
assert.match(rendered({status: 'stopping'}), /arrêt demandé/);
assert.match(rendered({status: 'failed', error_code: 'timeout'}), /interrompu par Polvito : délai dépassé/);
assert.match(rendered({status: 'stop_unconfirmed'}), /arrêt non confirmé/);
console.log('Progression : durée, limite, arrêt et état périmé correctement affichés.');
