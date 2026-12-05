# Operating the service

On a host every command is `sudo bin/service OPERATION --config /etc/inference.json`;
in a container `podman exec NAME inference OPERATION`. `--format json` gives one JSON
object. Exit codes: 0 done, 1 failed (also: unhealthy, or an upgrade that went back),
2 invalid configuration, 3 not applicable here.

What was tried where: everything on this page runs in CI on every push, on a CPU with
small models, on amd64 and arm64 ([scripts/ci-host.sh](../scripts/ci-host.sh),
[scripts/ci-container.sh](../scripts/ci-container.sh)); two things only in unit tests:
`certificate --new-authority` and the move from an older self-signed certificate. On the
GPU machine of the README only `apply`, `health`, `bench`, `key` and `connect` were used.

## Adding a model

Add an entry to `models` with the file's `url` at a fixed revision (`/resolve/<commit>/`),
its `size` and `sha256` (Hugging Face shows both), its reviewed chat `template` (one of
[templates/](../templates/index.json); `chatml` is a generic one), and options from the
allowlist, then run `upgrade`. The file is checked before it is used
([docs/model-files.md](model-files.md)). Two entries may share one file with different options; the example has
Qwen with and without thinking.

`reasoning: off` keeps a model from thinking before it answers: agents that call tools are
then several times faster, and short answers are not spent on thoughts.

## Changing models and upgrading the engine

Change the configuration (another engine `build` with its `sha256`, other models, other
options), then:

```sh
sudo bin/service upgrade --config /etc/inference.json           # --prune: delete what is no longer named
```

`upgrade` downloads and checks everything first, while the old server keeps running. Then
it switches, restarts and runs `health` (the default model answers, and calls a tool if
its entry says `tools`). If that fails it puts the previous configuration back, restarts
and reports `rolled_back` with the reason, exit code 1. Going back downloads nothing: the
previous engine folder and model files are still there, and the configuration that last
ran healthy is kept in `/etc/inference/applied.json`. A broken download, or a model file
that fails its checks ([model-files.md](model-files.md)), never gets that far: the old
server is not touched, and the reason is in `/var/lib/inference/models/.screening.json`.

`apply` does the same without the way back; use it for the first installation.

**In a container** the engine belongs to the image, so there are two cases:

- *Other models or options* (changed `INFERENCE_MODELS` or configuration file, then a
  restart): the container downloads what is missing and starts. If the default model
  does not answer, it starts the configuration that last ran healthy from
  `/data/state/applied.json` and `status` says `rolled_back` with the reason. With
  `INFERENCE_GO_BACK=0` it exits with code 1 instead, for an orchestrator that keeps the
  previous container.
- *Another engine* means another image tag: stop the container, start the new image on
  the same volumes. If it does not become healthy, start the previous image again; the
  volumes are used the same way by both. Nothing in the image does this for you; an
  orchestrator such as OpsTend does. CI runs this path between a released image and the
  one being built once a release exists.

Engine builds are chosen by hand: a llama.cpp release, its archive's SHA-256, tried
before it is written into `examples/config.json` or `container/engine.json`. Nothing
updates itself.

## ClamAV scan of model files

Off by default. On a host, add `"malware_scan": "on"` to the configuration and run
`upgrade`: it installs the distribution's `clamav` and `clamav-freshclam`, waits for the
first signatures, and scans every model file ClamAV can read whole (up to 2147483645
bytes); files already there are scanned where they are. In a container:
`INFERENCE_MALWARE_SCAN=on`. `status` shows `malware_scan`: the signatures' versions and
age and whether a scan can run. Plan for about 1.2 GB more memory while a file is
scanned. What it adds and what it does not: [model-files.md](model-files.md#clamav).

## Certificates

`apply` (or the container's first start) makes a certificate authority that belongs to
this installation (EC P-256, 10 years) and a server certificate signed by it (825 days)
for `listen.names` / `INFERENCE_NAMES`. `connect` gives clients the authority's
certificate as `ca_pem`. A client that trusts it keeps working through every renewal.

- **Renewal is automatic.** With less than 60 days left the server certificate is
  replaced and the server restarted: on a host by `inference-renew.timer` (daily), in a
  container at start and every 12 hours.
- `certificate` shows names, end dates and days left of both. `status` includes the same.
- `certificate --renew` replaces the server certificate now.
- Changed names: `apply`/`upgrade` (or a container restart) issue a new certificate.
- `certificate --new-authority` replaces the authority too, e.g. after its key may have
  been read. Every client then needs the new `ca_pem`.
- The authority is not renewed by itself. `certificate` and `status` warn when it has
  less than a year left.
- An installation from before the authority existed has one self-signed certificate.
  It is kept until it is due, its names change or `certificate --renew` runs; then the
  authority takes over and clients need the new `ca_pem` once. This move was tried in
  unit tests only.
- A certificate from elsewhere: on a host, not supported. In a container,
  `INFERENCE_TLS_CERT` and `INFERENCE_TLS_KEY`; then nothing here renews it.

The authority's key lies on the machine (`/etc/inference/ca.key`, root only; in a
container `/data/state/ca.key`). Who can read it can pose as this service to its clients.

## Backup and restore

```sh
sudo bin/service backup  --config /etc/inference.json --to /root/inference-backup.tar.gz
sudo bin/service restore --config /etc/inference.json --from /root/inference-backup.tar.gz
podman exec NAME inference backup --to - > inference-backup.tar.gz
```

The archive holds the API keys, the authority and the server certificate with their
private keys: **it is a secret**; it is written with mode 0600 and not encrypted. Models
and the engine are not in it; `apply` downloads them again from the pinned sources.

`restore` checks the whole archive before it writes anything (only the expected file
names, a readable key file, an authority that signed the certificate). On a new machine:
`restore`, then `apply` with the same configuration; clients keep their key and their
`ca_pem`. On a running installation, `restore` restarts the server. In a container:
restore into the state volume with a one-off container, then start the service.

Not in the backup: the configuration file (it is yours) and the measurements.

## Keys

`key --add NAME` prints a new key once, `key --revoke NAME` removes it, `key --list`
shows names. Each restarts the server, because llama.cpp reads its key file at start.
Every key has the same rights (see Limits in the README).

## Metrics

llama.cpp's own `GET /metrics?model=ID` is on, in Prometheus text format, behind the
key like every other path. In router mode the numbers belong to one loaded model, so the
`model` parameter is needed; add `&autoload=false` so that scraping does not load a
model. `/slots` (which shows other clients' prompts) and `/props` changes stay off. This
service adds no metrics of its own.

```sh
curl --cacert ca.pem -H "Authorization: Bearer $KEY" \
  "https://192.0.2.10:9444/metrics?model=qwen3.5-4b&autoload=false"
```

## Removing

`destroy` stops the service and removes unit, fence and timer; models, keys and
certificates stay. `destroy --purge` deletes them too.
