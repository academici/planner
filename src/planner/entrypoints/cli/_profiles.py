"""Verified instance profile management, origin pinning, and local machine store."""

from __future__ import annotations

import json
from collections.abc import Callable, Mapping
from contextlib import closing
from dataclasses import replace
from datetime import UTC, datetime
from ipaddress import IPv6Address, ip_address
from pathlib import Path
from typing import Any, cast, override
from urllib.parse import urlsplit
from uuid import UUID, uuid4

from planner.kernel.error_codes import ErrorCode
from planner.kernel.errors import Conflict, PlannerError, ValidationFailed
from planner.kernel.json_types import JsonObject, JsonValue
from planner.modules.access.public import WhoAmI, WhoAmIView
from planner.platform.config.bootstrap import BOOTSTRAP_URN, BootstrapConfig, configure_bootstrap
from planner.platform.config.secrets import SecretRef
from planner.platform.config.sources.bootstrap import NewProfile, add_profile
from planner.platform.fs.atomic_write import atomic_write
from planner.platform.fs.file_lock import FileLock
from planner.platform.machine import (
    MachineBinding,
    MachineCheckout,
    MachineCheckoutKey,
    MachinePrincipal,
    MachineProfile,
    MachineRetry,
    MachineRetryKey,
    MachineSession,
    MachineStore,
)

from ._http_client import HttpTransport, open_http_client

__all__ = [
    "FileMachineStore",
    "activate_http_profile",
    "https_origin",
    "open_local_machine_store",
    "pin_machine_config",
    "resolve_machine_profile",
    "verified_config",
]


def _is_loopback_host(host: str) -> bool:
    clean = host.strip("[]").lower()
    if clean == "localhost":
        return True
    try:
        return ip_address(clean).is_loopback
    except ValueError:
        return False


def https_origin(endpoint: str, *, allow_loopback_http: bool = False) -> str:
    """Validate endpoint origin: HTTPS everywhere, or optional HTTP only on loopback."""
    try:
        url = urlsplit(endpoint)
        scheme_ok = url.scheme == "https" or (
            allow_loopback_http
            and url.scheme == "http"
            and url.hostname is not None
            and _is_loopback_host(url.hostname)
        )
        if (
            not scheme_ok
            or url.hostname is None
            or url.username is not None
            or url.password is not None
            or url.query
            or url.fragment
            or any(ord(ch) < 33 or ch.isspace() or ord(ch) == 127 for ch in endpoint)
            or "\\" in endpoint
        ):
            raise ValueError
        host = url.hostname.encode("idna").decode("ascii")
        if ":" in host:
            if "%" in host:
                raise ValueError
            host = f"[{IPv6Address(host).compressed}]"
        elif any(char not in "abcdefghijklmnopqrstuvwxyz0123456789.-" for char in host):
            raise ValueError
        if url.port == 0:
            raise ValueError
        default_port = 443 if url.scheme == "https" else 80
        port = f":{url.port}" if url.port not in (None, default_port) else ""
    except (ValueError, UnicodeError):
        raise ValidationFailed(
            ErrorCode.CONFIG_INVALID, "Machine profile requires a valid HTTPS endpoint"
        ) from None
    return f"{url.scheme}://{host}{port}"


