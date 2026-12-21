"""First login of OneCloud systems with the bootstrap key.

OneCloud images only accept the bootstrap key (an OpenSSH certificate that
paramiko cannot use) for the provider user. The system ``ssh``
client logs in once with that key and authorizes the regular public key
(``<private key>.pub``) for ``cephuser`` and ``root``. Afterwards the node is
reached with paramiko as ``cephuser`` / ``root``.

The passphrase of the bootstrap key is handed to ``ssh`` through an
``SSH_ASKPASS`` helper that reads it from the environment of the child
process; it is never written to disk, put on a command line or logged.
"""

import base64
import os
import re
import stat
import subprocess
import tempfile
import time
from pathlib import Path
from typing import Callable, List, Optional

from cephforge.core.exceptions import SSHError
from cephforge.core.logger import get_logger
from cephforge.core.models import ClusterNode

log = get_logger("bootstrap")

CEPH_USER = "cephuser"
ROOT_USER = "root"
COMMAND_TIMEOUT = 60
FIRST_COMMAND_ATTEMPTS = 20
RETRY_INTERVAL = 15
PASSPHRASE_ENV_VAR = "CEPHFORGE_BOOTSTRAP_PASSPHRASE"  # noqa: S105

_PUB_KEY_RE = re.compile(
    r"^(ssh-[A-Za-z0-9-]+|ecdsa-sha2-[A-Za-z0-9-]+|sk-[A-Za-z0-9@.-]+) "
    r"([A-Za-z0-9+/=]+)(?: .*)?$"
)
_USER_RE = re.compile(r"^[a-z_][a-z0-9_-]{0,31}$")


def read_public_key(private_key_path: str) -> str:
    """Return the public key line stored next to a private key.

    Looks at ``<key>.pub`` and ``<key>-cert.pub``.

    Raises:
        SSHError: If neither file holds a single valid public key line.
    """
    for suffix in (".pub", "-cert.pub"):
        path = Path(private_key_path + suffix)
        if not path.is_file():
            continue
        try:
            lines = path.read_text(encoding="utf-8").strip().splitlines()
        except (OSError, UnicodeDecodeError):
            continue
        if len(lines) == 1 and _PUB_KEY_RE.match(lines[0].strip()):
            return lines[0].strip()
    raise SSHError("The public key of the SSH private key was not found or is invalid.")


def _user_setup_commands(user: str) -> List[str]:
    return [
        f"id {user} >/dev/null 2>&1 || "
        f"(sudo groupadd -f {user} && "
        f"sudo useradd -m -s /bin/bash -g {user} {user})",
        f"echo '{user} ALL=(ALL) NOPASSWD:ALL' | sudo tee /etc/sudoers.d/{user}",
        f"sudo chmod 440 /etc/sudoers.d/{user}",
    ]


def _authorize_commands(
    public_key: str, home: str, owner: Optional[str] = None
) -> List[str]:
    """Idempotent commands appending the key to ``home``/.ssh/authorized_keys."""
    match = _PUB_KEY_RE.match(public_key)
    if not match:
        raise SSHError("The public key is invalid.")
    blob = match.group(2)
    encoded = base64.b64encode(public_key.encode()).decode()
    keys = f"{home}/.ssh/authorized_keys"
    commands = [
        f"sudo mkdir -p {home}/.ssh && sudo chmod 700 {home}/.ssh",
        f"sudo touch {keys}",
        f"(sudo grep -qF '{blob}' {keys} || "
        f"echo '{encoded}' | base64 -d | sudo tee -a {keys})",
        f"sudo chmod 600 {keys}",
    ]
    if owner:
        commands.append(f"sudo chown -R {owner}:{owner} {home}/.ssh")
    return commands


def setup_commands(public_key: str) -> List[str]:
    """Return the remote commands that authorize ``public_key``."""
    return (
        _user_setup_commands(CEPH_USER)
        + _authorize_commands(public_key, f"/home/{CEPH_USER}", owner=CEPH_USER)
        + _authorize_commands(public_key, "/root")
        + [
            "sudo sed -i 's/^.*PermitRootLogin.*/PermitRootLogin prohibit-password/' "
            "/etc/ssh/sshd_config.d/00-complianceascode-hardening.conf "
            "2>/dev/null || true",
            "sudo sed -i 's/^.*PermitRootLogin.*/PermitRootLogin prohibit-password/' "
            "/etc/ssh/sshd_config 2>/dev/null || true",
            "sudo systemctl restart sshd 2>/dev/null || "
            "sudo systemctl restart ssh 2>/dev/null || true",
            "sudo touch /ceph-qa-ready",
        ]
    )


