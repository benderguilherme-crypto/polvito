// Reproduire le piège réel : un onglet actif peut appartenir à un espace masqué.
const assert = require('node:assert/strict');
const {test} = require('node:test');
const {reveal} = require('../scripts/orca_reveal.cjs');

test('révèle l’espace avant l’onglet et vérifie le chargement authentifié', async () => {
  let visibleWorkspace = 'previous';
  let selected = false;
  const calls = [];
  const client = {call: async (method, params) => {
    calls.push(method);
    assert.equal(params.worktree, 'path:/Potato avec espaces');
    if (method === 'worktree.activate') {
      assert.equal(params.navigation, 'host');
      visibleWorkspace = params.worktree;
      return {ok: true, result: {activated: true}};
    }
    if (method === 'browser.tabSwitch') {
      selected = visibleWorkspace === params.worktree && params.focus;
      return {ok: true, result: {browserPageId: params.page}};
    }
    return {ok: true, result: {result: JSON.stringify({ready: selected})}};
  }};
  await reveal(client, 'path:/Potato avec espaces', 'page-potato');
  assert.equal(selected, true);
  assert.deepEqual(calls, ['worktree.activate', 'browser.tabSwitch', 'browser.eval']);
});

test('ne poursuit pas après un refus d’activation', async () => {
  let calls = 0;
  await assert.rejects(reveal({call: async () => {
    calls++;
    return {ok: true, result: {activated: false}};
  }}, 'potato', 'page'), /workspace_not_activated/);
  assert.equal(calls, 1);
});

test('ne valide pas la sélection d’une autre page', async () => {
  await assert.rejects(reveal({call: async method => ({ok: true, result:
    method === 'worktree.activate' ? {activated: true} : {browserPageId: 'other'}})},
  'potato', 'page'), /browser_not_selected/);
});
