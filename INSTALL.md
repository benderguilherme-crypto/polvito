# Installing Polvito on a fresh Mac

This guide starts from a new macOS installation. Allow about 20 minutes, most of it
for installing tools and signing in to your providers.

## 1. Requirements

| Item | Required | Notes |
|---|---|---|
| macOS | Yes | Tested on Apple Silicon. Intel Macs are untested. |
| Python 3.13 or newer | Yes | The Python bundled with macOS (3.9) is too old. |
| Git | Yes | Installed with the Xcode Command Line Tools. |
| At least one provider CLI | Yes | Claude Code and/or Codex CLI, signed in with your own account. |
| Homebrew | Recommended | Simplest way to install Python. |
| ORCA | No | Only for the optional graphical conversation. |
| Lima | No | Only for the optional isolated agents VM (advanced). |
| Node.js | No | Only to run the interface's JavaScript tests. |

Polvito itself uses the Python standard library only: there is no `pip install` step.

## 2. Install the base tools

```bash
# Xcode Command Line Tools (provides git)
xcode-select --install

# Homebrew (see https://brew.sh for the current command), then Python
brew install python
python3 --version     # must print 3.13 or newer
```

If `python3 --version` still shows 3.9, open a new terminal or put Homebrew first in
your `PATH` (`/opt/homebrew/bin` on Apple Silicon).

## 3. Get Polvito

```bash
git clone <public-repository-url> ~/polvito
mkdir -p ~/bin
ln -s ~/polvito/polvito ~/bin/polvito
```

Make sure `~/bin` is on your `PATH`. With the default zsh shell:

```bash
echo 'export PATH="$HOME/bin:$PATH"' >> ~/.zshrc
source ~/.zshrc
polvito --version     # Polvito — auteur : Guilherme Bender
```

`polvito` checks the Python version before doing anything else and explains what to
install if it is too old. The historical `potato.py` entry point is the same program.

## 4. Connect your providers

Install and sign in only to the providers you intend to use. Each one uses your own
account and subscription; Polvito never asks for, stores or transmits your password.

**Anthropic, Claude Code**

```bash
# Install Claude Code following Anthropic's official instructions, then:
claude            # and sign in with /login
```

**OpenAI, Codex CLI.** Polvito uses a dedicated Codex folder so that its sessions stay
separate from your personal Codex settings:

```bash
# Install the Codex CLI following OpenAI's official instructions, then:
mkdir -p ~/.codex-potato && CODEX_HOME=~/.codex-potato codex login
```

**xAI, Grok through Cursor Agent.** Optional. Install the Cursor Agent CLI following
Cursor's official instructions and sign in with `cursor-agent login`. This integration
has been tested less than the two others; read its known limitations in
[LIMITATIONS.md](LIMITATIONS.md) first.

Using a provider through Polvito is governed by that provider's terms and your own
plan; check them before use.

Check what Polvito sees:

```bash
polvito profiles --providers
polvito models
```

## 5. Define your team once

The team is the list of providers Polvito may use, with a priority (`quality`,
`balanced` or `cost`) and an optional call cap per launch.

```bash
polvito team set --providers anthropic,openai --priority balanced
```

A macOS alert shows the exact change and a short code; type that code at the prompt
in your terminal to apply it. Then check:

```bash
polvito team show
```

When the request comes from an agent (for example through the Claude Code skill)
rather than from your own terminal, nothing changes until you give the code yourself
with `polvito team approve <code>`. No agent can change your team on its own.

## 6. Optional: graphical conversation in ORCA

If you use ORCA, double-click `Ouvrir Polvito.command` in the Polvito folder. The
service listens on `127.0.0.1` only and opens a private tab in ORCA.

## Where Polvito keeps its data

| Location | Content |
|---|---|
| `~/.potato-runtime/` | Runs, sessions, budgets, project memory, evidence |
| `~/.codex-potato/` | Codex session dedicated to Polvito |
| `<project>/.potato/` | Project verification and usage declarations, committed by you |

These names are historical and kept for compatibility.

## Uninstalling

```bash
rm ~/bin/polvito
```

Then delete the Polvito folder and, if you no longer need its history,
`~/.potato-runtime` and `~/.codex-potato`. Your projects are not affected.