class FileMachineStore(MachineStore):
    """Durable file-backed ``MachineStore`` for profile identity pins without PostgreSQL."""

    def __init__(self, path: Path) -> None:
        self._path = path
        self._lock = path.with_suffix(".lock")

    def _read(self) -> dict[str, Any]:
        try:
            raw = json.loads(self._path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            return {"installation_id": None, "profiles": {}, "operator": {}, "user": {}}
        except (OSError, ValueError) as exc:
            raise ValidationFailed(ErrorCode.CONFIG_INVALID, "Corrupted local machine store") from exc
        if not isinstance(raw, dict):
            raise ValidationFailed(ErrorCode.CONFIG_INVALID, "Invalid local machine store")
        return cast("dict[str, Any]", raw)

    def _write(self, doc: Mapping[str, Any]) -> None:
        self._path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        encoded = (json.dumps(doc, sort_keys=True, indent=2) + "\n").encode("utf-8")
        atomic_write(self._path, encoded, mode=0o600)

    @override
    def get_installation_id(self) -> UUID | None:
        raw = self._read().get("installation_id")
        return UUID(str(raw)) if isinstance(raw, str) else None

    @override
    def initialize_installation(self, installation_id: UUID) -> None:
        self._path.parent.mkdir(parents=True, exist_ok=True)
        with FileLock(self._lock).hold(timeout_seconds=10):
            doc = self._read()
            if doc.get("installation_id") is None:
                doc["installation_id"] = str(installation_id)
                self._write(doc)

    @override
    def get_operator_setting(self, installation_id: UUID, key: str) -> JsonValue:
        doc = self._read()
        return cast("JsonValue", doc.get("operator", {}).get(f"{installation_id}:{key}"))

    @override
    def set_operator_setting(self, installation_id: UUID, key: str, value: JsonValue) -> None:
        self._path.parent.mkdir(parents=True, exist_ok=True)
        with FileLock(self._lock).hold(timeout_seconds=10):
            doc = self._read()
            doc.setdefault("operator", {})[f"{installation_id}:{key}"] = value
            self._write(doc)

    @override
    def get_user_setting(self, scope: MachinePrincipal, key: str) -> JsonValue:
        doc = self._read()
        scoped = f"{scope.installation_id}:{scope.instance_id}:{scope.principal_id}:{key}"
        return cast("JsonValue", doc.get("user", {}).get(scoped))

    @override
    def set_user_setting(self, scope: MachinePrincipal, key: str, value: JsonValue) -> None:
        self._path.parent.mkdir(parents=True, exist_ok=True)
        with FileLock(self._lock).hold(timeout_seconds=10):
            doc = self._read()
            scoped = f"{scope.installation_id}:{scope.instance_id}:{scope.principal_id}:{key}"
            doc.setdefault("user", {})[scoped] = value
            self._write(doc)

    @staticmethod
    def _decode_profile(item: Mapping[str, Any]) -> MachineProfile:
        cred = item.get("credential_ref")
        ca = item.get("ca_bundle")
        rev = item.get("revision")
        return MachineProfile(
            installation_id=UUID(str(item["installation_id"])),
            name=str(item["name"]),
            instance_id=UUID(str(item["instance_id"])),
            origin=str(item["origin"]),
            endpoint=cast("str | None", item.get("endpoint")),
            credential_ref=SecretRef.parse(str(cred)) if isinstance(cred, str) else None,
            ca_bundle=Path(str(ca)) if isinstance(ca, str) else None,
            revision=UUID(str(rev)) if isinstance(rev, str) else None,
        )

    @staticmethod
    def _encode_profile(profile: MachineProfile, *, revision: UUID) -> dict[str, Any]:
        return {
            "installation_id": str(profile.installation_id),
            "name": profile.name,
            "instance_id": str(profile.instance_id),
            "origin": profile.origin,
            "endpoint": profile.endpoint,
            "credential_ref": str(profile.credential_ref) if profile.credential_ref else None,
            "ca_bundle": str(profile.ca_bundle) if profile.ca_bundle else None,
            "revision": str(revision),
        }

    @override
    def get_profile(self, installation_id: UUID, name: str) -> MachineProfile | None:
        doc = self._read()
        entry = doc.get("profiles", {}).get(f"{installation_id}:{name}")
        return self._decode_profile(cast("Mapping[str, Any]", entry)) if isinstance(entry, dict) else None

    @override
    def list_profiles(self, installation_id: UUID) -> tuple[MachineProfile, ...]:
        doc = self._read()
        prefix = f"{installation_id}:"
        profiles = [
            self._decode_profile(cast("Mapping[str, Any]", val))
            for key, val in doc.get("profiles", {}).items()
            if key.startswith(prefix) and isinstance(val, dict)
        ]
        return tuple(sorted(profiles, key=lambda item: item.name))

    @override
    def put_profile(self, profile: MachineProfile, *, expected: MachineProfile | None = None) -> bool:
        self._path.parent.mkdir(parents=True, exist_ok=True)
        with FileLock(self._lock).hold(timeout_seconds=10):
            doc = self._read()
            profiles = cast("dict[str, Any]", doc.setdefault("profiles", {}))
            key = f"{profile.installation_id}:{profile.name}"
            raw_cur = profiles.get(key)
            current = (
                self._decode_profile(cast("Mapping[str, Any]", raw_cur))
                if isinstance(raw_cur, dict)
                else None
            )
            if expected is None:
                if current is not None:
                    return False
            elif current is None or current.revision != expected.revision:
                return False
            profiles[key] = self._encode_profile(profile, revision=uuid4())
            self._write(doc)
            return True

    @override
    def delete_profile(self, profile: MachineProfile) -> bool:
        self._path.parent.mkdir(parents=True, exist_ok=True)
        with FileLock(self._lock).hold(timeout_seconds=10):
            doc = self._read()
            profiles = cast("dict[str, Any]", doc.setdefault("profiles", {}))
            key = f"{profile.installation_id}:{profile.name}"
            if key not in profiles:
                return False
            profiles.pop(key)
            self._write(doc)
            return True

    @override
    def get_session(self, installation_id: UUID, handle_hash: str, now: datetime) -> MachinePrincipal | None:
        del installation_id, handle_hash, now
        return None

    @override
    def put_session(self, session: MachineSession) -> bool:
        del session
        return False

    @override
    def delete_session(self, installation_id: UUID, handle_hash: str) -> None:
        del installation_id, handle_hash

    @override
    def revoke_sessions(self, scope: MachinePrincipal) -> None:
        del scope

    @override
    def get_checkout(self, key: MachineCheckoutKey) -> MachineCheckout | None:
        del key
        return None

    @override
    def reserve_checkout(self, checkout: MachineCheckout) -> MachineCheckout:
        return checkout

    @override
    def get_binding(self, scope: MachinePrincipal, checkout: MachineCheckoutKey) -> MachineBinding | None:
        del scope, checkout
        return None

    @override
    def put_binding(self, binding: MachineBinding) -> None:
        del binding

    @override
    def get_retry(self, key: MachineRetryKey) -> MachineRetry | None:
        del key
        return None

    @override
    def begin_retry(self, retry: MachineRetry) -> MachineRetry:
        return retry

    @override
    def confirm_retry(self, key: MachineRetryKey, receipt: JsonObject) -> MachineRetry:
        return replace(retry_from_key(key), receipt=receipt)


def retry_from_key(key: MachineRetryKey) -> MachineRetry:
    return MachineRetry(key=key, idempotency_key="", payload={}, safe_until=datetime.min.replace(tzinfo=UTC))


def _shared_machine_root(
    bootstrap: BootstrapConfig,
    *,
    environ: Mapping[str, str] | None = None,
    home: Path | None = None,
) -> Path:
    if environ is not None:
        resolved_home = Path(environ["HOME"]) if "HOME" in environ else (home or Path.home())
        if explicit := environ.get("PLANNER_STATE_DIR"):
            return Path(explicit).expanduser().absolute()
        xdg = environ.get("XDG_STATE_HOME")
        base = Path(xdg).expanduser().absolute() if xdg else (resolved_home / ".local/state")
        return base / "planner"
    if (
        bootstrap.instance_profile is not None
        and bootstrap.state_dir.name == bootstrap.instance_profile
        and bootstrap.state_dir.parent.name == "instances"
    ):
        return bootstrap.state_dir.parent.parent
    return bootstrap.state_dir


def open_local_machine_store(
    bootstrap: BootstrapConfig,
    *,
    environ: Mapping[str, str] | None = None,
    home: Path | None = None,
) -> FileMachineStore:
    """Open the shared file-backed machine pin store for the installation."""
    root = _shared_machine_root(bootstrap, environ=environ, home=home)
    store = FileMachineStore(root / "machine" / "profiles.json")
    if bootstrap.installation_id is not None:
        existing = store.get_installation_id()
        if existing is None:
            store.initialize_installation(bootstrap.installation_id)
        elif existing != bootstrap.installation_id:
            raise ValidationFailed(
                ErrorCode.CONFIG_INVALID, "Machine store belongs to a different installation"
            )
    return store


def resolve_machine_profile(
    store: MachineStore,
    installation_id: UUID,
    name: str,
    *,
    allow_loopback_http: bool = True,
) -> MachineProfile:
    profile = store.get_profile(installation_id, name)
    if profile is None:
        raise ValidationFailed(ErrorCode.INSTANCE_UNKNOWN, "No verified machine profile with that name")
    origin = (
        f"embedded:{profile.instance_id}"
        if profile.endpoint is None
        else https_origin(profile.endpoint, allow_loopback_http=allow_loopback_http)
    )
    if profile.revision is None or profile.origin != origin:
        raise ValidationFailed(ErrorCode.CONFIG_INVALID, "Machine profile has an invalid identity pin")
    return profile


def pin_machine_config(config: BootstrapConfig, profile: MachineProfile) -> BootstrapConfig:
    if (
        config.installation_id != profile.installation_id
        or (config.instance_id is not None and config.instance_id != profile.instance_id)
        or (config.access_mode == "embedded") != (profile.endpoint is None)
    ):
        raise ValidationFailed(
            ErrorCode.CONFIG_INVALID, "Bootstrap conflicts with the verified machine profile"
        )
    return replace(
        config,
        instance_id=profile.instance_id,
        api_endpoint=profile.endpoint,
        api_credential=profile.credential_ref,
        api_ca_bundle=profile.ca_bundle,
    )


def verified_config(
    config: BootstrapConfig,
    name: str,
    environ: Mapping[str, str],
    on_secret: Callable[[str], None],
) -> BootstrapConfig:
    """Require and verify a machine pin for HTTP profiles without silent fallback."""
    del on_secret
    if config.installation_id is None:
        if config.access_mode == "http":
            raise ValidationFailed(ErrorCode.CONFIG_INVALID, "HTTP profile requires a verified machine pin")
        return config
    store = open_local_machine_store(config, environ=environ)
    return pin_machine_config(config, resolve_machine_profile(store, config.installation_id, name))


def _verify_remote_identity(
    config: BootstrapConfig,
    environ: Mapping[str, str],
    on_secret: Callable[[str], None],
    *,
    transport: HttpTransport | None = None,
) -> WhoAmIView:
    try:
        with closing(open_http_client(config, environ, on_secret=on_secret, transport=transport)) as client:
            health = client.health_ready()
            if health.get("status") not in {"ready", "live", "not_ready"}:
                raise ValidationFailed(ErrorCode.CONFIG_INVALID, "Backend returned invalid health payload")
            identity = client.ask(WhoAmI())
            if not isinstance(identity, WhoAmIView):
                raise ValidationFailed(ErrorCode.CONFIG_INVALID, "Backend returned invalid WhoAmI response")
            return identity
    except OSError:
        raise ValidationFailed(ErrorCode.CONFIG_INVALID, "Could not load the HTTPS trust bundle") from None
    except PlannerError:
        raise


def _candidate_config(
    new: NewProfile,
    home: Path,
    expected: UUID | None,
    *,
    allow_loopback_http: bool,
) -> BootstrapConfig:
    new.validate()
    if new.endpoint is None or new.credential is None:
        raise ValidationFailed(ErrorCode.CONFIG_INVALID, "HTTP requires an endpoint and credential")
    https_origin(new.endpoint, allow_loopback_http=allow_loopback_http)
    if urlsplit(new.endpoint).path != "/api/v1":
        raise ValidationFailed(ErrorCode.CONFIG_INVALID, "API endpoint must have the path /api/v1")
    api: JsonObject = {"endpoint": new.endpoint, "credential": new.credential}
    if new.ca_bundle is not None:
        api["ca_bundle"] = str(new.ca_bundle)
    doc: JsonObject = {"schema": BOOTSTRAP_URN, "access": {"mode": "http"}, "api": api}
    if expected is not None:
        doc["instance_id"] = str(expected)
    return configure_bootstrap("env", doc, {}, home)


def activate_http_profile(  # noqa: PLR0913 -- explicit verification and persistence parameters
    target: Path,
    new: NewProfile,
    environ: Mapping[str, str],
    home: Path,
    *,
    on_secret: Callable[[str], None],
    expected: UUID | None,
    previous: BootstrapConfig | None = None,
    allow_loopback_http: bool = False,
    transport: HttpTransport | None = None,
) -> MachineProfile:
    """Verify server identity over HTTP before saving and pinning the HTTP profile."""
    if previous is None and expected is None:
        raise ValidationFailed(
            ErrorCode.SCHEMA_INVALID, "Expected server instance_id is required for HTTP profile activation"
        )
    effective_expected = expected if expected is not None else new.instance_id
    candidate = _candidate_config(new, home, effective_expected, allow_loopback_http=allow_loopback_http)
    if previous is not None:
        _verify_remote_identity(previous, environ, on_secret, transport=transport)
    _verify_remote_identity(candidate, environ, on_secret, transport=transport)

    identity = effective_expected
    verified = replace(new, instance_id=identity)
    pinned: list[MachineProfile] = []

    def persist(document: JsonObject) -> None:
        state_base = (
            environ.get("PLANNER_STATE_DIR") or environ.get("XDG_STATE_HOME") or home / ".local/state"
        )
        root = Path(state_base)
        if not environ.get("PLANNER_STATE_DIR"):
            root = root / "planner"
        data = Path(environ.get("XDG_DATA_HOME") or home / ".local/share").absolute()
        document.setdefault("paths", {"state_dir": str(root), "blobs_root": str(data / "planner/blobs")})
        setup = configure_bootstrap(str(target), document, environ, home, instance=new.name)
        installation = setup.installation_id or uuid4()
        document["installation_id"] = str(installation)
        setup = configure_bootstrap(str(target), document, environ, home, instance=new.name)
        store = open_local_machine_store(setup, environ=environ, home=home)
        endpoint = candidate.api_endpoint
        cred = candidate.api_credential
        if endpoint is None or not isinstance(cred, SecretRef):
            raise ValidationFailed(ErrorCode.CONFIG_INVALID, "HTTP profile requires endpoint and SecretRef")
        origin = https_origin(endpoint, allow_loopback_http=allow_loopback_http)
        profile = MachineProfile(
            installation_id=installation,
            name=new.name,
            instance_id=identity,
            origin=origin,
            endpoint=endpoint,
            credential_ref=cred,
            ca_bundle=candidate.api_ca_bundle,
        )
        current = store.get_profile(installation, new.name)
        if previous is not None:
            if current is None or pin_machine_config(previous, current) != previous:
                raise Conflict(ErrorCode.ALREADY_EXISTS, "Machine profile changed during rebind")
        elif any(
            row.instance_id == identity and row.origin != profile.origin
            for row in store.list_profiles(installation)
        ):
            raise ValidationFailed(
                ErrorCode.CONFIG_INVALID, "Instance UUID is pinned to another origin; use instance rebind"
            )
        if not store.put_profile(profile, expected=current if previous is not None else None):
            raise Conflict(ErrorCode.ALREADY_EXISTS, "Instance is already pinned on this installation")
        stored = store.get_profile(installation, new.name)
        if stored is not None:
            pinned.append(stored)

    add_profile(target, verified, home=home, replace_http=previous is not None, before_write=persist)
    return pinned[0]
