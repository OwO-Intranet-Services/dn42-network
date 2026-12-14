# Hong Kong DN42 pilot

Run the commands from the network repository root. The play targets only
`hkg-01`. It uses the existing controller vault, cached WireGuard key and peer
PSKs. The pilot assumes a fresh Debian 13 amd64 host with a public `eth0`,
static default routes, no other forwarding service and an unused table 400.

## Build and deploy

Build the Linux daemon and control client on the controller. The play also
installs a local `babelctl` client. The simulator stays off the router.

```sh
mkdir -p .artifacts/earthquake
git clone https://github.com/iris-offloading/earthquake.git .artifacts/earthquake/source
git -C .artifacts/earthquake/source checkout --detach 9c6dc2053abc5e3514c529c4fd3ed9847b30c5f7
(
  cd .artifacts/earthquake/source
  export CGO_ENABLED=0 GOOS=linux GOARCH=amd64
  go build -trimpath -o ../eqd ./cmd/eqd
  go build -trimpath -o ../eqctl ./cmd/eqctl
)
ansible-playbook playbooks/earthquake.yaml --syntax-check
ansible-playbook playbooks/earthquake.yaml --limit hkg-01
```

The play reuses the WireGuard inventory. An unresolved endpoint keeps its
listening port and key so the existing peer can initiate a handshake. Reapply
the WireGuard tag after DNS recovers. This behavior is opt-in for this play.

Babel exchanges IRIS routes on the inter-node tunnels and originates only
the two Hong Kong host addresses. Table 400 belongs to Earthquake. Rule
priority 10380 keeps IRIS destinations on the mesh. Priority 10390 keeps
connected peers reachable through their own tunnels.
Priority 10400 selects learned routes for DN42. The main table provides
fallback routes to the mesh and rejects unknown overlay destinations.

The BGP pilot accepts origin-valid native DN42 routes from existing external
peers. The role defaults to receive-only. This play enables one service,
`iris-mesh`, for all four registry-authorized IRIS prefixes. Only locally
originated routes for those allocations may be exported to existing
external peers. Route reflector sessions have both policies closed while
next-hop resolution uses a fixed interface list.

Every five seconds, Earthquake checks TCP port 53 on both IRIS `ns1`
anycast addresses. The firewall requires both connections to use the
internal WireGuard mesh. One failed round withdraws the entire set.
Three consecutive successful rounds allow announcements. The service
never binds these prefixes as local VIPs.

The playbook excludes two paths to the IPv4 DNS anycast address that failed
repeat lookups. Recheck these paths before removing the exceptions.
No new autopeering requests are accepted while the inventory flag is false.

## Refresh the registry snapshot

The play fetches the [DN42 registry snapshot](https://dn42.burble.com/roa/dn42_roa_46.json)
over HTTPS and verifies its timestamp, count and IRIS authorizations. The
service stops at the snapshot's UTC expiry. The startup check also rejects
expired data after a reboot. There is no scheduled updater or local validator.
Refresh before expiry. A changed snapshot restarts BGP and sessions reconverge.

```sh
ssh iris@hkg-01.node.svc.moe 'systemctl cat earthquake | grep ExecCondition'
ansible-playbook playbooks/earthquake.yaml --limit hkg-01 --tags bgp
```

The number after `-lt` in the condition is a Unix timestamp.
Use the full play when changing peer addresses or adding or removing tunnels.

## Verify on the host

```sh
systemctl is-active earthquake-network babeld earthquake
sudo wg show interfaces
sudo babelctl dump
eqctl status
eqctl neighbors
eqctl services
eqctl rib out
curl -fsS http://127.0.0.1:8080/healthz
ip -4 route show proto babel
ip -6 route show proto babel
ip -4 route get 172.20.0.53
ip -6 route get fd42:d42:d42:54::1
sudo journalctl -u earthquake -u babeld --since '10 minutes ago'
```

The Earthquake API listens on IPv4 loopback. The Babel control socket is
inside a root-only directory under `/run/babeld`. Use `sudo babelctl monitor`
for live updates. Runtime changes through either client are transient.

## Disable announcements

Run this on the controller to keep importing routes while disabling exports.
A later playbook run with the normal variables restores the health checks
and permits announcements again.

```sh
ansible-playbook playbooks/earthquake.yaml --limit hkg-01 --tags bgp -e '{"earthquake_announce_iris": false}'
```

## Roll back on the host

Stop Earthquake first so it can withdraw its learned routes. Check table 400
before repurposing it. Stopping the overlay unit disables forwarding and
removes the pilot's rules, packet filter and loopback addresses.

```sh
sudo systemctl disable --now earthquake.service
ip -4 route show table 400
ip -6 route show table 400
sudo systemctl disable --now babeld.service
sudo systemctl disable --now earthquake-network.service
```

For a complete rollback on this dedicated host, disable the pilot's WireGuard
units as well. The configuration files retain the keys for a subsequent rollout.

```sh
for device in $(sudo wg show interfaces); do
  case "$device" in
    node_*|dn42_*) sudo systemctl disable --now "wg-quick@$device.service" ;;
  esac
done
```
