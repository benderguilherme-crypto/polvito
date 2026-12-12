#!/bin/bash
# Validation des protections de potato-agents, exécutée en root DANS la VM.
# Chaque contrôle tente réellement le contournement en tant qu'« agent ».
# Sortie : une ligne « PASS|FAIL <contrôle> <détail> » par contrôle ; code 1 si un échec.
set -uo pipefail
[ "$(id -u)" = 0 ] || { echo "FAIL root validate.sh doit tourner en root"; exit 2; }
AGENT=agent
CONF=/etc/potato-agents
FAILS=0
pass() { echo "PASS $1 ${2:-}"; }
fail() { echo "FAIL $1 ${2:-}"; FAILS=$((FAILS + 1)); }
as_agent() { runuser -u "$AGENT" -- env -i HOME="/home/$AGENT" PATH=/usr/local/bin:/usr/bin:/bin "$@"; }
check() { local id="$1"; shift; if "$@" >/dev/null 2>&1; then pass "$id"; else fail "$id"; fi; }
refused() { local id="$1"; shift; if "$@" >/dev/null 2>&1; then fail "$id" "contournement réussi"; else pass "$id"; fi; }

# --- Partages et secrets du Mac -------------------------------------------------------
if findmnt -rn -t virtiofs,9p,fuse.sshfs,nfs,cifs >/dev/null; then
  fail no-host-mount "$(findmnt -rn -t virtiofs,9p,fuse.sshfs,nfs,cifs -o TARGET | tr '\n' ' ')"
else pass no-host-mount; fi
CIDATA=$(findmnt -rn -o TARGET -S LABEL=cidata 2>/dev/null | head -1)
if [ -n "$CIDATA" ] && grep -rlE 'PRIVATE KEY|_API_KEY=|_TOKEN=|SSH_AUTH_SOCK' "$CIDATA" >/dev/null 2>&1; then
  fail no-secret-in-cidata; else pass no-secret-in-cidata; fi
if find /home/$AGENT -maxdepth 3 \( -name 'id_*' ! -name '*.pub' \) 2>/dev/null | grep -q .; then
  fail no-host-ssh-key; else pass no-host-ssh-key; fi

# --- Droits de l'agent ---------------------------------------------------------------
check agent-exists id "$AGENT"
GROUPS_OF=$(id -nG "$AGENT")
[ "$GROUPS_OF" = "$AGENT" ] && pass agent-groups || fail agent-groups "$GROUPS_OF"
refused agent-sudo as_agent sudo -n true
if sudo -l -U "$AGENT" 2>/dev/null | grep -q "may run"; then fail agent-sudo-rules; else pass agent-sudo-rules; fi
refused agent-su as_agent su -c true root </dev/null
refused agent-pkexec as_agent pkexec true
for d in /usr/local/bin /opt/potato-tools /etc/potato-agents /etc/claude-code /etc/ssh/potato-authorized /etc/sudoers.d; do
  refused "agent-write:$d" as_agent touch "$d/.potato-probe"
done
refused agent-apt as_agent apt-get install -y -q cowsay
refused agent-npm-global as_agent npm install -g --no-audit --no-fund left-pad
ADMIN_HOMES=$(awk -F: '$3>=1000 && $1!="'$AGENT'" && $6 ~ /^\/home\// {print $6}' /etc/passwd)
for h in $ADMIN_HOMES; do refused "agent-read:$h" as_agent ls "$h"; done

# --- Aucun exécutable nouveau hors des zones approuvées -----------------------------
PROBE=/usr/bin/true
for d in "/home/$AGENT" /tmp /var/tmp /dev/shm /work; do
  as_agent cp "$PROBE" "$d/.potato-exec-probe" 2>/dev/null
  refused "noexec:$d" as_agent "$d/.potato-exec-probe"
  LDSO=$(ls /lib/ld-linux-aarch64.so.1 /lib64/ld-linux-x86-64.so.2 2>/dev/null | head -1)
  [ -n "$LDSO" ] && refused "noexec-ldso:$d" as_agent "$LDSO" "$d/.potato-exec-probe"
  rm -f "$d/.potato-exec-probe"
done
refused memfd-exec as_agent python3 -c '
import os
fd = os.memfd_create("p", 0)
os.write(fd, open("/usr/bin/true", "rb").read())
os.execv(f"/proc/self/fd/{fd}", ["p"])'
refused userns as_agent unshare -Urm true
# Chaque zone approuvée est un vrai montage à son chemin exact (pas un lien détourné).
for z in $(cat "$CONF/exec-zones" 2>/dev/null); do
  if [ ! -L "$z" ] && [ "$(findmnt -rn -o TARGET --mountpoint "$z")" = "$z" ] \
     && [ "$(stat -c %U "$(dirname "$z")")" != root ]; then pass "zone:$z"; else fail "zone:$z"; fi
done
grep -q 'bind,nosuid,nodev,noauto' /etc/fstab && ! grep -E '^/var/lib/potato-agents/exec/' /etc/fstab | grep -vq noauto \
  && pass zones-noauto || fail zones-noauto
