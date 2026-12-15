"""Secret resolvers and credential loaders for CLI, SDK, and HTTP client."""

from __future__ import annotations

import errno
import os
import stat
from collections.abc import Callable, Mapping
from pathlib import Path
from typing import TYPE_CHECKING, override

from planner.kernel.error_codes import ErrorCode
from planner.kernel.errors import CapabilityUnavailable, PreconditionFailed, ValidationFailed
from planner.platform.config.secrets import SecretRef, SecretResolver, SecretResolvers, SecretValue

if TYPE_CHECKING:
    from planner.platform.config.bootstrap import BootstrapConfig

__all__ = [
    "EnvSecretResolver",
    "FileSecretResolver",
    "KeyringSecretResolver",
    "ensure_owner_token",
    "http_credential",
    "read_private",
    "resolve_secret_ref",
]

_MAX_SECRET_BYTES = 16_384


def read_private(path: Path, limit: int = _MAX_SECRET_BYTES) -> bytes:
    """Read up to ``limit`` bytes from a user-owned 0600 regular file without following symlinks."""
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC)
    except OSError as error:
        if error.errno == errno.ELOOP:
            raise ValidationFailed(
                ErrorCode.CONFIG_INVALID,
                "Secret file must not be a symlink",
                details={"reason": "secret_file_permissions"},
            ) from None
        raise ValidationFailed(
            ErrorCode.CONFIG_INVALID,
            "Secret file could not be opened",
            details={"reason": "secret_unresolved"},
        ) from None
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode):
            raise ValidationFailed(
                ErrorCode.CONFIG_INVALID,
                "Secret file must be a regular file",
                details={"reason": "secret_file_permissions"},
            )
        if info.st_uid != os.geteuid():
            raise ValidationFailed(
                ErrorCode.CONFIG_INVALID,
                "Secret file must be owned by the current user",
                details={"reason": "secret_file_permissions"},
            )
        if stat.S_IMODE(info.st_mode) & ~0o600:
            raise ValidationFailed(
                ErrorCode.CONFIG_INVALID,
                "Secret file permissions must not allow group or other access",
                details={"reason": "secret_file_permissions"},
            )
        if limit <= 0:
            return b""
        with os.fdopen(fd, "rb", closefd=False) as stream:
            return stream.read(limit)
    finally:
        os.close(fd)


class EnvSecretResolver(SecretResolver):
    """Resolve ``secret://env/<NAME>`` from an explicit environment mapping."""

    def __init__(self, environ: Mapping[str, str]) -> None:
        self._environ = environ

    @property
    @override
    def scheme(self) -> str:
        return "env"

    @override
    def resolve(self, ref: SecretRef) -> str:
        value = self._environ.get(ref.path)
        if not value:
            raise ValidationFailed(
                ErrorCode.CONFIG_INVALID,
                "Secret environment variable is missing or empty",
                details={"reason": "secret_unresolved"},
            )
        return value


class FileSecretResolver(SecretResolver):
    """Resolve ``secret://file/<PATH>`` from a private 0600 file."""

    @property
    @override
    def scheme(self) -> str:
        return "file"

    @override
    def resolve(self, ref: SecretRef) -> str:
        raw_path = ref.path
        target = Path("/" + raw_path if not raw_path.startswith("/") else raw_path)
        data = read_private(target, _MAX_SECRET_BYTES)
        value = data.decode("utf-8").rstrip("\r\n")
        if not value:
            raise ValidationFailed(
                ErrorCode.CONFIG_INVALID,
                "Secret file is empty",
                details={"reason": "secret_unresolved"},
            )
        return value


class KeyringSecretResolver(SecretResolver):
    """Resolve ``secret://keyring/<service>/<account>`` when ``keyring`` is installed."""

    @property
    @override
    def scheme(self) -> str:
        return "keyring"

    @override
    def resolve(self, ref: SecretRef) -> str:
        try:
            import keyring  # type: ignore[import-not-found]
        except ModuleNotFoundError as exc:
            raise CapabilityUnavailable(
                ErrorCode.CAPABILITY_UNAVAILABLE, "Keyring backend is not installed"
            ) from exc
        service, sep, account = ref.path.partition("/")
        if not sep or not service or not account:
            raise ValidationFailed(
                ErrorCode.CONFIG_INVALID,
                "Invalid keyring reference",
                details={"reason": "secret_ref_invalid"},
            )
        value = keyring.get_password(service, account)  # type: ignore[attr-defined]
        if not isinstance(value, str) or not value:
            raise PreconditionFailed(ErrorCode.SECRET_UNAVAILABLE, "Keyring entry unavailable")
        return value


def resolve_secret_ref(
    ref: SecretRef | str,
    environ: Mapping[str, str],
    on_secret: Callable[[str], None] = lambda _value: None,
) -> SecretValue:
    """Resolve a ``SecretRef`` using env, private file, or keyring."""
    resolvers = (EnvSecretResolver(environ), FileSecretResolver(), KeyringSecretResolver())
    return SecretResolvers(resolvers, on_reveal=on_secret).resolve(ref)


def http_credential(
    bootstrap: BootstrapConfig,
    environ: Mapping[str, str],
    on_secret: Callable[[str], None] = lambda _value: None,
) -> SecretValue:
    """Resolve the HTTP Bearer credential from ``BootstrapConfig`` without leaking plaintext."""
    credential = bootstrap.api_credential
    if isinstance(credential, SecretRef):
        return resolve_secret_ref(credential, environ, on_secret=on_secret)
    if isinstance(credential, str) and credential:
        on_secret(credential)
        return SecretValue(SecretRef.parse("secret://env/PLANNER_API_TOKEN"), credential)
    raise PreconditionFailed(ErrorCode.SECRET_UNAVAILABLE, "HTTP API credential is required")


def ensure_owner_token(
    state_dir: Path,
    *,
    as_token: str | None = None,
    on_secret: Callable[[str], None] = lambda _value: None,
) -> str | None:
    """Return ``as_token`` if given, else read ``<state_dir>/secrets/owner.token`` if present."""
    if as_token is not None:
        on_secret(as_token)
        return as_token
    token_path = state_dir / "secrets" / "owner.token"
    if not token_path.exists():
        return None
    token = read_private(token_path, 4096).decode("utf-8").strip()
    if token:
        on_secret(token)
        return token
    return None
