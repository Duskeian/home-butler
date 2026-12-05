import getpass
import json
import os
import secrets
import subprocess
from datetime import datetime, timedelta, timezone
from pathlib import Path

from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from cryptography.x509.oid import NameOID

source = Path(__file__).parent
home = Path.home()
base = ["ssh", "-o", "BatchMode=yes", "-o", "StrictHostKeyChecking=yes", "-o", "ConnectTimeout=6"]
cloud = [*base, "-i", str(home / ".ssh/id_ed25519"), "admin@203.0.113.10"]
edge = [*base, "root@192.168.1.2"]


def remote(host, command, data=None, capture=False):
    return subprocess.run([*host, command], input=data, stdout=subprocess.PIPE if capture else None,
                          check=True, timeout=45).stdout


def source_bytes(name):
    return (source / name).read_text(encoding="utf-8-sig").replace("\r\n", "\n").encode()


def main():
    recovery = Path(os.environ.get("RECOVERY_KEY_DIR", str(home / ".home-butler-recovery-keys")))
    recovery.mkdir(exist_ok=True)
    identity = subprocess.check_output(["whoami"], text=True).strip()
    subprocess.run(["icacls", str(recovery), "/inheritance:r", "/grant:r", identity + ":(OI)(CI)F"], check=True, stdout=subprocess.DEVNULL)
    private_file = recovery / "recovery-key.pem"
    cert_file = recovery / "recovery.crt"
    if not private_file.exists():
        now = datetime.now(timezone.utc)
        key = rsa.generate_private_key(public_exponent=65537, key_size=3072)
        name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "Household backup recovery")])
        cert = x509.CertificateBuilder().subject_name(name).issuer_name(name).public_key(key.public_key()).serial_number(
            x509.random_serial_number()).not_valid_before(now - timedelta(days=1)).not_valid_after(
            now + timedelta(days=3650)).sign(key, hashes.SHA256())
        private_file.write_bytes(key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
                                                  serialization.NoEncryption()))
        cert_file.write_bytes(cert.public_bytes(serialization.Encoding.PEM))
    edgepath = "/mnt/nvme_data/docker/household-monitor"
    cloudpath = "/etc/household-monitor"
    remote(edge, "umask 077; mkdir -p " + edgepath)
    remote(cloud, "sudo -n install -d -m 700 /etc/household-monitor; sudo -n install -d -m 755 /opt/household-monitor")
    cfg_bytes = remote(cloud, f"sudo -n sh -c 'if test -f {cloudpath}/config.json; then cat {cloudpath}/config.json; fi'", capture=True)
    if cfg_bytes:
        cfg = json.loads(cfg_bytes)
    else:
        cfg = {"ingest": secrets.token_urlsafe(32)}
    auth = remote(edge, """docker exec feishu-notify python3 -c 'import sys,json; sys.path.insert(0,"/app"); import server; print(json.dumps(dict(app_id=server.APP_ID,app_secret=server.APP_SECRET,target=server.TARGET_OPEN_ID)))'""", capture=True)
    cfg.pop("viewer", None)
    cfg.update(bind="100.64.0.10", site_b="100.64.0.12", feishu=json.loads(auth))
    if not all(cfg["feishu"].values()):
        raise ValueError("Existing Feishu credentials unavailable")
    remote(cloud, f"sudo -n sh -c 'umask 077; cat > {cloudpath}/config.next; mv {cloudpath}/config.next {cloudpath}/config.json'", json.dumps(cfg).encode())
    remote(edge, f"umask 077; cat > {edgepath}/ingest.curl; printf '{{}}' > {edgepath}/empty.json",
           ('header = "Authorization: Bearer ' + cfg["ingest"] + '"\n').encode())
    remote(edge, f"umask 077; cat > {edgepath}/recovery.crt", cert_file.read_bytes())
    remote(edge, f"umask 077; cat > {edgepath}/edge.next; /bin/sh -n {edgepath}/edge.next && mv {edgepath}/edge.next {edgepath}/edge.sh", source_bytes("edge.sh"))
    remote(cloud, "sudo -n tee /opt/household-monitor/monitor.py >/dev/null", source_bytes("monitor.py"))
    remote(cloud, "sudo -n tee /etc/systemd/system/household-monitor.service >/dev/null", source_bytes("household-monitor.service"))
    remote(cloud, "sudo -n systemctl daemon-reload && sudo -n systemctl enable --now household-monitor && sudo -n systemctl restart household-monitor")


if __name__ == "__main__":
    main()
