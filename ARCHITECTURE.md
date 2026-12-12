# Polvito architecture

Polvito is a local orchestrator written in Python (standard library only). It does not
contain a model: it drives the official command-line tools of the providers you choose,
and keeps the state, the budgets and the evidence on your Mac.

```
 You ──► Interfaces ──► Session & methods ──► Selection ──► Governor ──► Runner ──► Provider CLIs
          CLI, UI,        conversation,         team,         budgets,     confinement,  claude, codex,
          cockpit, MCP    playbooks             qualifications admission   isolated copy  cursor-agent
                                   │
                                   ▼
               Verification ──► Independent review ──► Delivery (your "yes") ──► Commit (your "yes")
               confined          different model        verified artifact only     never pushed alone
               project checks
```

## 1. Interfaces

| Interface | Entry point | Purpose |
|---|---|---|
| Command line | `polvito` (same program as `potato.py`) | One-shot commands and administration |
| Conversation | `polvito session` | Persistent dialogue per project, with resumption |
| Graphical conversation | `chat_server.py`, `Ouvrir Polvito.command` | Optional, local web page shown in ORCA |
| Cockpit | `polvito control` | Local dashboard of sessions, runs and evidence |
| Agent integration | `polvito mcp`, `claude-skill/` | Lets a host agent start and follow runs; every decision stays the user's |

All interfaces share the same runtime and the same rules. Local web services are bound
to the loopback interface; the conversation page also requires a private access token.

## 2. Configuration and team

- `router.json` declares **profiles** (a provider CLI and a model), **roles** (writer,
  reviewer, judge…) and capabilities.
- The **durable team** (`polvito team`) lists the providers you allow, a priority
  (`quality`, `balanced`, `cost`) and an optional call cap. Changing it requires a code
  shown to you in a system alert.
- **Qualifications** record which profile has proven which capability (reading, writing
  in an isolated copy, running commands…). Unqualified profiles are not used for those
  capabilities. When no measurement exists, selection falls back to the declared
  ranking and says so.

## 3. Methods

A request is mapped to a **method**: `how`, `why`, `bug-fix`, `feature`,
`refactoring`, `tdd`, `arena`, `architect`, `review`, multi-phase plans, missions,
orchestration, performance work and more. Each method follows a playbook from the
**catalog** (`catalog/`): playbooks, principles and skills, each pinned by a SHA-256
fingerprint. Part of the catalog is derived from the MIT-licensed pstack project (see
[NOTICE](NOTICE)).

## 4. Governor and budgets

The governor (`governor.py`) is a durable ledger in SQLite. Every model call needs an
admission reserved in advance against the budgets of the launch and of the
conversation. Caps can only be lowered from the outside; raising a conversation cap is
a yes/no question to you. Connection checks count too.

## 5. Runner and confinement

The runner (`runner.py`) builds the exact command for each provider CLI and starts it:

- **Readers** run under a macOS Seatbelt profile that only allows reading the
  authorised view of the project and writing to the run's own folder. Keychain
  services, privileged installers and control of other applications are denied.
- **Writers** work in an **isolated Git copy** of the last commit, created without the
  project's history and without files that look like secrets. The commands they run go
  through the provider CLI's own sandbox, with your secrets folders denied.
- Results are captured, redacted and stored as evidence before any interpretation.

Details and current limits: [SECURITY.md](SECURITY.md).

## 6. Verification and review

- **Official checks.** The commands declared in `.potato/verification.json` (prepared
  with `polvito setup`) run in a confined environment: network off, temporary home
  folder, time limit. "0 tests" counts as a failure.
- **Independent review.** A different model reviews the produced artifact. With a
  single model in the team, Polvito says that no independent verification was possible.
- **Deterministic core checks** complete the models' judgment (for example, that the
  delivered files are those declared, and that quoted evidence really exists).

## 7. Delivery and commit

Only an **approved** artifact can be applied, and only if the project's `HEAD` is still
the commit the run started from. Its fingerprint is checked again at the moment of
applying.
Committing is a separate question; Polvito never pushes, merges or deploys on its own.
Optional GitHub flows (pull request, CI follow-up) also wait for your explicit
decisions.

## 8. Runtime data

| Location | Content |
|---|---|
| `~/.potato-runtime/runtime.db` | Sessions, runs, governor ledger, outcomes (SQLite) |
| `~/.potato-runtime/` (other folders) | Evidence, isolated copies, logs |
| Project memory | Notes and preferences tied to the physical identity of a project folder; a project recreated at the same path does not inherit them |
| `<project>/.potato/` | Declarations committed by you |

## 9. Optional components

- **Installation gate** (`potato_gate.py`): when an agent needs a tool, only a
  separate, frozen gate can install it, from a trusted catalog, after Touch ID approval.
- **Agents VM** (`agents_vm.py`): an isolated Lima virtual machine for agents
  (advanced use).

## 10. Naming

The public name is Polvito. Internal identifiers (`potato.py`, `PotatoSession`,
`~/.potato-runtime`, `.potato/`, database tables) keep their historical names so that
existing data, memories and integrations keep working.