def _ssh_base(node: ClusterNode, known_hosts: Path) -> List[str]:
    """Return the ``ssh`` command line up to the remote command.

    Unknown host keys are accepted (and remembered in a file of the run
    directory only) unless strict host key checking is requested; then only
    the user's ``known_hosts`` is trusted.
    """
    if node.strict_host_key_checking:
        host_key_options = ["-o", "StrictHostKeyChecking=yes"]
    else:
        host_key_options = [
            "-o",
            "StrictHostKeyChecking=accept-new",
            "-o",
            f"UserKnownHostsFile={known_hosts}",
        ]
    return (
        [
            "ssh",
            "-i",
            node.bootstrap_key_path,
            "-o",
            "IdentitiesOnly=yes",
            "-o",
            "BatchMode=no" if node.bootstrap_key_password else "BatchMode=yes",
        ]
        + host_key_options
        + [
            "-o",
            "LogLevel=ERROR",
            "-o",
            "ConnectTimeout=30",
            "--",
            f"{node.root_username}@{node.ip_address}",
        ]
    )


def bootstrap_node(
    node: ClusterNode,
    run_dir: Path,
    runner: Callable[..., "subprocess.CompletedProcess[str]"] = subprocess.run,
    sleep_fn: Callable[[float], None] = time.sleep,
) -> None:
    """Authorize the regular key of a OneCloud node and switch the node users.

    After success ``node.username`` is ``cephuser`` and ``node.root_username``
    is ``root`` so the following paramiko connections use them. Command output
    is never logged.

    Raises:
        SSHError: If the key or user is unusable or a command fails.
    """
    if not _USER_RE.match(node.root_username):
        raise SSHError("The bootstrap user name is invalid.")
    public_key = read_public_key(node.private_key_path)
    commands = setup_commands(public_key)
    base = _ssh_base(node, Path(run_dir) / "bootstrap_known_hosts")

    env = None
    askpass_name = None
    if node.bootstrap_key_password:
        fd, askpass_name = tempfile.mkstemp(
            dir=run_dir, prefix=".askpass-", suffix=".sh"
        )
        with os.fdopen(fd, "w", encoding="utf-8") as stream:
            stream.write(f'#!/bin/sh\nprintf "%s\\n" "${PASSPHRASE_ENV_VAR}"\n')
        os.chmod(askpass_name, stat.S_IRWXU)
        env = dict(os.environ)
        env.update(
            {
                "SSH_ASKPASS": askpass_name,
                "SSH_ASKPASS_REQUIRE": "force",
                "DISPLAY": ":0",
                PASSPHRASE_ENV_VAR: node.bootstrap_key_password,
            }
        )

    log.info("OneCloud bootstrap login on node %s", node.id)
    try:
        for index, command in enumerate(commands):
            attempts = FIRST_COMMAND_ATTEMPTS if index == 0 else 1
            for attempt in range(1, attempts + 1):
                try:
                    result = runner(
                        base + [command],
                        capture_output=True,
                        text=True,
                        timeout=COMMAND_TIMEOUT,
                        env=env,
                        check=False,
                    )
                    failed = result.returncode != 0
                except subprocess.TimeoutExpired:
                    failed = True
                if not failed:
                    break
                if attempt == attempts:
                    raise SSHError(
                        f"The bootstrap login of node {node.id} "
                        f"({node.ip_address}) failed."
                    )
                log.warning(
                    "Bootstrap command on node %s failed (attempt %d/%d)",
                    node.id,
                    attempt,
                    attempts,
                )
                sleep_fn(RETRY_INTERVAL)
    finally:
        if askpass_name:
            try:
                os.unlink(askpass_name)
            except OSError:
                pass

    node.close()
    node.username = CEPH_USER
    node.root_username = ROOT_USER
    log.info("OneCloud bootstrap finished on node %s", node.id)
