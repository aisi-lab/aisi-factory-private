"""Private, durable copies of explicitly published ready artifacts.

Only trusted Python callers register artifacts. No server-path upload API exists.
All paths are traversed with dir_fd/O_NOFOLLOW, including private-copy downloads.
"""
from __future__ import annotations

import hashlib
import io
import json
import os
from pathlib import Path
import re
import secrets
import stat
import unicodedata
import zipfile
from contextlib import contextmanager

from ..ids import utc_now, new_id

MAX_ATTACHMENT_BYTES = 64 * 1024 * 1024
MAX_MESSAGE_ATTACHMENTS = 16
ID_RE = re.compile(r"att-[0-9a-f]{32}\Z")
SHA_RE = re.compile(r"[0-9a-f]{64}\Z")
TYPES = {
    '.txt': 'text/plain', '.md': 'text/markdown', '.csv': 'text/csv',
    '.json': 'application/json', '.pdf': 'application/pdf',
    '.png': 'image/png', '.jpg': 'image/jpeg', '.jpeg': 'image/jpeg',
    '.gif': 'image/gif', '.webp': 'image/webp',
    '.mp4': 'video/mp4', '.webm': 'video/webm', '.mov': 'video/quicktime',
    '.zip': 'application/zip',
    '.docx': 'application/vnd.openxmlformats-officedocument.wordprocessingml.document',
    '.xlsx': 'application/vnd.openxmlformats-officedocument.spreadsheetml.sheet',
    '.pptx': 'application/vnd.openxmlformats-officedocument.presentationml.presentation',
    '.mp3': 'audio/mpeg', '.wav': 'audio/wav', '.ogg': 'audio/ogg', '.m4a': 'audio/mp4',
}


class AttachmentError(ValueError):
    """Safe user-facing error, never containing an internal path."""


class AttachmentNotFound(AttachmentError):
    pass


@contextmanager
def _directory(root, parts=(), *, create=False):
    fd = os.open(root, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        for part in parts:
            if create:
                try:
                    os.mkdir(part, mode=0o700, dir_fd=fd)
                except FileExistsError:
                    pass
            child = os.open(part, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=fd)
            os.close(fd)
            fd = child
        yield fd
    finally:
        os.close(fd)


def _read(directory_fd, name):
    fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=directory_fd)
    with os.fdopen(fd, 'rb') as stream:
        info = os.fstat(stream.fileno())
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
            raise AttachmentError('Artifact must be a regular file without links')
        if not 0 < info.st_size <= MAX_ATTACHMENT_BYTES:
            raise AttachmentError('Attachment size must be 1..67108864 bytes (64 MiB)')
        data = stream.read(MAX_ATTACHMENT_BYTES + 1)
        if len(data) != info.st_size:
            raise AttachmentError('Artifact changed or exceeds the 64 MiB limit')
        return data


def _mime(name, data):
    suffix = Path(name).suffix.lower()
    mime = TYPES.get(suffix)
    if mime is None:
        # Unknown/active formats are downloadable only, never mislabeled as previewable media.
        return 'application/octet-stream'
    valid = True
    if suffix in {'.txt', '.md', '.csv', '.json'}:
        try:
            text = data.decode('utf-8')
            valid = '\x00' not in text
            if suffix == '.json':
                json.loads(text)
        except (UnicodeError, ValueError, RecursionError):
            valid = False
    elif suffix in {'.zip', '.docx', '.xlsx', '.pptx'}:
        try:
            with zipfile.ZipFile(io.BytesIO(data)) as archive:
                names = archive.namelist()
                valid = len(names) <= 4096
                main = {'.docx': 'word/document.xml', '.xlsx': 'xl/workbook.xml',
                        '.pptx': 'ppt/presentation.xml'}.get(suffix)
                if main:
                    valid = valid and main in names and '[Content_Types].xml' in names
        except (ValueError, zipfile.BadZipFile):
            valid = False
    elif suffix == '.pdf': valid = data.startswith(b'%PDF-')
    elif suffix == '.png': valid = data.startswith(b'\x89PNG\r\n\x1a\n')
    elif suffix in {'.jpg', '.jpeg'}: valid = data.startswith(b'\xff\xd8\xff')
    elif suffix == '.gif': valid = data.startswith((b'GIF87a', b'GIF89a'))
    elif suffix == '.webp': valid = data[:4] == b'RIFF' and data[8:12] == b'WEBP'
    elif suffix == '.wav': valid = data[:4] == b'RIFF' and data[8:12] == b'WAVE'
    elif suffix == '.ogg': valid = data.startswith(b'OggS')
    elif suffix == '.webm': valid = data.startswith(b'\x1a\x45\xdf\xa3')
    elif suffix == '.mp3': valid = data.startswith(b'ID3') or (len(data) > 1 and data[0] == 255 and data[1] & 224 == 224)
    elif suffix in {'.mp4', '.mov', '.m4a'}: valid = len(data) >= 12 and data[4:8] == b'ftyp'
    if not valid:
        raise AttachmentError('Attachment bytes do not match the supported file type')
    return mime


