"""Host operation specifications exported by the artifacts module."""

from .materialize_files import SPEC as MATERIALIZE_FILES_SPEC
from .upload_file import SPEC as UPLOAD_FILE_SPEC

__all__ = ["HOST_OPERATIONS", "MATERIALIZE_FILES_SPEC", "UPLOAD_FILE_SPEC"]

HOST_OPERATIONS: tuple[object, ...] = (UPLOAD_FILE_SPEC, MATERIALIZE_FILES_SPEC)
