# Installing winbench: runbook for an AI agent

This file is written for an AI coding agent (Claude Code, Codex, pi, Cursor and similar) that installs
winbench for its user. A human can follow it too; [README.md](../README.md#getting-started) has the same
steps in shorter form.

Work through the phases in order. Each phase says what to run and what result to expect. Do not skip a
check because the previous phase "probably" worked: every phase depends on the one before it.

## Ground rules

- **Ask, do not guess.** Every value in `winbench.conf` describes the user's own infrastructure. Discover
  candidates with the read-only commands below, show them to the user, and let the user confirm them.
- **Stop at the marked points** (**STOP: ask the user**). They change the Proxmox host, its firewall, or
  the VM, and the user must agree first.
- **Never read, print or copy** `~/.config/winbench/token` or the private gate key. Scripts move them
  where they need to go.
- **Never commit `winbench.conf`.** It is git-ignored; keep it that way. Do not paste its values into
  issues, commits or anything outside this machine.
- **Run commands from the repository root.** All scripts are bash; call them as `bash scripts/...` if the
  user's shell is not bash.
- **If a step fails, stop and report** the command, its output and what you think it means. Do not edit
  the scripts to get past an error unless the user asks you to.

## Phase 0: check the prerequisites

Run these on the user's computer:

```bash
uname -s                      # Darwin or Linux
command -v bash ssh openssl zip uv
command -v claude pi          # at least one MCP client
```

Missing tools: tell the user what is missing and how to get it (`uv` from https://docs.astral.sh/uv/).

Then ask the user (one message, all questions at once):

1. The ssh destination of the Proxmox VE host with root access, for example `root@pve.lan`. It must
   already work with the user's own key: check with `ssh -o BatchMode=yes <host> true`.
2. Which Windows 11 VM to use. If they do not know the id, list the VMs (phase 1) and let them pick.
3. Which MCP clients to register winbench with: Claude Code, pi, or both.

## Phase 1: discover the values (read-only)

These commands only read. Run them over the user's root ssh, replacing `<host>` and `<vmid>`:

| Value | Command | What to look for |
|---|---|---|
| VM list | `ssh <host> qm list` | id, name and status of each VM |
| Bridge | `ssh <host> "qm config <vmid> \| grep ^net0"` | `bridge=vmbrN` |
| Guest agent | `ssh <host> qm agent <vmid> ping` | exits 0 with no output; anything else means the QEMU guest agent is not running in the VM |
| VM address | `ssh <host> qm guest cmd <vmid> network-get-interfaces` | the IPv4 address of the VM's network adapter (not `127.0.0.1`, not `169.254.x.x`) |
| VM network | `ssh <host> ip -4 -br addr show <bridge>` | the host's address on the bridge with its prefix, for example `10.0.0.1/24` means `10.0.0.0/24` |
| Disk storage | `ssh <host> "qm config <vmid> \| grep -E '^(scsi\|virtio\|sata\|ide)[0-9]'"` and `ssh <host> pvesm status` | the disks must live on a `zfspool` storage, or snapshots and rollback will not work |
| Tunnel port | `lsof -nP -iTCP:18765 -sTCP:LISTEN` (on the user's computer) | no output means the default port 18765 is free |

The VM must also have a local administrator account named `admin` that logs on automatically, and a fixed
IPv4 address. You cannot check these from outside before the agent runs; ask the user to confirm them.
If the VM is not set up that way, stop and tell the user what is missing: this runbook does not create or
configure the Windows VM itself.

Present the results as a table and ask the user to confirm or correct each one:

| Setting | Meaning | Default |
|---|---|---|
| `WINBENCH_PVE_HOST` | ssh destination of the Proxmox host | none, ask |
| `WINBENCH_VMID` | Proxmox id of the Windows VM | none, ask |
| `WINBENCH_VM_IP` | the VM's fixed IPv4 address | from discovery |
| `WINBENCH_VM_NET` | the VM's network in CIDR form; the agent's firewall rule allows only this | from discovery |
| `WINBENCH_VM_BRIDGE` | the host bridge the VM is on | from discovery |
| `WINBENCH_GATE_KEY` | path of the restricted ssh key that will be created | `~/.ssh/winbench_gate` |
| `WINBENCH_GATE_BIN` | where the gate is installed on the host | `/usr/local/sbin/winbench-gate` |
| `WINBENCH_TUNNEL_PORT` | local port of the ssh tunnel to the agent | `18765` |

Only the first five need the user's answer; offer the defaults for the rest.

## Phase 2: write the config

```bash
cp winbench.conf.example winbench.conf
chmod 600 winbench.conf
```

Edit `winbench.conf` with the confirmed values. Format: one `KEY=value` per line, no spaces around `=`.
Show the user the final file.

## Phase 3: set up the user's computer

```bash
bash scripts/install-mac.sh            # add --no-pi or --no-claude for a client the user does not use
```

It creates the gate key and the agent token, builds `server/.venv` and registers the MCP server
`winbench`. It works on Linux too, despite the name. Expect `registered MCP server 'winbench' ...` and the
public key printed at the end.

## Phase 4: install the gate on the Proxmox host

**STOP: ask the user.** This copies `host/winbench_gate.py` to the host, writes `/etc/winbench-gate.conf`
and adds one line to `/root/.ssh/authorized_keys`. That line lets the new key run only the gate and open
only one port forward, to the VM's agent port.

```bash
bash scripts/install-host.sh
bash scripts/gate.sh status            # must print the VM's state
bash scripts/gate.sh "status; id"      # must print usage and exit with code 2
```

If the second check does anything other than fail with exit code 2, stop: the key restriction is not in
effect. Report this to the user and do not continue.

## Phase 5: set up the VM

**STOP: ask the user.** This runs `agent/install/setup-vm.ps1` as administrator inside the VM. It installs
Python 3.12, the VC++ runtime and Sysinternals, enables full crash dumps, changes power settings, adds a
firewall rule for the agent port and registers the Scheduled Task `winbench-agent`. It takes several
minutes.

```bash
bash scripts/deploy-vm.sh
```

Then install the Windows debugger (also inside the VM, through the agent):

```bash
RPC_VIA=host bash scripts/rpc.sh run '{"cmd":"winget install --id Microsoft.WinDbg -e --accept-package-agreements --accept-source-agreements --silent","timeout":600}'
```

Microsoft Defender quarantines unsigned builds. Tell the user that, and that turning it off is their call
and has to be done by hand inside the VM (Tamper Protection blocks scripts). Do not try to disable it
yourself.

## Phase 6: fence the VM (recommended)

**STOP: ask the user.** This adds an nftables table on the host that drops all traffic between the VM and
every other guest on the host, IPv6 and ARP included, and turns off the Proxmox per-VM firewall for this VM.
The VM keeps internet access. Explain why it matters: the model is an administrator inside the VM and
runs untrusted programs there.

```bash
bash scripts/install-host.sh --fence
```

## Phase 7: verify

```bash
server/.venv/bin/python -m winbench.doctor
server/.venv/bin/python scripts/smoke-mcp.py
```

`doctor` must report every check as ok; a Defender warning is fine if the user chose to keep it on.
The smoke test must list the tools and end without errors. If a check fails, the README's
[Troubleshooting](../README.md#troubleshooting) section lists the usual causes.

## Phase 8: take the clean snapshot

**STOP: ask the user.** Close any programs you started in the VM first.

```bash
bash scripts/gate.sh snapshot clean
```

`vm_rollback("clean")` returns the VM to this state later. The gate refuses to delete `clean`, so it stays
there even if a model asks to remove it.

## Phase 9: hand over

Tell the user:

- which MCP clients now have `winbench`, and that running sessions need a restart or `/mcp` reconnect to
  see it;
- that the settings live in `winbench.conf` in this checkout (git-ignored);
- that `server/.venv/bin/python -m winbench.doctor` checks the whole chain whenever something breaks.

A first prompt to try: "Open Notepad in the winbench VM, type hello, and describe the screen."
