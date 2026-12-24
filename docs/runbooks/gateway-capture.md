# Gateway capture runbook

A factory-fresh gateway can only be observed once. Do stages in order. Save
everything under `captures/` (gitignored: it holds Ubiquiti code, certificates
and credentials).

Set `GW` to the gateway's IP and `CONSOLE=root@<console>`.

## Stage 0: before plugging it in

- [ ] Note MAC and model from the label.
- [ ] Put its switch port on the Protect VLAN.
- [ ] Allow this computer to reach the VLAN on TCP 22/443/8571 and UDP 10001.
- [ ] Start a console capture (streams here, writes nothing on the console):

      ssh $CONSOLE 'tcpdump -i enp0s2 -U -w - "ether host <gateway-mac>"' > captures/console.pcap

## Stage 1: plugged in, NOT adopted

Do not click Adopt yet.

- [ ] Discovery reply:

      python3 tools/discovery_probe.py --target $GW --save captures/discovery-factory.json

  If there is no reply across VLANs, run it from the console:

      ssh $CONSOLE python3 - < tools/discovery_probe.py

- [ ] Ports: `nc -zv $GW 22 80 443 8381 8571 8761`
- [ ] Certificates:

      for p in 443 8571; do openssl s_client -connect $GW:$p -showcerts </dev/null > captures/cert-$p.txt 2>&1; done

- [ ] `curl -ski https://$GW/ > captures/web-root.txt`
- [ ] Try SSH with the factory login (`ui`/`ui`, then `ubnt`/`ubnt`). If it works:

      ssh ubnt@$GW 'cat /etc/version; ps w; netstat -lntup' > captures/factory-state.txt
      ssh ubnt@$GW 'tar -cf - /etc /usr/bin/lorabrd /usr/www 2>/dev/null' > captures/factory-files.tar

- [ ] Record the firmware version.

## Stage 2: adoption

- [ ] Keep the console capture running. If SSH worked, follow the gateway log:

      ssh ubnt@$GW 'logread -f' | tee captures/gateway-adopt.log

- [ ] Follow Protect's logs (list the directory and pick the device and discovery logs):

      ssh $CONSOLE ls -t /srv/unifi-protect/logs

- [ ] Click Adopt in Protect. Note the time.
- [ ] Wait until it shows connected and any firmware update finishes.

## Stage 3: after adoption

Adoption is expected to replace the factory login and may disable SSH. Keep the
factory SSH session from stage 2 open and use it for as long as it survives. No
console password is needed: if SSH is lost, finish the other captures, then
remove the gateway from Protect (or factory reset it) and copy the files again
with the factory login. That shows any updated firmware, but not the adopted
configuration or certificates.

- [ ] Repeat the discovery probe (`discovery-adopted.json`), port scan,
      certificates, state and file copy (`adopted-*`).
- [ ] Record the firmware version again.
- [ ] Stop the captures.

The traffic on 443, 7442 and 8571 is TLS, so the pcap shows connections and
timing, not contents. Contents come from the logs and files.
