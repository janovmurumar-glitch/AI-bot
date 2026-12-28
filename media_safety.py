"""Resource limits for user-supplied Telegram files."""
from __future__ import annotations

import io
import zipfile

MAX_MEDIA_BYTES = 15 * 1024 * 1024
MAX_OFFICE_UNPACKED_BYTES = 64 * 1024 * 1024
MAX_OFFICE_ENTRIES = 4_000
MAX_EXTRACTED_CHARS = 30_000


class MediaLimitExceeded(ValueError):
    """Upload or Office archive is above the safety budget."""


class LimitedMediaBuffer(io.BytesIO):
    def __init__(self, declared_size: int | None = None, *, limit: int = MAX_MEDIA_BYTES):
        if declared_size is not None and declared_size > limit:
            raise MediaLimitExceeded("upload size exceeds limit")
        super().__init__()
        self._limit = limit

    def write(self, b: bytes) -> int:
        if self.tell() + len(b) > self._limit:
            raise MediaLimitExceeded("download size exceeds limit")
        return super().write(b)


def validate_office_archive(data: bytes, *, max_entries: int = MAX_OFFICE_ENTRIES,
                            max_unpacked_bytes: int = MAX_OFFICE_UNPACKED_BYTES) -> None:
    """Inspect archive metadata before XML/spreadsheet parsers decompress content."""
    with zipfile.ZipFile(io.BytesIO(data)) as archive:
        members = archive.infolist()
        if len(members) > max_entries:
            raise MediaLimitExceeded("office archive contains too many files")
        if sum(member.file_size for member in members) > max_unpacked_bytes:
            raise MediaLimitExceeded("office archive expands beyond allowed size")
