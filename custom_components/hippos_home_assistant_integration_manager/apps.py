"""Install local Supervisor apps using a one-shot, digest-bound stdin transfer."""

import asyncio
import base64
from dataclasses import asdict, replace
import hashlib
from io import BytesIO
import json
import secrets
from zipfile import ZIP_DEFLATED, ZipFile

from aiohasupervisor.exceptions import SupervisorError
from aiohasupervisor.models.addons import AddonsOptions, StoreAddonUpdate, StoreAddRepository

from homeassistant.components.hassio import get_supervisor_client
from homeassistant.core import HomeAssistant
from homeassistant.helpers.storage import Store

from .const import DOMAIN
from .models import Installation, ManagerError, Package, Revision

_REPOSITORY = "https://github.com/hippotastic/hippos-home-assistant-integration-manager"
_INSTALLER_VERSION = "0.1.0"
_LOCK = f"{DOMAIN}.app_lock"


def _version(item: Installation) -> str:
    """Supervisor needs distinct image tags even for consecutive commits on a branch."""
    return f"{item.version}-{item.sha[:12]}"


def _transfer(package: Package, item: Installation, previous: str | None) -> bytes:
    slug = package.domain.removeprefix("app.")
    config = json.loads(package.files["config.json"])
    config["version"] = _version(item)
    payload = BytesIO()
    with ZipFile(payload, "w", compression=ZIP_DEFLATED) as archive:
        for path, content in package.files.items():
            archive.writestr(path, json.dumps(config).encode() if path == "config.json" else content)
    header = {
        "nonce": secrets.token_hex(32), "slug": slug, "repository": item.repository_id,
        "previous": previous, "sha": item.sha, "version": _version(item),
    }
    return json.dumps(header).encode() + b"\n" + payload.getvalue()


async def _publish(client, wire: bytes) -> None:
    store = await client.store.info()
    repo = next((r for r in store.repositories if r.source == _REPOSITORY), None)
    if repo is None:
        await client.store.add_repository(StoreAddRepository(repository=_REPOSITORY))
        store = await client.store.info()
        repo = next((r for r in store.repositories if r.source == _REPOSITORY), None)
    if repo is None:
        raise ManagerError("installer_unavailable")
    slug = f"{repo.slug}_hippos_app_installer"
    helper = next((a for a in store.addons if a.slug == slug and a.repository == repo.slug), None)
    if helper is None or helper.version_latest != _INSTALLER_VERSION:
        raise ManagerError("installer_unavailable")
    if not helper.installed:
        await client.store.install_addon(slug)
    before = await client.addons.addon_info(slug)
    if (before.repository != repo.slug or before.version != _INSTALLER_VERSION
            or before.state not in ("stopped", "error", "unknown") or not before.protected
            or before.host_network or before.full_access or before.docker_api
            or before.supervisor_api or before.homeassistant_api or not before.stdin):
        raise ManagerError("installer_unavailable")

    # An app stdin write alone cannot authorize an installation. The digest includes
    # a fresh nonce and reaches the stopped helper over a separate Supervisor call.
    await client.addons.set_addon_options(slug, AddonsOptions(
        config={"digest": hashlib.sha256(wire).hexdigest()}, auto_update=False, watchdog=False,
    ))
    try:
        await client.addons.start_addon(slug)
        for offset in range(0, len(wire), 384 * 1024):
            chunk = base64.b64encode(wire[offset:offset + 384 * 1024])
            await client.addons.write_addon_stdin(slug, chunk)
        await client.addons.write_addon_stdin(slug, b".")
        async with asyncio.timeout(90):
            while (state := (await client.addons.addon_info(slug)).state) in ("startup", "started"):
                await asyncio.sleep(0.5)
            if state != "stopped":
                raise ManagerError("installer_rejected")
    finally:
        try:
            if (await client.addons.addon_info(slug)).state in ("startup", "started"):
                await client.addons.stop_addon(slug)
        finally:
            await client.addons.set_addon_options(slug, AddonsOptions(config={"digest": ""}))
    await client.store.reload()