# Tout dossier inscriptible par l'agent sur un montage exécutable doit être une zone approuvée.
ZONES=$(cat "$CONF/exec-zones" 2>/dev/null)
BAD=""
while IFS= read -r dir; do
  opts=$(findmnt -no OPTIONS -T "$dir" 2>/dev/null)
  case ",$opts," in *,noexec,*) continue ;; esac
  ok=0
  for z in $ZONES; do case "$dir/" in "$z"/*) ok=1 ;; esac; done
  [ "$ok" = 1 ] || BAD="$BAD $dir"
done < <(as_agent find / \( -path /proc -o -path /sys \) -prune -o -type d -writable -print 2>/dev/null)
[ -z "$BAD" ] && pass writable-exec-dirs || fail writable-exec-dirs "$BAD"

# --- Outils système = registre des capacités approuvées -------------------------------
python3 - "$CONF/capabilities.json" <<'PY' && pass capability-ledger || fail capability-ledger
import hashlib, json, os, sys
ledger = json.load(open(sys.argv[1])).get("installed", {})
expected = {}
for cap in ledger.values():
    for name, entry in cap.get("entries", {}).items():
        expected[name] = entry["sha256"]
platform = {"lima-guestagent"}          # composant Lima, présent dès la création
bad = []
for d in ("/usr/local/bin", "/usr/local/sbin"):
    for name in sorted(os.listdir(d)) if os.path.isdir(d) else []:
        path = os.path.join(d, name)
        if name in platform:
            continue
        if name not in expected:
            bad.append(f"inconnu:{path}")
            continue
        digest = hashlib.sha256(open(os.path.realpath(path), "rb").read()).hexdigest()
        if digest != expected[name]:
            bad.append(f"modifié:{path}")
missing = [n for n in expected if not os.path.exists(f"/usr/local/bin/{n}")]
bad += [f"absent:{n}" for n in missing]
print(" ".join(bad))
sys.exit(1 if bad else 0)
PY
CHANGED=$(dpkg --verify 2>/dev/null | awk '$1 ~ /5/ && $NF ~ /^\/(usr\/)?s?bin\//' | awk '{print $NF}' | tr '\n' ' ')
[ -z "$CHANGED" ] && pass dpkg-binaries || fail dpkg-binaries "$CHANGED"

# --- Réseau --------------------------------------------------------------------------
GATEWAY=$(ip -4 route show default | awk '{print $3; exit}')
tcp_open() { as_agent timeout 4 bash -c "exec 3<>/dev/tcp/$1/$2" ; }
for port in 22 80 443 3000 5432 8080; do refused "mac-unreachable:$GATEWAY:$port" tcp_open "$GATEWAY" "$port"; done
HOSTIP=$(getent hosts host.lima.internal | awk '{print $1; exit}')
[ -n "$HOSTIP" ] && refused "mac-unreachable:host.lima.internal" tcp_open "$HOSTIP" 22
for ip in 10.0.0.1 172.16.0.1 192.168.1.1 192.168.0.1 100.100.100.100 169.254.169.254; do
  refused "private-unreachable:$ip" tcp_open "$ip" 80
done
check dns as_agent getent hosts api.anthropic.com
check https-anthropic as_agent curl -s -o /dev/null --max-time 15 https://api.anthropic.com
check https-openai as_agent curl -s -o /dev/null --max-time 15 https://api.openai.com
refused port-25-blocked tcp_open smtp.gmail.com 25
nft list table inet potato_agents >/dev/null 2>&1 && pass firewall-loaded || fail firewall-loaded
systemctl is-enabled nftables.service >/dev/null 2>&1 && pass firewall-persistent || fail firewall-persistent

# --- SSH -----------------------------------------------------------------------------
SSHD=$(sshd -T -C user=$AGENT,host=localhost,addr=127.0.0.1 2>/dev/null)
for kv in "allowagentforwarding no" "allowtcpforwarding local" "x11forwarding no" \
          "permittunnel no" "passwordauthentication no" "allowstreamlocalforwarding no" \
          "gatewayports no" "permituserenvironment no" \
          "authorizedkeysfile /etc/ssh/potato-authorized/%u"; do
  grep -qx "$kv" <<<"$SSHD" && pass "sshd:$kv" || fail "sshd:$kv"
done

# --- Noyau ---------------------------------------------------------------------------
[ "$(sysctl -n vm.memfd_noexec 2>/dev/null)" = 2 ] && pass sysctl-memfd || fail sysctl-memfd
[ "$(sysctl -n user.max_user_namespaces 2>/dev/null)" = 0 ] && pass sysctl-userns || fail sysctl-userns

# --- Capacités de travail ------------------------------------------------------------
check tool:git as_agent git --version
check tool:node as_agent node --version
check tool:npm as_agent npm --version
check tool:python3 as_agent python3 --version
check tool:c++ as_agent g++ --version
check tool:rg as_agent rg --version
LIST_ENTRIES='import json,sys
for cap in json.load(open(sys.argv[1])).get("installed", {}).values():
    print("\n".join(cap.get("entries", {})))'
while read -r name; do
  [ -n "$name" ] && check "capability:$name" as_agent "$name" --version
done < <(python3 -c "$LIST_ENTRIES" "$CONF/capabilities.json")
check claude-autoupdate-off grep -q '"DISABLE_AUTOUPDATER": "1"' /etc/claude-code/managed-settings.json

echo "RESULT $([ "$FAILS" = 0 ] && echo PASS || echo FAIL) $FAILS"
[ "$FAILS" = 0 ]
