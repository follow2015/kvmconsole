"""Filesystem side of the image catalogue: bounded streaming intake, hashing and relocation."""

import asyncio
import fcntl
import hashlib
import os
import shutil
from collections.abc import AsyncIterator, Callable
from dataclasses import dataclass
from pathlib import Path
from uuid import UUID, uuid4

QCOW2_MAGIC = b"QFI\xfb"
CHUNK = 1 << 20
INCOMING = ".incoming"


class StoreError(Exception):
    pass


class InvalidImage(Exception):
    pass


class TooLarge(InvalidImage):
    pass


class UploadBusy(StoreError):
    """Another request is appending to the same upload."""


class OffsetMismatch(StoreError):
    def __init__(self, current: int):
        super().__init__(f"upload offset mismatch; the server holds {current} bytes")
        self.current = current


@dataclass(frozen=True)
class Received:
    path: Path
    size: int
    sha256: str


def hash_file(path: Path, progress: Callable[[int], None] | None = None) -> tuple[int, str]:
    digest = hashlib.sha256()
    size = 0
    with path.open("rb") as handle:
        while chunk := handle.read(CHUNK):
            digest.update(chunk)
            size += len(chunk)
            if progress is not None:
                progress(size)
    return size, digest.hexdigest()


def check_qcow2(path: Path) -> None:
    with path.open("rb") as handle:
        if handle.read(4) != QCOW2_MAGIC:
            raise InvalidImage("not a qcow2 image")


class ImageStore:
    def __init__(self, root: str | Path):
        self.root = Path(root)

    @staticmethod
    def validate_root(path: str | Path) -> Path:
        root = Path(path)
        if not root.is_absolute() or ".." in root.parts:
            raise StoreError("store path must be absolute without '..'")
        try:
            root.mkdir(parents=True, exist_ok=True)
            if root.is_symlink():
                raise StoreError("store path must not be a symlink")
            (root / INCOMING).mkdir(exist_ok=True)
            probe = root / INCOMING / f".probe-{uuid4().hex}"
            probe.write_bytes(b"x")
            probe.unlink()
        except OSError as exc:
            raise StoreError(f"store path is not writable: {exc.strerror or exc}") from exc
        return root

    @property
    def incoming(self) -> Path:
        return self.root / INCOMING

    def final_path(self, image_id: UUID) -> Path:
        return self.root / f"{image_id}.qcow2"

    def part_path(self, image_id: UUID) -> Path:
        return self.incoming / f"{image_id}.part"

    def chunk_path(self, image_id: UUID) -> Path:
        return self.incoming / f"{image_id}.chunks"

    def chunk_offset(self, image_id: UUID) -> int:
        try:
            return self.chunk_path(image_id).stat().st_size
        except FileNotFoundError:
            return 0

    def discard_chunks(self, image_id: UUID) -> None:
        self.chunk_path(image_id).unlink(missing_ok=True)

    async def append(
        self, image_id: UUID, offset: int, chunks: AsyncIterator[bytes], max_bytes: int
    ) -> int:
        """Append one resumable-upload chunk at exactly ``offset``; returns the new length.

        Bytes that arrived before a dropped connection are kept, so the client resumes from
        ``chunk_offset``. A chunk that would exceed ``max_bytes`` is rolled back entirely.
        """
        self.validate_root(self.root)
        path = self.chunk_path(image_id)
        fd = await asyncio.to_thread(os.open, path, os.O_RDWR | os.O_CREAT, 0o600)
        try:
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except OSError as exc:
                raise UploadBusy("another chunk is being received for this image") from exc
            current = os.fstat(fd).st_size
            if offset != current:
                raise OffsetMismatch(current)
            size = current
            try:
                async for chunk in chunks:
                    if not chunk:
                        continue
                    if size + len(chunk) > max_bytes:
                        raise TooLarge(f"image exceeds {max_bytes} bytes")
                    await asyncio.to_thread(os.pwrite, fd, chunk, size)
                    size += len(chunk)
            except TooLarge:
                await asyncio.to_thread(os.ftruncate, fd, current)
                raise
            await asyncio.to_thread(os.fsync, fd)
            return size
        finally:
            os.close(fd)

    def finish(self, image_id: UUID) -> Received:
        """Verify an assembled chunked upload: qcow2 magic and the sha256 of every byte."""
        path = self.chunk_path(image_id)
        if not path.is_file():
            raise InvalidImage("no upload in progress")
        try:
            check_qcow2(path)
            size, digest = hash_file(path)
        except OSError as exc:
            raise StoreError(f"cannot read upload: {exc.strerror or exc}") from exc
        return Received(path, size, digest)

    async def receive(self, chunks: AsyncIterator[bytes], max_bytes: int) -> Received:
        self.validate_root(self.root)
        target = self.incoming / f"{uuid4().hex}.upload"
        digest = hashlib.sha256()
        size = 0
        head = b""
        try:
            handle = await asyncio.to_thread(target.open, "xb")
            try:
                async for chunk in chunks:
                    if not chunk:
                        continue
                    size += len(chunk)
                    if size > max_bytes:
                        raise TooLarge(f"image exceeds {max_bytes} bytes")
                    if len(head) < 4:
                        head = (head + chunk)[:4]
                    digest.update(chunk)
                    await asyncio.to_thread(handle.write, chunk)
                await asyncio.to_thread(handle.flush)
                await asyncio.to_thread(os.fsync, handle.fileno())
            finally:
                await asyncio.to_thread(handle.close)
            if head != QCOW2_MAGIC:
                raise InvalidImage("not a qcow2 image")
            return Received(target, size, digest.hexdigest())
        except BaseException:
            target.unlink(missing_ok=True)
            raise

    def commit(self, source: Path, image_id: UUID) -> Path:
        final = self.final_path(image_id)
        try:
            source.replace(final)
            directory = os.open(self.root, os.O_RDONLY)
            try:
                os.fsync(directory)
            finally:
                os.close(directory)
        except OSError as exc:
            raise StoreError(f"cannot commit image: {exc.strerror or exc}") from exc
        return final

    def remove(self, image_id: UUID) -> None:
        for path in (
            self.final_path(image_id),
            self.part_path(image_id),
            self.chunk_path(image_id),
        ):
            path.unlink(missing_ok=True)
        Path(f"{self.part_path(image_id)}.aria2").unlink(missing_ok=True)

    def copy_verified(self, image_id: UUID, source_root: Path, sha256: str) -> None:
        origin = source_root / f"{image_id}.qcow2"
        staging = self.incoming / f"{image_id}.copy"
        try:
            shutil.copyfile(origin, staging)
            _, digest = hash_file(staging)
            if digest != sha256:
                raise StoreError(f"hash mismatch while copying {image_id}")
            self.commit(staging, image_id)
        except OSError as exc:
            raise StoreError(f"copy {image_id}: {exc.strerror or exc}") from exc
        finally:
            staging.unlink(missing_ok=True)