def _dto(row):
    return {**{key: row[key] for key in ('attachment_id', 'name', 'mime_type', 'size_bytes', 'sha256')},
            'download_url': '/api/chat/attachments/' + row['attachment_id'] + '/content'}


class ChatAttachments:
    def __init__(self, store):
        self.db = store.db
        self.root = Path(self.db.root)
        with self.db.connect() as conn:
            conn.execute('''CREATE TABLE IF NOT EXISTS chat_attachments (
                attachment_id TEXT PRIMARY KEY,
                message_id TEXT NOT NULL REFERENCES chat_messages(message_id) ON DELETE CASCADE,
                conversation_id TEXT NOT NULL,
                name TEXT NOT NULL,
                mime_type TEXT NOT NULL,
                size_bytes INTEGER NOT NULL,
                sha256 TEXT NOT NULL,
                created_at TEXT NOT NULL,
                UNIQUE(message_id, name, sha256)
            )''')
        # Do not touch storage paths until an attachment is actually published/read.

    def _source_parts(self, source):
        if not isinstance(source, (str, os.PathLike)):
            raise AttachmentError('Invalid artifact path')
        path = Path(source)
        if any(any(unicodedata.category(c).startswith("C") for c in part) for part in path.parts):
            raise AttachmentError('Invalid artifact path')
        if '..' in path.parts:
            raise AttachmentError('Artifact traversal is forbidden')
        if path.is_absolute():
            try:
                path = path.relative_to(self.root)
            except ValueError:
                raise AttachmentError('Artifact must be inside the artifact root') from None
        if len(path.parts) < 2 or path.parts[0] != 'artifacts':
            raise AttachmentError('Artifact must be inside the artifact root')
        return path.parts

    def register(self, message_id, conversation_id, source, *, expected_sha256):
        """Attach one trusted ready result with an independently recorded SHA256.

        source is under root/artifacts; never interpret a path from model reply text.
        Repeating the publication returns its existing durable copy.
        """
        if not isinstance(expected_sha256, str) or not SHA_RE.fullmatch(expected_sha256):
            raise AttachmentError('A recorded SHA256 is required')
        parts = self._source_parts(source)
        name = parts[-1]
        if len(name) > 200 or "\\" in name or any(unicodedata.category(c).startswith("C") for c in name):
            raise AttachmentError('Invalid attachment name')
        try:
            with self.db.connect() as conn:
                conn.execute('BEGIN IMMEDIATE')
                if not conn.execute('SELECT 1 FROM chat_messages WHERE message_id=? AND conversation_id=?',
                                    (message_id, conversation_id)).fetchone():
                    raise AttachmentError('Message does not belong to the conversation')
                existing = conn.execute('SELECT * FROM chat_attachments WHERE message_id=? AND name=? AND sha256=?',
                                        (message_id, name, expected_sha256)).fetchone()
                if existing:
                    return _dto(existing)
                count = conn.execute('SELECT COUNT(*) FROM chat_attachments WHERE message_id=?', (message_id,)).fetchone()[0]
                if count >= MAX_MESSAGE_ATTACHMENTS:
                    raise AttachmentError('At most 16 attachments per message')
                with _directory(self.root, parts[:-1]) as parent:
                    data = _read(parent, name)
                digest = hashlib.sha256(data).hexdigest()
                if digest != expected_sha256:
                    raise AttachmentError('Artifact SHA256 does not match the recorded result')
                mime = _mime(name, data)
                attachment_id = 'att-' + secrets.token_hex(16)
                from .storage_quota import budget
                with budget(self.root, len(data), AttachmentError):
                    with _directory(self.root, ('chat_attachments',), create=True) as parent:
                        fd = os.open(attachment_id, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600, dir_fd=parent)
                        try:
                            with os.fdopen(fd, 'wb') as stream:
                                stream.write(data)
                                stream.flush()
                                os.fsync(stream.fileno())
                            conn.execute('INSERT INTO chat_attachments VALUES (?,?,?,?,?,?,?,?)',
                                         (attachment_id, message_id, conversation_id, name, mime, len(data), digest, utc_now()))
                            os.fsync(parent)
                        except BaseException:
                            os.unlink(attachment_id, dir_fd=parent)
                            raise
                row = conn.execute('SELECT * FROM chat_attachments WHERE attachment_id=?', (attachment_id,)).fetchone()
                return _dto(row)
        except OSError:
            raise AttachmentError('Artifact unavailable or unsafe storage path') from None

    def task_result_message(self, task_id, conversation_id, text, *, author="system", role="result"):
        """Monitor/reconcile share one committed result even if they race."""
        ref = f"task:{task_id}:result"
        with self.db.connect() as conn:
            conn.execute('BEGIN IMMEDIATE')
            row = conn.execute('SELECT * FROM chat_messages WHERE source_ref=? AND conversation_id=?',
                               (ref, conversation_id)).fetchone()
            if row:
                return dict(row), False
            now = utc_now()
            message = dict(message_id=new_id('msg'), conversation_id=conversation_id,
                           author=author, role=role, text=text, source_ref=ref, created_at=now)
            conn.execute('''INSERT INTO chat_messages
                (message_id,conversation_id,author,role,text,source_ref,created_at)
                VALUES (:message_id,:conversation_id,:author,:role,:text,:source_ref,:created_at)''', message)
            conn.execute('UPDATE chat_conversations SET updated_at=? WHERE conversation_id=?', (now, conversation_id))
            return message, True

    def enrich(self, messages):
        # Query by both IDs, so another conversation cannot acquire these attachments.
        with self.db.connect() as conn:
            for message in messages:
                rows = conn.execute('''SELECT * FROM chat_attachments
                    WHERE message_id=? AND conversation_id=? ORDER BY created_at, attachment_id''',
                                    (message['message_id'], message['conversation_id'])).fetchall()
                message['attachments'] = [_dto(row) for row in rows]
        return messages

    def content(self, attachment_id):
        if not isinstance(attachment_id, str) or not ID_RE.fullmatch(attachment_id):
            raise AttachmentNotFound('Attachment not found')
        with self.db.connect() as conn:
            row = conn.execute('''SELECT a.* FROM chat_attachments a JOIN chat_messages m
                ON m.message_id=a.message_id AND m.conversation_id=a.conversation_id
                WHERE a.attachment_id=?''', (attachment_id,)).fetchone()
        if not row:
            raise AttachmentNotFound('Attachment not found')
        try:
            with _directory(self.root, ('chat_attachments',)) as parent:
                data = _read(parent, attachment_id)
        except OSError:
            raise AttachmentError('Attachment copy unavailable or unsafe') from None
        if len(data) != row['size_bytes'] or hashlib.sha256(data).hexdigest() != row['sha256']:
            raise AttachmentError('Attachment integrity check failed')
        return _dto(row), data
