#!/bin/bash
# Durcissement système de la VM potato-agents. Exécuté en root par agents_vm.py
# (limactl shell potato-agents sudo bash -s -- <clé publique base64>).
# Idempotent : relancer ce script remet la configuration attendue.
#
# Résultat :
# * utilisateur « agent » sans sudo, sans mot de passe, sans groupe privilégié ;
# * dossiers inscriptibles par l'agent montés « noexec » (home, /tmp, /var/tmp,
#   /dev/shm, /run/user, /work) ; seules les zones approuvées par la porte du Mac
#   (/etc/potato-agents/exec-zones) autorisent l'exécution ;
# * pas d'exécution depuis la mémoire (memfd), pas d'espaces de noms utilisateur ;
# * pare-feu : l'agent ne joint ni le Mac, ni le réseau local, ni les plages privées,
#   seulement Internet en 22/80/443 et le DNS de Lima ;
# * SSH : clé de l'agent dans un fichier root, pas de transfert d'agent SSH, pas de
#   redirection distante (-R), pas de X11, pas de tunnel.
set -euo pipefail
umask 022

[ "$(id -u)" = 0 ] || { echo "provision: root requis" >&2; exit 2; }
ADMIN="${SUDO_USER:?provision: lancer via sudo depuis l utilisateur Lima}"
PUBKEY_B64="${1:?provision: clé publique de l agent (base64) requise}"
AGENT=agent
STATE=/var/lib/potato-agents
CONF=/etc/potato-agents
export DEBIAN_FRONTEND=noninteractive

# --- 1. Paquets de base (dépôts Debian signés, rien d'autre) ---------------------
apt-get update -q
apt-get install -y -q --no-install-recommends \
  ca-certificates curl git jq unzip ripgrep nftables openssh-server \
  python3 python3-venv nodejs npm build-essential bubblewrap

# --- 2. Utilisateur agent --------------------------------------------------------
if ! id "$AGENT" >/dev/null 2>&1; then
  useradd --create-home --shell /bin/bash --user-group "$AGENT"
fi
passwd -l "$AGENT" >/dev/null
for g in sudo adm admin wheel staff lxd docker disk systemd-journal; do
  gpasswd -d "$AGENT" "$g" >/dev/null 2>&1 || true
done
rm -f "/etc/sudoers.d/$AGENT"
ADMIN_HOME="$(getent passwd "$ADMIN" | cut -d: -f6)"
chmod 0700 "$ADMIN_HOME"           # la clé et l'historique Lima hors de portée
chmod 0700 /root

# --- 3. Zones d'exécution ----------------------------------------------------------
install -d -m 0755 -o root -g root "$CONF"
install -d -m 0700 -o root -g root "$STATE" "$STATE/exec"
install -d -m 0755 -o "$AGENT" -g "$AGENT" /work
touch "$CONF/exec-zones"
chmod 0644 "$CONF/exec-zones"

FSTAB_BEGIN="# >>> potato-agents"
FSTAB_END="# <<< potato-agents"
sed -i "/^$FSTAB_BEGIN\$/,/^$FSTAB_END\$/d" /etc/fstab
{
  echo "$FSTAB_BEGIN"
  echo "/home /home none bind,nosuid,nodev,noexec 0 0"
  echo "/work /work none bind,nosuid,nodev,noexec 0 0"
  echo "/var/tmp /var/tmp none bind,nosuid,nodev,noexec 0 0"
  echo "tmpfs /tmp tmpfs nosuid,nodev,noexec,mode=1777 0 0"
  echo "tmpfs /dev/shm tmpfs nosuid,nodev,noexec,mode=1777 0 0"
  # Zones approuvées : source root-only (0700), cible chez l'agent, exécution permise.
  while IFS= read -r zone; do
    case "$zone" in
      /home/$AGENT/.[a-z]*-server|/home/$AGENT/.orca-remote|/work/[a-z0-9]*) ;;
      *) continue ;;
    esac
    src="$STATE/exec/$(printf %s "$zone" | tr '/' '_')"
    echo "$src $zone none bind,nosuid,nodev,noauto 0 0"
  done < "$CONF/exec-zones"
  echo "$FSTAB_END"
} >> /etc/fstab
systemctl daemon-reload
for m in /home /work /var/tmp /tmp /dev/shm; do
  umount -R "$m" 2>/dev/null || true
done
for m in /home /work /var/tmp /tmp /dev/shm; do
  mountpoint -q "$m" || mount "$m"
