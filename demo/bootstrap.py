"""Create per-project keys on first start. Only demo-owned volumes are mounted."""

import os
import secrets
from pathlib import Path


def provision(root: Path) -> None:
    def key(name: str) -> str:
        target = root / "gate" / name
        if target.exists():
            value = target.read_text()
            if len(value) != 64:
                raise RuntimeError(f"Damaged demo configuration: {name}")
            return value
        value = secrets.token_hex(32)
        write(target, value)
        return value

    def write(target: Path, value: str, uid: int = 10001) -> None:
        temporary = target.with_suffix(".tmp")
        temporary.write_text(value)
        temporary.chmod(0o400)
        os.chown(temporary, uid, uid)
        temporary.replace(target)

    key("gateway.hmac-secret")
    key("jobs.metrics-secret")
    write(root / "database" / "password", key("spring.datasource.password"), 70)
    write(root / "worker" / "handoff", key("jobs.hmac-secret"))
    write(root / "identity" / "proxy", key("jobs.proxy-secret"))
    os.chown(root / "evaluation", 10001, 10001)


if __name__ == "__main__":
    provision(Path("/volumes"))
