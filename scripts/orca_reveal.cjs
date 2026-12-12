// ORCA sélectionne un onglet sans changer d’espace : activer les deux explicitement.
// Ce pont utilise uniquement le client local et les contrats de la version installée.
async function reveal(client, worktree, page) {
  const activated = await client.call('worktree.activate', {worktree, navigation: 'host'});
  if (activated.ok !== true || activated.result?.activated !== true) {
    throw new Error('workspace_not_activated');
  }
  const switched = await client.call('browser.tabSwitch', {worktree, page, focus: true});
  if (switched.ok !== true || switched.result?.browserPageId !== page) {
    throw new Error('browser_not_selected');
  }
  // Vérifier aussi le chargement et l’authentification de la vraie interface.
  const expression = `JSON.stringify({ready:document.title === 'Potato — Conversation' &&
    !!document.querySelector('#prompt') &&
    document.querySelectorAll('#models input').length > 0})`;
  const deadline = Date.now() + 10000;
  while (Date.now() < deadline) {
    const response = await client.call('browser.eval', {worktree, page, expression});
    if (response.ok !== true) throw new Error('browser_check_failed');
    if (JSON.parse(response.result.result).ready === true) return;
    await new Promise(resolve => setTimeout(resolve, 200));
  }
  throw new Error('conversation_not_ready');
}

module.exports = {reveal};
if (require.main === module) {
  const [root, worktree, page] = process.argv.slice(2);
  (async () => {
    const {RuntimeClient} = require(root + '/cli/runtime-client');
    const {WorktreeActivate} = require(root + '/shared/rpc-contract/worktree-params');
    WorktreeActivate.parse({worktree, navigation: 'host'});
    // Les variables d’environnement de connexion distante ne sont jamais héritées.
    const client = new RuntimeClient(undefined, 15000, null, null);
    await reveal(client, worktree, page);
    console.log('Conversation Potato chargée ; espace et onglet activés.');
  })().catch(error => {
    console.error('Affichage ORCA impossible : ' + error.message);
    process.exitCode = 1;
  });
}