done
# Zones approuvées (fstab « noauto ») : montées par ce script seul, au démarrage
# comme ici — jamais par « mount -a » ni par systemd, qui suivraient un lien posé
# par l'agent dans son propre dossier.
cat > "$CONF/mount-zones.sh" <<'ZONES'
#!/bin/bash
set -uo pipefail
STATE=/var/lib/potato-agents
safe_zone_mount() {
  local zone="$1" src="$2" parent owner mode
  parent="$(dirname "$zone")"
  [ -d "$parent" ] && [ ! -L "$parent" ] || { echo "zone refusée : parent $parent" >&2; return 1; }
  owner="$(stat -c %u:%g "$parent")"; mode="$(stat -c %a "$parent")"
  chown root:root "$parent"; chmod 0755 "$parent"
  local rc=0
  if [ -L "$zone" ] || { [ -e "$zone" ] && [ ! -d "$zone" ]; }; then
    echo "zone refusée : $zone n'est pas un vrai dossier" >&2; rc=1
  else
    [ -d "$zone" ] || mkdir -m 0755 "$zone"
    install -d -m 0755 -o agent -g agent "$src"
    mountpoint -q "$zone" || mount "$zone" || rc=1
    [ "$(findmnt -rn -o TARGET --mountpoint "$zone")" = "$zone" ] || { echo "montage inattendu" >&2; rc=1; }
  fi
  chown "$owner" "$parent"; chmod "$mode" "$parent"
  return "$rc"
}
FAILED=0
while IFS= read -r zone; do
  case "$zone" in
    *..*|*//*|/work/*/*|/home/agent/*/*) continue ;;
    /home/agent/.[a-z]*-server|/home/agent/.orca-remote|/work/[a-z0-9]*) ;;
    *) continue ;;
  esac
  safe_zone_mount "$zone" "$STATE/exec/$(printf %s "$zone" | tr '/' '_')" || FAILED=1
done < /etc/potato-agents/exec-zones
exit "$FAILED"
ZONES
chmod 0755 "$CONF/mount-zones.sh"
cat > /etc/systemd/system/potato-agents-zones.service <<'UNIT'
[Unit]
Description=Zones d'exécution approuvées de potato-agents (montage sûr)
After=local-fs.target
Before=ssh.service
[Service]
Type=oneshot
ExecStart=/etc/potato-agents/mount-zones.sh
[Install]
WantedBy=multi-user.target
UNIT
systemctl daemon-reload
systemctl enable potato-agents-zones.service >/dev/null
"$CONF/mount-zones.sh"

