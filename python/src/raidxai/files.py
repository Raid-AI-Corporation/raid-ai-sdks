"""File-input helper for multipart uploads."""

from __future__ import annotations

import os
from dataclasses import dataclass

from ._core import MAX_REQUEST_BYTES, FilePart

DEFAULT_CONTENT_TYPE = "application/octet-stream"

#: Room left for the multipart boundaries and form fields around the files.
_MULTIPART_HEADROOM_BYTES = 64 * 1024


@dataclass
class FileInput:
    """A file to upload.

    ``data`` is the raw bytes; ``file_name`` and ``content_type`` become the
    multipart part's filename and MIME type.
    """

    data: bytes
    file_name: str
    content_type: str = DEFAULT_CONTENT_TYPE

    @classmethod
    def from_path(cls, path: str | os.PathLike[str], content_type: str | None = None) -> FileInput:
        """Read a file from disk into a :class:`FileInput`."""
        with open(path, "rb") as fh:
            data = fh.read()
        name = os.path.basename(os.fspath(path))
        return cls(data=data, file_name=name, content_type=content_type or DEFAULT_CONTENT_TYPE)

    def to_part(self, field: str) -> FilePart:
        return (field, (self.file_name, self.data, self.content_type))


def needs_direct_upload(files: list[FileInput]) -> bool:
    """True when these files together would not fit in one request."""
    return sum(len(f.data) for f in files) > MAX_REQUEST_BYTES - _MULTIPART_HEADROOM_BYTES


FileArg = FileInput
