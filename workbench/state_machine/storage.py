"""Atomic state-machine file storage."""

from __future__ import annotations

import os
from pathlib import Path
import tempfile

from .models import StateMachine, StateMachineError, check_machine_id

MAX_FILE_BYTES = 2 * 1024 * 1024


def read_document(path: Path) -> str:
    with path.open("rb") as stream:
        data = stream.read(MAX_FILE_BYTES + 1)
    if len(data) > MAX_FILE_BYTES:
        raise StateMachineError("JSON 文件超过 2 MiB")
    return data.decode("utf-8-sig")


def write_atomic(target: Path, data: str) -> None:
    target.parent.mkdir(parents=True, exist_ok=True)
    temporary = None
    try:
        with tempfile.NamedTemporaryFile("w", encoding="utf-8", newline="\n", dir=target.parent,
                                         prefix=".testbox-", suffix=".tmp", delete=False) as stream:
            temporary = Path(stream.name)
            stream.write(data)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, target)
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)


class StateMachineStore:
    def __init__(self, root: Path | str):
        self.root = Path(root)

    def list(self) -> list[Path]:
        if not self.root.exists():
            return []
        return sorted(self.root.glob("*.json"), key=lambda path: path.name.casefold())

    def load(self, path: Path | str) -> StateMachine:
        return StateMachine.from_json(read_document(Path(path)))

    def save(self, machine: StateMachine, path: Path | str | None = None) -> Path:
        check_machine_id(machine.id)
        target = Path(path) if path is not None else self.root / f"{machine.id}.json"
        write_atomic(target, machine.to_json())
        return target
