# Security and privacy

Polvito runs AI agents on your own code. This page explains what it protects, what
leaves your Mac, and where the current limits are. Please read it before using Polvito
on sensitive projects.

## What leaves your Mac

- Polvito has **no server, no account and no telemetry** of its own.
- Model calls are made by the provider CLIs you installed (Claude Code, Codex CLI…),
  under **your** account, according to **your** agreement with that provider. What
  those tools send, store or log is governed by the provider's terms, not by Polvito.
- What a model receives is limited to the request and the **authorised view of the
  project**: the files of the last commit, without files that look like secrets
  (`.env`, keys, certificates, credentials). Uncommitted edits are not sent.

## Credentials

- Polvito never asks for, stores or transmits your passwords or API keys.
- **Codex** uses a dedicated folder (`~/.codex-potato`) that the Codex CLI manages
  itself after `codex login`.
- **Claude Code, current limitation.** For confined read-only runs on macOS, the Claude
  Code CLI cannot reach the macOS keychain from inside the sandbox. Polvito therefore
  reads the Claude Code session's **access token** from your keychain at launch and
  hands it to the CLI through a one-time pipe. The token is not written to disk and is
  not logged, and the refresh token is never read. This relay is a known obstacle to
  the public release and is documented in [LIMITATIONS.md](LIMITATIONS.md). An
  alternative was tested and rejected because it would have exposed the credential to
  the agents' own tools.
- **Cursor Agent** (used for Grok) relies on a similar session relay. The session is
  placed in the run's disposable home folder and removed when each Cursor process ends;
  Cursor's own rules, not Seatbelt, hide it from the model's tools during the run (see
  [LIMITATIONS.md](LIMITATIONS.md)).

## Protections

1. **Explicit decisions.** Launching models, writing to your project, committing,
   opening a pull request and changing your team are separate decisions. A typed
   "yes" only answers the question currently on screen and is bound to it.
2. **Budgets.** A durable governor caps the number of model calls per launch and per
   conversation. Caps can only be lowered from outside.
3. **Confined readers.** Read-only agents run under a macOS Seatbelt profile: they can
   read the authorised view of the project and write only to their own run folder.
   Keychain services, privileged installers and control of other applications are
   denied.
4. **Isolated writers.** Writers work in a separate Git copy of the last commit, built
   without history or secret-looking files. The commands they run go through the
   provider CLI's sandbox, with your secrets folders (`~/.ssh`, keychains, cloud and
   Git credentials, provider sessions) denied.
5. **Confined verification.** The project's official checks run with the network off,
   a temporary home folder and a time limit. A model's statement is never accepted as
   a test result.
6. **Verified delivery.** Only an artifact approved by the official checks and the
   review can be applied, only onto the commit it was built from, and only after its
   fingerprint is checked again.
7. **Untrusted outputs.** Model outputs are treated as data, not instructions, and are
   redacted before being stored or shown.
8. **Local interfaces.** The graphical conversation listens on `127.0.0.1` only,
   requires a private access token and checks the request origin. The cockpit refuses
   any address other than the loopback interface and checks the `Host` header.
9. **Installations.** Agents cannot install software. An optional, separate gate can
   install a tool from a trusted catalog after Touch ID approval.
10. **Project memory isolation.** Memories, preferences and history are tied to the
    physical identity of a project folder. When that identity is uncertain, nothing is
    recalled.

## Known limits

- Seatbelt (`sandbox-exec`) is an Apple mechanism that is still functional but marked
  as deprecated by Apple.
- A Seatbelt profile applies to a whole process. The provider CLIs run their file tools
  inside their own process, so those tools are restricted by the CLI's own permission
  rules, not by Seatbelt.
- Polvito cannot control what a provider does with the data it receives.
- See [LIMITATIONS.md](LIMITATIONS.md) for the complete list.

## Reporting a vulnerability

Please do not open a public issue for a security problem. Use the repository's
**private vulnerability reporting** (GitHub, "Security" tab, "Report a vulnerability").
Include the version (commit), the steps to reproduce and the impact you observed.
