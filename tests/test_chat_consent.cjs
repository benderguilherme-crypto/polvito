// Vérifie les textes et la visibilité du consentement avec le vrai rendu, sans serveur.
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');
const source = fs.readFileSync(path.join(__dirname, '../chat_ui/app.js'), 'utf8');
const html = fs.readFileSync(path.join(__dirname, '../chat_ui/index.html'), 'utf8');
const label = html.match(/<label id="paid-label"[\s\S]*?<\/label>/)[0];
assert.match(label, /transmission de ma demande, du contenu des fichiers autorisés/);
assert.match(label, /historique autorisé et des résultats intermédiaires/);
assert.match(label, /fournisseurs IA externes des modèles sélectionnés/);
assert.match(label, /quitter mon ordinateur.*payants/);
assert.doesNotMatch(label, /checked/);
assert.doesNotMatch(html, /Sur votre ordinateur uniquement/);
const elements = new Map();
function element(id) {
  if (!elements.has(id)) elements.set(id, {
    textContent: '', hidden: false, options: [{value: 'demo'}, {value: 'live'}],
    checked: false, scrollHeight: 0, scrollTop: 0, clientHeight: 0,
    replaceChildren() {}, append() {}, scrollTo() {},
  });
  return elements.get(id);
}
const context = {
  state: undefined, initialized: false, mode: null, planId: null, catalogSignature: '',
  lastRevision: -1, selectionDirty: false, sending: false,
  workMode: false, workRevision: -1, workShown: null, recentSignature: '',
  $: element, selected: () => [], count() {}, busy: () => false, renderSteps() {},
  document: {querySelectorAll: () => [], getElementById: () => null},
  requestAnimationFrame: fn => fn(),
};
vm.createContext(context);
vm.runInContext(source.slice(source.indexOf('function render(next)'), source.indexOf("$('composer').addEventListener")), context);
for (const [index, mode] of ['demo', 'live', 'demo'].entries()) {
  context.next = {mode, modes: ['demo', 'live'], models: [], selected: [], steps: [],
    revision: index, project: 'project', workspace: '/authorized', messages: [],
    phase: 'confirmation', plan: {id: 'plan-' + index, paths: ['index.html'], title: 'Analyse', calls: 4}};
  vm.runInContext('render(next)', context);
  assert.equal(element('paid-label').hidden, mode !== 'live');
  assert.equal(element('paid').checked, false);
  assert.match(element('privacy').textContent, mode === 'live' ? /transmises aux fournisseurs IA externes après votre accord/ : /sans envoi aux fournisseurs IA/);
  assert.match(element('note').textContent, mode === 'live' ? /Après votre accord.*fournisseurs IA externes/ : /Modèles simulés/);
}
console.log('Consentement : transmission externe explicite, accord non précoché, modes réel et simulé distincts.');
