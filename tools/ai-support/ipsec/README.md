# IPSec VPN for the roaming duck

The duck reaches the xiaozhi server at `192.168.50.189` (MQTT `1883/tcp`,
audio `8884/udp`) through the router's IPSec VPN server whenever it is not on
the home Wi-Fi.  No port forwarding of `1883` or `8884` is involved.

## Router side (ASUS RT-AC86U)

* VPN Server → IPSec VPN, IKEv2, EAP-MSCHAPv2 user `duck`.
* Export the router CA (`.der`) from the same page; it is *not* a secret but
  it is unique per router, so it is not committed here.
* The router hands out `10.10.10.x` to VPN clients and routes
  `192.168.50.0/24` over the tunnel.

## Why EAP and not PSK

The AC86U answers an IKEv1 PSK/XAuth attempt with `INVALID_PAYLOAD_TYPE` and
an IKEv2 PSK attempt with `CERT ... EAP/REQ/ID`: client authentication is
EAP-MSCHAPv2 and the server authenticates with a self-signed certificate
issued by `CN=ASUS RT-AC86U-1FA8 Root CA`.  strongSwan needs that CA in
`/etc/ipsec.d/cacerts`, otherwise the tunnel fails with
`no issuer certificate found`.

## Why the home Wi-Fi is an exception

`rightsubnet=192.168.50.0/24` installs a route for exactly the same network
the duck sits on at home.  With both routes present, LAN TCP connections are
reset while ICMP still works.  `vpn_guard.sh` therefore keeps the tunnel down
on the home SSID and up everywhere else.

## Files installed on the board

| Path | Purpose |
| --- | --- |
| `/etc/ipsec.conf` | `conn duck`: IKEv2 + EAP, `auto=add` only |
| `/etc/ipsec.secrets` | `duck : EAP "..."` (mode 600) |
| `/etc/ipsec.d/cacerts/asus-root.pem` | router CA |
| `/etc/duck-vpn.conf` | home SSID and remote subnet |
| `/usr/local/lib/xgoduck-ai-support/vpn_guard.sh` | up/down logic |
| `/etc/NetworkManager/dispatcher.d/90-duck-vpn` | triggers the guard on SSID changes |

## Source address for the tunnel

The IPsec policy only matches packets whose source is the virtual IP
(`10.10.10.x`).  Traffic from the host and from Docker containers is
therefore SNATed to that address when the tunnel is up:

```
iptables -t nat -I POSTROUTING 1 -d 192.168.50.0/24 -j SNAT --to-source 10.10.10.x
```

The rule is removed when the tunnel goes down.

## Install

```sh
scp tools/ai-support/ipsec/* arduino@<board>:/tmp/ipsec/
ssh arduino@<board> 'sudo DUCK_VPN_CA_DER=/tmp/asus-root.der \
    DUCK_VPN_EAP_PASSWORD=... bash /tmp/ipsec/install.sh'
```

## Verify

```sh
sudo ipsec status duck          # ESTABLISHED, TS 10.10.10.x/32 === 192.168.50.0/24
sudo cat /var/log/duck-vpn.log  # action=up ssid=..., tunnel established
nc -z 192.168.50.189 1883       # from the board while off the home network
```
