from __future__ import annotations

import asyncio
import hashlib
import io
import os
import re
import shutil
import tempfile
import zipfile
from datetime import datetime, timezone
from pathlib import Path

REPLAY_MAX_BYTES = 20_000_000
REPLAY_EXTENSIONS = {'.pngb', '.cfg', '.vtr'}
REPLAY_DIRECTORY = Path(__file__).resolve().parent.parent / 'data' / 'replays'
_replay_locks: dict[int, asyncio.Lock] = {}


class ReplayExistsError(ValueError):
    def __init__(self, path: Path, revision: tuple[str, str]):
        super().__init__(f'A replay already exists for this operation: {path.name}')
        self.path, self.revision = path, revision


def validate_replay_attachment(filename: str, size: int) -> None:
    # Reject unsafe names rather than silently changing the uploaded filename.
    if (not filename or filename in {'.', '..'} or
            any(c in filename for c in '/\\<>:"|?*') or
            any(ord(c) < 32 for c in filename) or filename.endswith((' ', '.'))):
        raise ValueError('The uploaded filename is not safe to store. Rename the file and retry.')
    if Path(filename).suffix.lower() not in REPLAY_EXTENSIONS:
        raise ValueError('Only .pngb, .cfg, and .vtr files are allowed.')
    if size <= 0:
        raise ValueError('Replay files cannot be empty.')
    if size >= REPLAY_MAX_BYTES:
        raise ValueError('The combined replay upload must be smaller than 20 MB (20,000,000 bytes).')


def validate_replay_attachments(files: list[tuple[str, int]]) -> None:
    if len(files) != 3:
        raise ValueError('Upload exactly three files: one .pngb, one .cfg, and one .vtr.')
    for filename, size in files:
        validate_replay_attachment(filename, size)
    if {Path(name).suffix.lower() for name, _ in files} != REPLAY_EXTENSIONS:
        raise ValueError('Upload exactly one .pngb, one .cfg, and one .vtr.')
    if sum(size for _, size in files) >= REPLAY_MAX_BYTES:
        raise ValueError('The combined replay upload must be smaller than 20 MB (20,000,000 bytes).')


def replay_filename(event_id: int, template_name: str) -> str:
    if int(event_id) <= 0:
        raise ValueError('Invalid operation ID.')
    safe_name = re.sub(r'[\x00-\x1f<>:"/\\|?*]', '_', str(template_name))
    safe_name = safe_name.strip(' .')[:100].rstrip(' .') or 'Unknown Template'
    return f'Op ID_{int(event_id)} - {safe_name}'


def existing_replay(event_id: int) -> Path | None:
    # Recognize the previous single-file format too, so it cannot be silently replaced.
    paths = sorted(p for p in REPLAY_DIRECTORY.glob(f'Op ID_{int(event_id)} - *')
                   if p.is_dir() or p.suffix.lower() == '.vtr')
    if len(paths) > 1:
        raise ValueError('Multiple replays exist for this operation; resolve them before uploading.')
    return paths[0] if paths else None


def replay_revision(path: Path) -> tuple[str, str]:
    digest = hashlib.sha256()
    files = sorted(path.rglob('*')) if path.is_dir() else [path]
    for file in files:
        if file.is_symlink():
            raise ValueError('Replay folders cannot contain symbolic links.')
        if file.is_file():
            name = file.relative_to(path).as_posix() if path.is_dir() else file.name
            digest.update(name.encode())
            digest.update(b'\0')
            digest.update(hashlib.sha256(file.read_bytes()).digest())
    return path.name, digest.hexdigest()


def _remove(path: Path) -> None:
    if path.is_dir():
        shutil.rmtree(path)
    else:
        path.unlink(missing_ok=True)


