---
title: Security
lead: How to check a release, what theLB trusts by design, and how to report a vulnerability.
description: theLB security - verifying releases with checksums, attestations and SBOMs, the trust model, and reporting vulnerabilities privately.
section: Reference
order: 7
nav: Security
---

## Report a vulnerability

Please report it **privately**, through GitHub: the repository's **Security** tab, **Report a vulnerability**. Do not open a public issue for it.

Say what you found, which version (`thelb --version`), and how to reproduce it. You will hear back within a week. The fix goes into a patch release of every supported line, and the advisory is published with it, crediting you unless you ask otherwise.

| Version | Supported |
|---|---|
| {{minor}}.x | yes |

Before 1.0, only the latest minor line gets fixes.

## Check a release

Every release has, for each binary:

| File | What it is |
|---|---|
| `thelb-<version>-linux-<arch>` | the binary |
| `....sha256` | its SHA-256 checksum; `SHA256SUMS` has all three |
| `....cdx.json`, `....spdx.json` | its software bill of materials (SBOM), CycloneDX 1.6 and SPDX 2.3: the Go release and every module it was built from |

And GitHub-signed attestations: one saying which workflow built the binary from which commit (build provenance), and one for each SBOM.

```bash
sha256sum -c SHA256SUMS --ignore-missing
gh attestation verify thelb-{{version}}-linux-amd64 --repo dmartsapp/thelb
gh attestation verify thelb-{{version}}-linux-amd64 --repo dmartsapp/thelb --predicate-type https://cyclonedx.org/bom
gh attestation verify thelb-{{version}}-linux-amd64 --repo dmartsapp/thelb --predicate-type https://spdx.dev/Document/v2.3
```

The SBOMs list exactly what is inside the binary, so you can check it against vulnerability databases with your own tools.

## What theLB trusts, by design

These are not vulnerabilities, but you should run theLB with them in mind.

- **The directors' network.** VIPs move by ARP and neighbour discovery, which anyone on the network can answer. IPVS connection sync - multicast to `224.0.0.81`, UDP `8848` - is not authenticated by the kernel: a machine on that network can inject connection entries. Keep the directors on a network that only they and their backends share.
- **The secret files.** A secret lets a machine ask to join; it never lets one in by itself - every new node waits for approval. Keep the files owned by root, mode `0600` (theLB refuses others). After a leak, see [If a secret leaks](approval.md#if-a-secret-leaks).
- **Root on the nodes.** theLB runs as root, with only the capabilities it needs under the unit `thelb generate systemd` prints. Anyone with root on a director can act as that director.
- **The metrics endpoint** is plain HTTP without authentication. Give `--metrics` an address only your monitoring reaches.
- **Kubeconfig files.** A kubeconfig says which server to talk to and which files to send it. Like `kubectl`, theLB trusts the kubeconfig you give it: use only kubeconfigs from people you trust. theLB refuses to send one of its own secrets as a token.

## What theLB checks

theLB checks what it is given where it comes in, and quotes or cleans it where it goes out. Nothing it is given can add a command to a script, a line to a unit or a log, or an escape sequence to your terminal.

| What comes in | What theLB checks |
|---|---|
| Command-line arguments | Before any command reads them: UTF-8, no control characters (newlines, terminal escapes), no characters that reorder text, at most 4096 bytes. Names, addresses, ports and interface names are checked for what they are. |
| Another node's messages | A joining node's name, address, MAC address, fingerprint, hostname, version and member identity; a backend's offers (name, protocol, port, check), heartbeats (at most 4096 VIPs and checks) and version; every message is at most 1 MiB. A backend checks the leader's orders before it changes the kernel. |
| The Kubernetes API | Each Service, Node and EndpointSlice: names, namespaces, ports, protocols, policies. An object an API server would never send is left out, and the director logs `a Kubernetes object left out`. theLB's annotations are checked before use: at most two pools and addresses, and a shared-VIP key like a label's value. |
| Files | Secret files: owned by root, mode `0600`, a regular file - checked at start, before a director waits for anything, and read without following a link, the same file that was checked. Kubeconfigs and the files they name: regular files, at most 1 MiB, nested at most 32 deep, never waited on (a FIFO is refused); tokens are printable ASCII without spaces, at most 16 KiB. |
| Health checks | An HTTP check's path: printable ASCII from `/`, at most 512 characters. |
| The Kubernetes API's answers | No redirect is followed: the token goes only to the API server the kubeconfig names. A page of a list (250 objects) is at most 64 MiB, a whole list at most 1 GiB and 10,000 pages, an event of a watch at most 16 MiB - far above what a real API server sends: Kubernetes keeps an object under 1.5 MiB by default. |

**Limits on what anyone who reaches the control VIP can make a director do:**

- **Connections**: at most 64 from one address in their TLS handshake at once; each handshake ends after 5 seconds; a join that says nothing ends after 10.
- **Joins with a wrong secret**: refused, and logged once a minute for each address, with how many were refused since - a flood of them is not a flood of the log.
- **Nodes waiting for approval**: at most 4 from one address, and 512 in all. Past that, a node is told to ask again later, and the log says why (`join put off`). Approving or refusing those waiting makes room.

| What goes out | How theLB makes it safe |
|---|---|
| `generate commands` | Every value from the cluster's state is one shell word, quoted where needed. |
| `generate systemd` | Arguments quoted as systemd reads them; `%` and `$` escaped. |
| `generate k8s` | What the cluster says is checked before it goes into a file or a script; strings in YAML are quoted. |
| Logs | Values with spaces, quotes or anything not printable are quoted, with the characters escaped. |
| `status`, `doctor`, errors | Control characters shown as `?`. |
| Metrics | Label values escaped as Prometheus reads them. |

The code is checked too: every change passes `make check`, whose lint includes [gosec](https://github.com/securego/gosec), the security checks for Go, on the Linux files and the rest. A finding that is safe by design says why beside it, in a `//nolint:gosec` comment; any other fails the check, and the release with it.

## What is in scope

theLB's own code: the cluster's protocol (mutual TLS 1.3, the join proof, approvals, certificates, revocation), the local socket's authorisation, how secrets are read and kept out of logs, the kernel state it writes, and the metrics endpoint.

The same policy is in the repository's [SECURITY.md](https://github.com/dmartsapp/thelb/blob/main/SECURITY.md).
