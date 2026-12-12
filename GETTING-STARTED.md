# Getting started with Polvito

This guide assumes Polvito is installed and your team is defined
([INSTALL.md](INSTALL.md)). It walks through a first project, a first question and a
first code change.

> The program's messages are currently in French. The commands below are the same in
> every language.

## 1. Pick a project

Polvito works on a **Git repository** on your Mac. Start from a clean state: commit or
set aside your local changes first.

```bash
cd ~/projects/my-app
git status          # should show nothing to commit
```

Polvito reads the **last commit**, not your unsaved edits. Files that look like secrets
(`.env`, keys, credentials) are kept out of what models see.

## 2. Prepare the project (once)

Polvito only writes to a project that declares how to prove a change: usually the
command that runs its tests.

```bash
polvito setup --workspace .
```

This first step runs nothing. It reads the repository and proposes a verification:
exact commands, confinement (network off, temporary home folder), time limit, and the
content of `.potato/verification.json`. Each line says where the information comes
from (observed, declared, deduced or unknown).

If the proposal is right, confirm it with the fingerprint it shows:

```bash
polvito setup --workspace . --confirm <fingerprint>
```

The commands then run confined. If they pass, the file is written. Commit it yourself,
because runs read the committed configuration:

```bash
git add .potato/verification.json
git commit -m "chore: declare Potato verification" -- .potato/verification.json
```

For a project Polvito cannot read automatically, give the command explicitly:
`polvito setup --workspace . --command "python3 -m pytest"`.

## 3. Have a conversation

```bash
polvito session --workspace .
```

Write in plain language. A few examples:

- `How is the invoice total computed?`
- `Why does the export fail with an empty cart?`
- `Fix the rounding error in the discount calculation.`
- `Add a --json option to the list command.`

Before anything that calls a model, Polvito shows what it is about to do: the method,
the models chosen for each role, the number of calls and the budget. **Nothing runs
until you answer yes.** A typed "yes" only answers the question currently on screen.

The session is persistent: close it and reopen it later with the same command, and the
conversation, the last run and its context are still there. Use `--new` to start a
fresh conversation.

## 4. What happens during a code change

1. **Isolated copy.** The writer model works in a separate copy of your last commit,
   never in your folder.
2. **Official verification.** The commands from `.potato/verification.json` run in a
   confined environment. A model's own claims are not evidence.
3. **Independent review.** Another model reviews the result when your team has at least
   two distinct models.
4. **Delivery.** Only an approved result can reach your project. In the terminal
   session, the approved change is applied to your working tree at the end of the run;
   in the graphical interface, you review the files, the diff, the tests and the review
   first, then click "apply".
5. **Commit.** Committing is always a separate question. Polvito never pushes or
   deploys on its own.

If something is refused, the reason is shown with the next useful step.

## 5. One-shot commands

For a single request without a conversation:

```bash
polvito how "How does authentication work in this project?" --workspace .
polvito bug-fix "The total is wrong when the cart is empty" --workspace .
polvito feature "Add CSV export to the report page" --workspace .
```

Useful options: `--dry-run` (plan only, no model call), `--budget N` (fewer calls),
`--providers anthropic` (restrict this launch only).

## 6. Optional interfaces

- **ORCA conversation**: double-click `Ouvrir Polvito.command`, choose a mode, then
  either analyse a project or select "Modifier un projet" to request, review and apply
  a change.
- **Cockpit**: `polvito control` opens a local dashboard of sessions and runs.

## 7. Where to look when something goes wrong

- `polvito team show`: the providers and models Polvito may use.
- `polvito profiles --providers`: what Polvito detects on this Mac.
- `polvito runs` and `polvito inspect <run>`: the history and evidence of each run.
- [LIMITATIONS.md](LIMITATIONS.md): known limitations.