async def async_check_app(
    client, slug: str, expected: Installation | None, pending: dict | None, item: Installation,
) -> tuple[bool, bool]:
    """Check all app owners before a batch, and recheck under the install lock."""
    live = next((a for a in await client.addons.list() if a.slug == slug), None)
    if pending and pending != asdict(item):
        raise ManagerError("installation_changed")
    if (pending and live and live.repository == "local" and live.version == _version(item)):
        return True, True
    if expected is None and live is not None:
        raise ManagerError("installation_owned")
    if expected and (not live or live.repository != "local" or live.version != _version(expected)):
        raise ManagerError("installation_changed")
    staged = next((a for a in (await client.store.info()).addons if a.slug == slug), None)
    if expected is None and staged is not None and not pending:
        raise ManagerError("installation_owned")
    return False, bool(pending and staged and staged.version_latest == _version(item))


class AppInstaller:
    """Manage one local app, with Supervisor as the authority for installed versions."""

    def __init__(self, hass: HomeAssistant, domain: str, repository_id: int) -> None:
        self.hass = hass
        self.domain = domain
        self.repository_id = repository_id
        self.slug = f"local_{domain.removeprefix('app.')}"
        self.store = Store[dict](hass, 1, f"{DOMAIN}.{domain}", private=True)

    async def inspect(self) -> tuple[Installation | None, Installation | None]:
        state = await self.store.async_load() or {}
        current = Installation(**state["current"]) if state.get("current") else None
        previous = Installation(**state["previous"]) if state.get("previous") else None
        if current and current.repository_id != self.repository_id:
            raise ManagerError("installation_owned")
        return current, previous

    async def install(
        self, package: Package, revision: Revision, expected: Installation | None,
        *, approved: str | None = None, rollback: bool = False,
    ) -> Installation:
        if package.domain != self.domain or package.permissions is None:
            raise ManagerError("domain_mismatch")
        if revision.stable and revision.version != package.version:
            raise ManagerError("version_mismatch")
        if approved != package.permissions and (
            expected is None or expected.permissions != package.permissions
        ):
            raise ManagerError("app_permissions")
        if "hassio" not in self.hass.config.components:
            raise ManagerError("supervisor_required")
        item = Installation(self.repository_id, revision.sha, package.version, revision.version,
                            paused=rollback, permissions=package.permissions)
        client = get_supervisor_client(self.hass)
        async with self.hass.data.setdefault(_LOCK, asyncio.Lock()):
            current, _ = await self.inspect()
            if current != expected:
                raise ManagerError("installation_changed")
            try:
                state = await self.store.async_load() or {}
                pending = state.get("pending")
                finished, published = await async_check_app(client, self.slug, expected, pending, item)
                if finished:
                    # Core may have lost the Supervisor response after a successful build.
                    await self.store.async_save({"current": pending, "previous": state.get("current")})
                    return item
                if not published:
                    wire = await self.hass.async_add_executor_job(
                        _transfer, package, item, expected.sha if expected else None,
                    )
                    await _publish(client, wire)
                # Retain the verified source identity through a build or network failure.
                # A failed or rejected transfer must never grant ownership on retry.
                staged = await client.store.addon_info(self.slug)
                if staged.repository != "local" or staged.version_latest != _version(item):
                    raise ManagerError("installer_rejected")
                await self.store.async_save({**state, "pending": asdict(item)})
                if expected:
                    await client.store.update_addon(self.slug, StoreAddonUpdate(backup=True))
                else:
                    await client.store.install_addon(self.slug)
                installed = await client.addons.addon_info(self.slug)
                if installed.repository != "local" or installed.version != _version(item):
                    raise ManagerError("installation_changed")
            except (SupervisorError, TimeoutError):
                raise ManagerError("app_install_failed") from None
            await self.store.async_save({"current": asdict(item),
                                         "previous": asdict(expected) if expected else None})
            return item

    async def resume(self, expected: Installation) -> None:
        state = await self.store.async_load()
        if not state or state["current"] != asdict(expected) or state.get("pending"):
            raise ManagerError("installation_changed")
        state["current"] = asdict(replace(expected, paused=False))
        await self.store.async_save(state)
