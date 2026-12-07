"""Synchronize a local directory with a persistent files target."""

import asyncio
import hashlib
import mimetypes
from pathlib import Path
from dataclasses import dataclass
from collections.abc import AsyncIterator

from meshagent.api import TargetFilesClient
from meshagent.api.client import NotFoundError
from meshagent.api.room_server_client import StorageEntry


def valid_name(name: str) -> bool:
    return name not in {"", ".", ".."} and not any(c in name for c in "/\\\x00")


def destination_path(value: str, *, delete: bool) -> str:
    path = value.rstrip("/")
    if (
        value.startswith("/")
        or "://" in value
        or (path and not all(valid_name(part) for part in path.split("/")))
    ):
        raise ValueError(f"Expected a relative destination directory, got {value!r}")
    if delete and not path:
        raise ValueError(
            "Deletion requires a destination directory below the files root"
        )
    return path


def join(base: str, name: str) -> str:
    return f"{base}/{name}" if base else name


@dataclass(frozen=True)
class LocalFile:
    size: int
    digest: str


@dataclass(frozen=True)
class LocalTree:
    root: Path
    entries: dict[str, LocalFile | None]

    @classmethod
    def read(cls, root: Path) -> "LocalTree":
        if root.is_symlink() or not root.is_dir():
            raise ValueError(f"Expected a local directory: {root}")
        entries: dict[str, LocalFile | None] = {}
        pending = [(root, "")]
        while pending:
            directory, relative = pending.pop()
            for path in sorted(directory.iterdir()):
                path.name.encode("utf-8")
                if not valid_name(path.name) or path.is_symlink():
                    raise ValueError(f"Cannot sync this path: {path}")
                name = join(relative, path.name)
                if path.is_dir():
                    entries[name] = None
                    pending.append((path, name))
                elif path.is_file():
                    with path.open("rb") as stream:
                        digest = hashlib.file_digest(stream, "sha256").hexdigest()
                        size = stream.tell()
                    entries[name] = LocalFile(size, digest)
                else:
                    raise ValueError(f"Cannot sync this path: {path}")
        return cls(root, entries)

    def revision(self) -> str:
        digest = hashlib.sha256()
        for name, file in sorted(self.entries.items()):
            digest.update(b"F" if file else b"D")
            digest.update(name.encode("utf-8") + b"\0")
            if file:
                digest.update(bytes.fromhex(file.digest))
        return digest.hexdigest()


@dataclass
class SyncResult:
    uploaded: int = 0
    unchanged: int = 0
    deleted: int = 0

    def __str__(self) -> str:
        return f"{self.uploaded} uploaded, {self.unchanged} unchanged, {self.deleted} deleted"


async def _upload_chunks(path: Path, expected: LocalFile) -> AsyncIterator[bytes]:
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        while chunk := await asyncio.to_thread(stream.read, 256 * 1024):
            digest.update(chunk)
            yield chunk
    if digest.hexdigest() != expected.digest:
        raise ValueError(f"Local file changed during sync: {path}")


async def _remote_entries(
    client: TargetFilesClient, destination: str, tree: LocalTree, delete: bool
) -> dict[str, StorageEntry] | None:
    if destination:
        try:
            metadata = await client.stat(destination)
        except NotFoundError:
            return None
        if not metadata.is_folder:
            raise ValueError(f"Destination is a file: {destination}")
    entries: dict[str, StorageEntry] = {}
    pending = [""]
    while pending:
        parent = pending.pop()
        async for entry in client.list(join(destination, parent).rstrip("/")):
            if not valid_name(entry.name):
                raise ValueError(f"Unexpected remote filename: {entry.name!r}")
            name = join(parent, entry.name)
            if name in tree.entries or delete:
                entries[name] = entry
                if entry.is_folder and (delete or tree.entries[name] is None):
                    pending.append(name)
    return entries


async def sync_tree(
    client: TargetFilesClient,
    tree: LocalTree,
    destination: str,
    *,
    delete: bool = False,
) -> SyncResult:
    destination = destination_path(destination, delete=delete)
    remote = await _remote_entries(client, destination, tree, delete)
    result = SyncResult()
    if remote is None:
        await client.mkdir(destination)
        remote = {}
    for name in sorted(tree.entries.keys() & remote.keys()):
        if (tree.entries[name] is None) != remote[name].is_folder:
            raise ValueError(
                f"File and directory conflict at {join(destination, name)}"
            )

    for name, file in sorted(tree.entries.items()):
        path = join(destination, name)
        existing = remote.get(name)
        if file is None:
            if existing is None:
                await client.mkdir(path)
            continue
        if existing is not None and existing.size == file.size:
            digest = hashlib.sha256()
            async for chunk in client.download_stream(path):
                digest.update(chunk)
            if digest.hexdigest() == file.digest:
                result.unchanged += 1
                continue
        content_type = mimetypes.guess_type(path)[0] or "application/octet-stream"
        await client.upload(
            path,
            _upload_chunks(tree.root / name, file),
            content_type=content_type,
            overwrite=existing is not None,
        )
        result.uploaded += 1

    if delete:
        for name in sorted(remote.keys() - tree.entries.keys(), reverse=True):
            await client.delete(join(destination, name))
            result.deleted += 1
    return result
