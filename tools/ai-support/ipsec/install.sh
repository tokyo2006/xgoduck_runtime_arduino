#!/bin/bash
# Install the IPSec VPN guard on the duck.  Run as root on the board.
#
#   DUCK_VPN_CA_DER=/tmp/asus-root.der \
#   DUCK_VPN_EAP_PASSWORD='...' \
#   ./install.sh
#
# Optional:
#   DUCK_VPN_EAP_IDENTITY   EAP user name (default: duck)
#   DUCK_VPN_HOME_SSID      Wi-Fi that must stay off the VPN (default: Xiaomi_xinta)
#   DUCK_VPN_REMOTE_SUBNET  Server side network (default: 192.168.50.0/24)
set -euo pipefail

HERE="$(cd "$(dirname "$0")" && pwd)"
LIBDIR=/usr/local/lib/xgoduck-ai-support
DISPATCH=/etc/NetworkManager/dispatcher.d/90-duck-vpn

: "${DUCK_VPN_CA_DER:=}"
: "${DUCK_VPN_EAP_IDENTITY:=duck}"
: "${DUCK_VPN_EAP_PASSWORD:=}"
: "${DUCK_VPN_HOME_SSID:=Xiaomi_xinta}"
: "${DUCK_VPN_REMOTE_SUBNET:=192.168.50.0/24}"

[ "$(id -u)" -eq 0 ] || { echo 'run as root' >&2; exit 1; }
[ -n "$DUCK_VPN_EAP_PASSWORD" ] || { echo 'DUCK_VPN_EAP_PASSWORD is required' >&2; exit 1; }
[ -n "$DUCK_VPN_CA_DER" ] || { echo 'DUCK_VPN_CA_DER must point at the router CA (.der)' >&2; exit 1; }

DEBIAN_FRONTEND=noninteractive apt-get install -y -qq \
    strongswan strongswan-starter libcharon-extra-plugins iproute2 iptables >/dev/null

install -d "$LIBDIR" /etc/ipsec.d/cacerts
install -m 755 "$HERE/vpn_guard.sh" "$LIBDIR/vpn_guard.sh"
install -m 755 "$HERE/90-duck-vpn" "$DISPATCH"
install -m 644 "$HERE/ipsec.conf" /etc/ipsec.conf

if ! openssl x509 -in "$DUCK_VPN_CA_DER" -inform der \
        -out /etc/ipsec.d/cacerts/asus-root.pem 2>/dev/null; then
    install -m 644 "$DUCK_VPN_CA_DER" /etc/ipsec.d/cacerts/asus-root.der
fi

sed -i "s#^    rightsubnet=.*#    rightsubnet=${DUCK_VPN_REMOTE_SUBNET}#" /etc/ipsec.conf
sed -i "s#^    eap_identity=.*#    eap_identity=${DUCK_VPN_EAP_IDENTITY}#" /etc/ipsec.conf

umask 077
printf '%s : EAP "%s"\n' "$DUCK_VPN_EAP_IDENTITY" "$DUCK_VPN_EAP_PASSWORD" \
    > /etc/ipsec.secrets
umask 022

cat > /etc/duck-vpn.conf <<EOF
HOME_SSID="$DUCK_VPN_HOME_SSID"
REMOTE_SUBNET="$DUCK_VPN_REMOTE_SUBNET"
EOF

systemctl enable strongswan-starter >/dev/null
systemctl restart strongswan-starter
sleep 2

# Bring the tunnel in line with the network the duck is on right now.
"$LIBDIR/vpn_guard.sh" up
