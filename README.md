# Polvito

**A provider-independent multi-agent orchestrator for software work on your own machine.**

Polvito coordinates several AI coding agents on a local Git project: one model writes,
another reviews, the project's own tests decide, and nothing reaches your repository
until you say yes. You choose the providers, the models, the accounts and the
subscriptions. Polvito never ships, resells or proxies an AI service: it drives the
official command-line tools that you install and sign in to yourself.

Author: **Guilherme Bender** · Platform: **macOS** · Status: **pre-release** · License: **Source Available**

> Français : voir [README.fr.md](README.fr.md).

---

## Why Polvito

A single model checking its own work is a weak guarantee. Polvito separates the roles:

- **Writer and reviewer are different models** whenever your team allows it.
- **Evidence comes from execution, not from claims.** Official checks declared by the
  project run in a confined environment; a model saying "tests pass" counts for nothing.
- **You stay in control.** Every launch, every write to the project and every commit
  is a separate, explicit decision. Budgets cap the number of model calls.
- **No lock-in.** Providers are optional plug-ins. Use one, several, or switch at any
  time; no provider is required by design.

## What it can do

| Kind of work | Examples |
|---|---|
| Understand | `how`, `why`, investigations, architecture review |
| Change code | `bug-fix`, `feature`, `refactoring`, `tdd` |
| Compare | `arena` (several implementations judged side by side) |
| Larger jobs | multi-phase plans, missions, orchestration of several runs |
| Deliver | review the verified result, apply it, commit it, open a pull request |

Everything is available from a persistent conversation (`polvito session`), from
one-shot commands, and optionally from a local web interface.

## Providers

Polvito drives official CLIs with your own accounts. Every provider is optional:
install only the ones you want to use.

| Provider | Tool used | Integration | Tested by the author (macOS, Oct–Nov 2026) |
|---|---|---|---|
| Anthropic (Claude) | Claude Code CLI (`claude`) | Included, optional | Reading, writing and review in real runs |
| OpenAI | Codex CLI (`codex`) | Included, optional | Reading, writing and review in real runs |
| xAI (Grok) | Cursor Agent CLI (`cursor-agent`) | Included, optional | Confined read-only use and capability checks; no real run with three models yet |

"Tested" means run by the author on their own Mac, with their own accounts and the CLI
versions of that time. It is not a guarantee for other versions or setups. Known
limitations of each integration are listed in [LIMITATIONS.md](LIMITATIONS.md).

Using a provider through Polvito is governed by that provider's terms and your own
plan. The author has not verified that each provider's terms allow this use: check
them yourself before use.

At least one provider is needed to run anything. Independent verification needs at
least two distinct models. Model availability depends on your own plan with each
provider.

## Quick start

```bash
# 1. Requirements: macOS, Python 3.13+, Git, and at least one provider CLI signed in.
git clone <public-repository-url> ~/polvito
mkdir -p ~/bin && ln -s ~/polvito/polvito ~/bin/polvito   # ~/bin must be on your PATH
polvito --version

# 2. Choose your team of providers once (type the code shown in a macOS alert).
polvito profiles --providers
polvito team set --providers anthropic,openai --priority balanced

# 3. Prepare a project and start a conversation.
cd ~/projects/my-app
polvito setup --workspace .
polvito session --workspace .
```

Full steps: [INSTALL.md](INSTALL.md) · first use: [GETTING-STARTED.md](GETTING-STARTED.md).

## Documentation

- [INSTALL.md](INSTALL.md): installation on a fresh Mac
- [GETTING-STARTED.md](GETTING-STARTED.md): first project, first request
- [ARCHITECTURE.md](ARCHITECTURE.md): how Polvito works
- [SECURITY.md](SECURITY.md): protections and privacy
- [LIMITATIONS.md](LIMITATIONS.md): known limitations
- [NOTICE](NOTICE): third-party components and attributions

## Good to know

- The command-line messages are currently in **French**. English documentation comes
  first; interface translation is planned.
- `polvito` and the historical `potato` command are equivalent. Internal names
  (`potato.py`, `~/.potato-runtime`, `.potato/`) are kept for compatibility.
- Polvito is not affiliated with Anthropic, OpenAI, xAI, Cursor or any other provider.
  Product names belong to their owners. You remain responsible for complying with each
  provider's terms.

## License

Polvito is **source-available** under the **Polvito Community License 1.0** (see
[LICENSE](LICENSE)). It is not an open source license. In short:

- free personal, professional and commercial use;
- modification, forks and free redistribution allowed, under the same license;
- paid professional services (consulting, development, training, support) and your own
  products made with Polvito are allowed;
- selling Polvito, a derivative, or paid access to Polvito itself requires the
  author's written authorization;
- the license claims no rights over the results you produce with Polvito, and makes no
  promise about who owns them;
- third-party components keep their own licenses (see [NOTICE](NOTICE)).

This summary is not the license; the [LICENSE](LICENSE) file prevails.

© 2026 Guilherme Bender.