# /run/user/<uid> : remonté noexec à chaque ouverture de session.
install -d -m 0755 /etc/systemd/system/user-runtime-dir@.service.d
cat > /etc/systemd/system/user-runtime-dir@.service.d/potato-noexec.conf <<'UNIT'
[Service]
ExecStartPost=/usr/bin/mount -o remount,nosuid,nodev,noexec /run/user/%i
UNIT
systemctl daemon-reload
for d in /run/user/*; do
  [ -d "$d" ] && mount -o remount,nosuid,nodev,noexec "$d" 2>/dev/null || true
done
mount -o remount,nosuid,nodev,noexec /run/lock 2>/dev/null || true

# --- 4. Noyau ------------------------------------------------------------------------
cat > /etc/sysctl.d/90-potato-agents.conf <<'SYSCTL'
# Pas d'exécution depuis un fichier anonyme en mémoire (contournement de noexec).
vm.memfd_noexec = 2
# Pas d'espace de noms utilisateur : sinon un tmpfs neuf (exécutable) se monte sans root.
kernel.unprivileged_userns_clone = 0
user.max_user_namespaces = 0
kernel.unprivileged_bpf_disabled = 1
kernel.kptr_restrict = 2
kernel.dmesg_restrict = 1
SYSCTL
sysctl -q -e -p /etc/sysctl.d/90-potato-agents.conf || true

# --- 5. Pare-feu ---------------------------------------------------------------------
GATEWAY="$(ip -4 route show default | awk '{print $3; exit}')"
DNS="$(awk '/^nameserver/ {print $2; exit}' /etc/resolv.conf)"
case "$DNS" in 127.*) DNS="$(resolvectl dns 2>/dev/null | grep -oE '([0-9]+\.){3}[0-9]+' | head -1)";; esac
[ -n "$GATEWAY" ] && [ -n "$DNS" ] || { echo "provision: passerelle ou DNS introuvable" >&2; exit 3; }
# Comptes système présents seulement s'ils existent (nft refuse un nom inconnu).
SYSTEM_RULES=""
getent passwd _apt >/dev/null && SYSTEM_RULES="$SYSTEM_RULES
    meta skuid \"_apt\" tcp dport { 80, 443 } accept"
getent passwd systemd-timesync >/dev/null && SYSTEM_RULES="$SYSTEM_RULES
    meta skuid \"systemd-timesync\" udp dport 123 accept"
cat > "$CONF/nftables.conf" <<NFT
#!/usr/sbin/nft -f
# Pare-feu potato-agents (passerelle Lima $GATEWAY = le Mac, DNS $DNS).
table inet potato_agents
delete table inet potato_agents
table inet potato_agents {
  set private4 {
    type ipv4_addr; flags interval
    elements = { 0.0.0.0/8, 10.0.0.0/8, 100.64.0.0/10, 127.0.0.0/8, 169.254.0.0/16,
                 172.16.0.0/12, 192.0.0.0/24, 192.168.0.0/16, 198.18.0.0/15,
                 224.0.0.0/4, 240.0.0.0/4 }
  }
  set private6 {
    type ipv6_addr; flags interval
    elements = { ::/127, ::ffff:0:0/96, 64:ff9b::/96, fc00::/7, fe80::/10, ff00::/8 }
  }
  chain input {
    type filter hook input priority 0; policy drop;
    iif lo accept
    ct state established,related accept
    ct state invalid drop
    tcp dport 22 accept
    meta l4proto { icmp, ipv6-icmp } accept
    udp sport 67 udp dport 68 accept
  }
  chain output {
    type filter hook output priority 0; policy drop;
    oif lo accept
    ct state established,related accept
    ct state invalid drop
    ip daddr $DNS meta l4proto { tcp, udp } th dport 53 accept
    meta skuid 0 udp dport 67 accept
    meta l4proto ipv6-icmp icmpv6 type { nd-neighbor-solicit, nd-router-solicit } accept
    ip daddr @private4 drop
    ip6 daddr @private6 drop
    meta skuid "$AGENT" tcp dport { 22, 80, 443 } accept
    meta skuid "$AGENT" drop
    meta skuid 0 accept$SYSTEM_RULES
  }
}
NFT
nft -c -f "$CONF/nftables.conf"
cat > /etc/nftables.conf <<NFTMAIN
#!/usr/sbin/nft -f
include "$CONF/nftables.conf"
NFTMAIN
systemctl enable --now nftables.service >/dev/null
nft -f /etc/nftables.conf

# --- 6. SSH --------------------------------------------------------------------------
install -d -m 0755 -o root -g root /etc/ssh/potato-authorized
printf '%s' "$PUBKEY_B64" | base64 -d > "/etc/ssh/potato-authorized/$AGENT"
chmod 0644 "/etc/ssh/potato-authorized/$AGENT"
ssh-keygen -l -f "/etc/ssh/potato-authorized/$AGENT" >/dev/null
# « 00- » : sshd garde la PREMIÈRE valeur lue ; ce fichier passe avant ceux de Lima.
cat > /etc/ssh/sshd_config.d/00-potato-agents.conf <<SSHD
PasswordAuthentication no
KbdInteractiveAuthentication no
PermitRootLogin no
PermitUserEnvironment no
X11Forwarding no
PermitTunnel no
GatewayPorts no
AllowUsers $ADMIN $AGENT
# L'administrateur reste celui de Lima (clé détenue par le Mac seul) ; l'agent est bridé.
Match User $AGENT
  AuthorizedKeysFile /etc/ssh/potato-authorized/%u
  AllowAgentForwarding no
  AllowStreamLocalForwarding no
  AllowTcpForwarding local
  X11Forwarding no
  PermitTunnel no
  GatewayPorts no
SSHD
sshd -t
systemctl reload ssh

# --- 7. Réglages des agents (fichiers root, non modifiables par l'agent) ------------
install -d -m 0755 /etc/claude-code /opt/potato-tools
cat > /etc/claude-code/managed-settings.json <<'JSON'
{
  "env": { "DISABLE_AUTOUPDATER": "1", "USE_BUILTIN_RIPGREP": "0" }
}
JSON
chmod 0644 /etc/claude-code/managed-settings.json
[ -f "$CONF/capabilities.json" ] || echo '{"installed": {}}' > "$CONF/capabilities.json"
chmod 0644 "$CONF/capabilities.json"

echo "provision: OK (agent=$AGENT, passerelle=$GATEWAY, dns=$DNS)"
