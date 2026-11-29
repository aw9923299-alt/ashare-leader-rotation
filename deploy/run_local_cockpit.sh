#!/usr/bin/env bash
set -euo pipefail

# A published loopback port needs a bridged namespace. Allow socket replies and
# the local health probe before handing control to the unprivileged API process.
test "$(cat /proc/sys/net/ipv6/conf/all/disable_ipv6)" = 1
iptables -w -P OUTPUT DROP
iptables -w -F OUTPUT
iptables -w -A OUTPUT -m conntrack --ctstate ESTABLISHED -j ACCEPT
iptables -w -A OUTPUT -o lo -d 127.0.0.1/32 -p tcp -m tcp --dport 8000 -j ACCEPT
quote_host=""
if [[ ${PHASE7A_API_READ_ONLY:-1} == 0 && ${PHASE12_DOCKER_INTERACTIVE:-0} == 1 && ${PHASE12_LIVE_QUOTES:-0} == 1 ]]; then
    case "${PHASE12_LIVE_QUOTES_PROVIDER:-tencent_https}" in
        tencent_https) quote_host=qt.gtimg.cn ;;
        sina_https) quote_host=hq.sinajs.cn ;;
    esac
fi
if [[ ${PHASE7A_API_READ_ONLY:-1} == 0 && ( -n ${PHASE11_MARKET_PORT:-} || -n "$quote_host" ) ]]; then
    iptables -w -A OUTPUT -d 127.0.0.11/32 -p udp -m conntrack --ctorigdstport 53 -j ACCEPT
    iptables -w -A OUTPUT -d 127.0.0.11/32 -p tcp -m conntrack --ctorigdstport 53 -j ACCEPT
fi
if [[ ${PHASE7A_API_READ_ONLY:-1} == 0 && -n ${PHASE11_MARKET_PORT:-} ]]; then
    [[ -n ${TUSHARE_TOKEN:-} && -n ${TUSHARE_HTTP_URL:-} && $PHASE11_MARKET_PORT =~ ^[0-9]{1,5}$ ]]
    iptables -w -A OUTPUT -p tcp -m tcp --dport "$PHASE11_MARKET_PORT" -j ACCEPT
fi
if [[ -n "$quote_host" ]]; then
    # Local DNS proxies may give the selected host a synthetic address. Allow
    # only the resolved /32 and leave hostname verification to HTTPS.
    quote_addrs="$(timeout 8 python -c '
import ipaddress, socket, sys
try:
    addresses = {ipaddress.IPv4Address(row[4][0]) for row in socket.getaddrinfo(sys.argv[1], 443, socket.AF_INET, socket.SOCK_STREAM)}
    synthetic = ipaddress.IPv4Network("198.18.0.0/15")
    print("\n".join(str(address) for address in sorted(addresses) if address.is_global or address in synthetic))
except OSError:
    pass
' "$quote_host" || true)"
    while IFS= read -r ip; do
        [[ -z "$ip" ]] || iptables -w -A OUTPUT -d "$ip/32" -p tcp -m tcp --dport 443 -j ACCEPT
    done <<< "$quote_addrs"
fi
# Use the Linux filesystem for the observer's SQLite WAL shared memory.
observer_dir=/data/shadow/observer_v15
if mountpoint -q "$observer_dir"; then
    chown 10001:10001 "$observer_dir"
fi
exec setpriv --reuid 10001 --regid 10001 --clear-groups --bounding-set=-all \
    --inh-caps=-all --ambient-caps=-all --no-new-privs bash deploy/run_daily_shadow.sh "$@"
