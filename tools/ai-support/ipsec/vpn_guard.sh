#!/bin/bash
# Keep the duck's IPSec tunnel to the xiaozhi server up on every network
# except the home Wi-Fi, where the server is reachable directly.
#
# Starting the tunnel while the duck is on the same subnet as the remote
# network breaks local connectivity: both the home LAN route and the IPsec
# route claim 192.168.50.0/24.  That is why the home SSID is an exception.
set -u

HOME_SSID="Xiaomi_xinta"
CONN="duck"
IFACE="wlan0"
REMOTE_SUBNET="192.168.50.0/24"
LOG="/var/log/duck-vpn.log"
IPSEC="/usr/sbin/ipsec"

# Deployments override the defaults above without editing this file.
[ -r /etc/duck-vpn.conf ] && . /etc/duck-vpn.conf

log() { printf '%s %s\n' "$(date -Iseconds)" "$*" >>"$LOG" 2>/dev/null; }

current_ssid() {
    local s
    s=$(nmcli -t -f GENERAL.CONNECTION device show "$IFACE" 2>/dev/null |
        sed 's/^GENERAL\.CONNECTION://')
    if [ -z "$s" ]; then
        s=$(nmcli -t -f ACTIVE,SSID device wifi 2>/dev/null |
            awk -F: '$1=="yes"{print $2; exit}')
    fi
    printf '%s' "$s"
}

virtual_ip() {
    local v
    v=$("$IPSEC" status "$CONN" 2>/dev/null |
        sed -n 's/.*TS \([0-9][0-9.]*\)\/32 ===.*/\1/p' | head -1)
    [ -n "$v" ] && { printf '%s' "$v"; return; }
    ip -4 -o addr show 2>/dev/null |
        awk '$4 ~ /^10\./ {sub(/\/.*/, "", $4); print $4; exit}'
}

# Traffic from the duck and from its Docker containers must leave through the
# tunnel with the virtual IP as source, otherwise the IPsec policy rejects it.
add_snat() {
    local vip=$1
    [ -n "$vip" ] || return 1
    iptables -t nat -C POSTROUTING -d "$REMOTE_SUBNET" -j SNAT --to-source "$vip" 2>/dev/null && return 0
    iptables -t nat -I POSTROUTING 1 -d "$REMOTE_SUBNET" -j SNAT --to-source "$vip" 2>/dev/null
}

drop_snat() {
    local n
    for _ in 1 2 3 4 5; do
        n=$(iptables -t nat -L POSTROUTING --line-numbers -n 2>/dev/null |
            awk -v net="${REMOTE_SUBNET%/*}" '$0 ~ net && /SNAT/ {print $1; exit}')
        [ -n "$n" ] || return 0
        iptables -t nat -D POSTROUTING "$n" 2>/dev/null || return 0
    done
}

tunnel_up() {
    if "$IPSEC" status "$CONN" 2>/dev/null | grep -q ESTABLISHED; then
        add_snat "$(virtual_ip)"
        return 0
    fi
    local i vip
    for i in 1 2 3 4 5 6; do
        log "starting tunnel (attempt $i)"
        "$IPSEC" up "$CONN" >>"$LOG" 2>&1 && break
        sleep 5
    done
    vip=$(virtual_ip)
    if [ -n "$vip" ]; then
        add_snat "$vip"
        log "tunnel established, virtual ip $vip"
        return 0
    fi
    log "tunnel did not come up"
    return 1
}

tunnel_down() {
    "$IPSEC" down "$CONN" >>"$LOG" 2>&1
    drop_snat
    log "tunnel down"
}

main() {
    local action=${1:-up} ssid= i
    case "$action" in
        down|pre-down)
            tunnel_down
            exit 0
            ;;
    esac
    for i in 1 2 3 4 5 6 7 8 9 10; do
        ssid=$(current_ssid)
        [ -n "$ssid" ] && break
        sleep 2
    done
    log "action=$action ssid=${ssid:-<none>}"
    if [ -z "$ssid" ] || [ "$ssid" = "$HOME_SSID" ]; then
        tunnel_down
    else
        tunnel_up
    fi
}

main "$@"