def _save_replay(event_id: int, template_name: str, files: list[tuple[str, bytes]],
                 uploader_username: str, uploader_id: int,
                 replace_revision: tuple[str, str] | None) -> Path:
    validate_replay_attachments([(name, len(data)) for name, data in files])
    folder_name = replay_filename(event_id, template_name)
    REPLAY_DIRECTORY.mkdir(parents=True, exist_ok=True)
    previous = existing_replay(event_id)
    if previous is not None:
        revision = replay_revision(previous)
        if replace_revision is None:
            raise ReplayExistsError(previous, revision)
        if replace_revision != revision:
            raise ValueError('The saved replay changed since confirmation. Upload again to review the replacement.')
    elif replace_revision is not None:
        raise ValueError('The saved replay no longer exists. Upload again.')
    destination = (previous if previous is not None and previous.is_dir()
                   else REPLAY_DIRECTORY / folder_name)
    staging = Path(tempfile.mkdtemp(dir=REPLAY_DIRECTORY, prefix='.upload-'))
    backup = None
    try:
        for name, data in files:
            with (staging / name).open('xb') as stream:
                stream.write(data)
                stream.flush()
                os.fsync(stream.fileno())
        username = str(uploader_username).replace('\r', ' ').replace('\n', ' ')
        entry = (
            f'Username: {username}\nDiscord ID: {int(uploader_id)}\n'
            f'Uploaded: {datetime.now(timezone.utc).isoformat(timespec="seconds")} (UTC)\n'
        )
        history = b''
        if previous is not None:
            info = previous / 'upload info.txt' if previous.is_dir() else None
            if info is not None and info.exists():
                history = info.read_bytes()
            else:
                history = b'Original upload information unavailable.\n'
            # Preserve the original entry and every earlier replacement entry.
            history = history.rstrip(b'\r\n') + b'\n\nreplaced by:\n'
        (staging / 'upload info.txt').write_bytes(history + entry.encode('utf-8'))
        if previous is not None:
            backup = Path(tempfile.mkdtemp(dir=REPLAY_DIRECTORY, prefix='.previous-'))
            backup.rmdir()
            os.rename(previous, backup)
        try:
            os.rename(staging, destination)
        except BaseException:
            if backup is not None:
                os.rename(backup, previous)
                backup = None
            raise
        if backup is not None:
            _remove(backup)
        return destination
    finally:
        if staging.exists():
            _remove(staging)


async def save_replay(event_id: int, template_name: str, files: list[tuple[str, bytes]],
                      *, uploader_username: str, uploader_id: int,
                      replace_revision: tuple[str, str] | None = None) -> Path:
    validate_replay_attachments([(name, len(data)) for name, data in files])
    lock = _replay_locks.setdefault(int(event_id), asyncio.Lock())
    async with lock:
        destination = await asyncio.to_thread(_save_replay, event_id, template_name, files,
                                              uploader_username, uploader_id, replace_revision)
        username = ''.join(c if ord(c) >= 32 and ord(c) != 127 else ' ' for c in str(uploader_username))
        print(f'📼 Replay file uploaded by {username} {destination.name}', flush=True)
        return destination


def _zip_replay(event_id: int, max_bytes: int) -> tuple[str, bytes]:
    path = existing_replay(event_id)
    if path is None:
        raise ValueError('No replay has been uploaded for this operation yet.')
    if path.is_symlink():
        raise ValueError('Replay folders cannot contain symbolic links.')
    files = sorted(path.rglob('*')) if path.is_dir() else [path]
    if any(file.is_symlink() for file in files):
        raise ValueError('Replay folders cannot contain symbolic links.')
    # Bound memory even if someone manually places a large folder on disk.
    # Allow room for an accumulating upload/replacement history.
    if sum(file.stat().st_size for file in files if file.is_file()) > REPLAY_MAX_BYTES + 1_000_000:
        raise ValueError('The saved replay exceeds the supported download size.')
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, 'w', compression=zipfile.ZIP_DEFLATED) as archive:
        for file in files:
            if file.is_file():
                name = (Path(path.name) / file.relative_to(path)).as_posix() if path.is_dir() else file.name
                archive.write(file, name)
    data = buffer.getvalue()
    if len(data) > max_bytes:
        raise ValueError('The replay ZIP is larger than Discord allows for this download.')
    filename = f'{path.name if path.is_dir() else path.stem}.zip'
    return filename, data


async def zip_replay(event_id: int, max_bytes: int) -> tuple[str, bytes]:
    # Share the upload lock so replacement cannot race ZIP creation.
    lock = _replay_locks.setdefault(int(event_id), asyncio.Lock())
    async with lock:
        return await asyncio.to_thread(_zip_replay, event_id, max_bytes)
