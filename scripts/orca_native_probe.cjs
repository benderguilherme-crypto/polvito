// Diagnostic en lecture seule : charge les contrats livrés avec ORCA.
// Aucun lancement de modèle, aucune connexion réseau, aucune écriture.
const assert = require('node:assert/strict');
const path = require('node:path');
const root = process.argv[2] ||
  '/Applications/Orca.app/Contents/Resources/app.asar.unpacked/out/shared';
const load = (file) => require(path.join(root, file));

try {
  const catalog = load('tui-agent-config.js');
  const chat = load('native-chat-agent-support.js');
  const rpc = load('rpc-contract/structured-agent-session-params.js');
  const api = load('plugins/plugin-host-api.js');
  const shell = load('plugins/plugin-panel-shell.js');

  // Le contrôle positif évite de confondre un contrat cassé et un refus ciblé.
  assert.equal(catalog.isTuiAgent('codex'), true);
  assert.equal(chat.isNativeChatSupportedAgent('codex'), true);
  assert.equal(rpc.CreateSupportParams.safeParse({
    worktree: 'potato-router', agent: 'codex'
  }).success, true);
  console.log('Contrôle positif : Codex reconnu par les trois contrats.');

  const supported = [
    catalog.isTuiAgent('potato'),
    chat.isNativeChatSupportedAgent('potato'),
    rpc.CreateSupportParams.safeParse({worktree: 'potato-router', agent: 'potato'}).success
  ];
  for (const [index, label] of ['Catalogue', 'Lecteur de conversation', 'Création de conversation'].entries()) {
    console.log(`${label} : Potato ${supported[index] ? 'accepté' : 'refusé'}.`);
  }
  console.log('Actions des panneaux : ' + api.PLUGIN_PANEL_ACTIONS.join(', ') + '.');
  console.log('Connexions des panneaux : ' +
    (shell.PLUGIN_PANEL_CSP.includes("connect-src 'none'") ? 'interdites' : 'politique à réexaminer') + '.');
  console.log(supported.some(Boolean)
    ? 'Le contrat a évolué : réexaminer les possibilités avant de conclure.'
    : 'Potato absent des contrats natifs inspectés ; aucun agent lancé.');
} catch (error) {
  console.error('Diagnostic incomplet : ' + error.message);
  process.exitCode = 1;
}
