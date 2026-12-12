# Known limitations

This page lists limitations that are known and verified today. It will change as they
are resolved.

## Platform

- **macOS only.** Confinement relies on macOS Seatbelt. Tested on Apple Silicon; Intel
  Macs are untested. Linux and Windows are not supported.
- **Python 3.13 or newer** is required. Versions 3.11 and 3.12 may work but are untested.
- **No installer package.** Installation is a Git clone plus a link in `~/bin`.
- **French interface.** Command-line messages and the graphical interface are in French.

## Providers

- **Claude Code credential relay.** For confined read-only runs on macOS, Polvito reads
  the Claude Code access token from the keychain and passes it to the CLI (see
  [SECURITY.md](SECURITY.md)). Letting the CLI manage its session alone under
  confinement was tested and rejected: macOS Seatbelt cannot give the CLI access to its
  credential file while denying it to the CLI's own tools. This is an open obstacle
  for the public release.
- **Cursor Agent / Grok** is included and optional, but has been tested less than the
  two others: confined read-only use and capability checks were validated in real runs
  in November 2026 (Cursor Agent 2026.10); no real run with three models has been made
  yet. Its session is relayed like Claude's. Inside the run, the session folder is
  hidden from the model's tools by Cursor's own rules, not by macOS Seatbelt, so this
  protection must be checked again after each `cursor-agent` update. The served model is
  declared by Cursor only.
- **Provider terms.** Each provider's terms and plan govern its use through Polvito.
  The author has not verified that they allow this use, for any provider; this is the
  user's responsibility.
- **Model names are configuration.** `router.json` names specific models. Their
  availability depends on your plan with each provider; unavailable models must be
  replaced or left out of your team.
- **Served model not confirmed.** Polvito records the model it requested. It cannot
  confirm which model a provider actually served.
- **CLI updates can change behaviour.** A provider CLI update may require running the
  qualifications again.
- **Shipped capability statuses come from the author's installation.** In
  `router.json`, capabilities marked `validated` (reading, structured output, review,
  writing…) were checked by the author on their own Mac, accounts and CLI versions. The
  records of those checks are not published (they describe a personal installation).
  Polvito only uses a profile for a role whose capabilities are `validated`, so these
  statuses are needed for it to work. They are not a guarantee for your setup: you can
  run the same controlled checks with `scripts/capability_check.py` (this calls the
  models, on your account) and change the statuses in `router.json` accordingly.

## Verification and cost

- **Single-model setups.** Flows that need distinct roles (for example `how`, which
  separates exploration, synthesis and review) need at least two compatible profiles.
  With a provider that offers a single profile used alone, such as OpenAI alone or Grok
  alone in the shipped `router.json`, Polvito stops before any model call and explains
  why. Anthropic alone works because it ships several Claude profiles; these are models
  of the same provider, so the review is not independent of the provider. This was
  checked for `how` with `--dry-run`; other flows were not checked one by one.
- **Cost.** Verified multi-model work uses several calls per request. In the author's
  measurements, results matched the best single model while using 3 to 9 times more
  calls. Use budgets and the `cost` priority if this matters to you.
- **Your tests define "correct".** A change is only as well verified as the project's
  declared checks.

## Projects and delivery

- Writes require a **Git repository**, a **clean state** and a committed
  `.potato/verification.json`.
- A new write requires the previous delivery to be committed first.
- Only the **last commit** is read; uncommitted edits are invisible to the models.
- Polvito never pushes, merges or deploys on its own; GitHub flows need the `gh` CLI
  and your own GitHub access.

## Graphical interface (optional)

- Validated inside ORCA. Use in a regular browser is not validated.
- No pause or cancel of a running request from the interface; use the terminal.
- A refused application cannot be re-applied later from the interface; ask again.
- The project is chosen by typing its path or picking a recent project.

## Security model

- Seatbelt (`sandbox-exec`) still works but is marked as deprecated by Apple.
- Provider CLIs run their file tools inside their own process; those tools are bounded
  by the CLI's own permission rules, not by Seatbelt.
- Polvito cannot control how providers process the data they receive.

## Naming

Internal names keep the historical "potato" (`potato.py`, `~/.potato-runtime`,
`.potato/`, the `potato` command, some messages that quote `potato …` commands). Both
`potato` and `polvito` commands work.

## License

Polvito is source-available, not open source: see [LICENSE](LICENSE). Selling it,
a derivative or paid access to it requires the author's written authorization.
