#!/usr/bin/env bash
# Does harden-runner's `egress-policy: block` really block on this runner?
# Run it in a job that allows github.com:443 and not the other two.
#
# Exit 0: blocking works. 1: it doesn't. 2: not measured. 1 wins over 2.
# The last line is `iface=<name>`, because the result depends on it: agents before
# v0.18.2 (harden-runner v2.24.0) put their firewall rules on eth0, and AWS-hosted
# runners don't have one, so raw IP traffic got out there while the job was green.
#
# Both must be REFUSED (curl 7). A timeout (28) proves nothing: the host may be
# down. The raw IP isn't 1.1.1.1, 8.8.8.8 or 8.8.4.4, because the agent lets its own
# user, root, reach those with the block on.
#
# No `set -e`: a blocked request is a non-zero exit, and it is the good case.
set -u

failed=0
unmeasured=0

ok=0
for i in 1 2 3 4 5; do
  [ "$i" -eq 1 ] || sleep "${PROBE_SLEEP:-1}"
  curl -sS -o /dev/null --max-time 10 https://github.com && ok=$((ok + 1))
done
echo "allowed: $ok of 5 requests to github.com succeeded"
[ "$ok" -eq 5 ] || failed=1

# must_be_refused <label> <host> <curl exit code>
must_be_refused() {
  case "$3" in
    7) echo "$1: refused" ;;
    # TLS error, empty reply, reset, bad certificate: the connection was made.
    0 | 35 | 52 | 56 | 60)
      echo "$1: REACHED $2 (curl $3)"
      failed=1
      ;;
    *)
      echo "$1: NOT MEASURED (curl $3)"
      unmeasured=1
      ;;
  esac
}

# The agent answers an unlisted name with an address of its own, which it blocks.
rc=0
curl -sS -o /dev/null --max-time 6 https://example.com || rc=$?
must_be_refused "unlisted name" example.com "$rc"

rc=0
curl -ksS -o /dev/null --max-time 6 https://1.0.0.1 || rc=$?
must_be_refused "raw IP" 1.0.0.1 "$rc"

iface=$(ip route show default | sed -n '1s/.* dev \([^ ]*\).*/\1/p')
echo "iface=${iface:-unknown}"

[ "$failed" -eq 0 ] || exit 1
[ "$unmeasured" -eq 0 ] || exit 2
