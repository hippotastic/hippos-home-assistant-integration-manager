"""Check and apply one pinned revision to the selected packages of a repository."""

import asyncio
from dataclasses import dataclass
from datetime import timedelta
import logging

from aiohasupervisor.exceptions import SupervisorError
from packaging.version import Version

from homeassistant.config_entries import ConfigEntry
from homeassistant.const import CONF_TOKEN
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import ConfigEntryAuthFailed
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator, UpdateFailed

from . import apps
from .apps import AppInstaller
from .archive import read_packages
from .const import (
    CONF_AUTO_INSTALL, CONF_BRANCH, CONF_INTERVAL, CONF_PACKAGES, CONF_PENDING,
    CONF_REPOSITORY, CONF_REPOSITORY_ID, DEFAULT_INTERVAL, DOMAIN,
)
from .github import GitHub
from .ha import async_change_installation, ensure_marketplace_released
from .installer import Installer
from .models import Installation, ManagerError, Package, Revision

_LOGGER = logging.getLogger(__name__)

type ManagerEntry = ConfigEntry[ManagerCoordinator]
type Inventory = dict[str, tuple[bool, Installation | None, Installation | None]]


@dataclass(frozen=True, slots=True)
class UpdateData:
    """Expose package provenance even when only part of an operation completed."""

    installed: dict[str, Installation]
    previous: dict[str, Installation]
    candidate: Revision | None
    pending: bool
    paused: bool


async def async_inventory(hass: HomeAssistant, repository_id: int, domains: list[str]) -> Inventory:
    """Inspect markers without contacting GitHub, including during offline rollback."""
    result: Inventory = {}
    for domain in domains:
        if domain.startswith("app."):
            current, previous = await AppInstaller(hass, domain, repository_id).inspect()
            exists = current is not None
        else:
            installer = Installer(hass.config.config_dir, domain, repository_id)
            exists, current, previous = await hass.async_add_executor_job(installer.inspect)
        if current and current.repository_id != repository_id:
            raise ManagerError("installation_owned")
        result[domain] = (exists, current, previous)
    return result


async def async_preflight(
    hass: HomeAssistant, repository_id: int, revision: Revision, packages: dict[str, Package],
    inventory: Inventory, *, approvals: dict[str, str] | None = None,
    rollback: bool = False,
) -> None:
    """Check every package before touching the first one. Installers check again at write time."""
    for domain, (exists, current, _) in inventory.items():
        if domain not in packages:
            raise ManagerError("integration_missing")
        if domain in (DOMAIN, "app.hippos_app_installer"):
            raise ManagerError("protected_domain")
        package = packages[domain]
        if revision.stable and package.version.removeprefix("v") != revision.version:
            raise ManagerError("version_mismatch")
        if package.permissions is None:
            ensure_marketplace_released(hass, domain)
            if exists and not current:
                raise ManagerError("installation_owned")
            continue
        if "hassio" not in hass.config.components:
            raise ManagerError("supervisor_required")
        if (not current or package.permissions != current.permissions) and (
            not approvals or approvals.get(domain) != package.permissions
        ):
            raise ManagerError("app_permissions")
        installer = AppInstaller(hass, domain, repository_id)
        state = await installer.store.async_load() or {}
        target = Installation(repository_id, revision.sha, package.version, revision.version,
                              paused=rollback, permissions=package.permissions)
        try:
            await apps.async_check_app(
                apps.get_supervisor_client(hass), installer.slug, current, state.get("pending"), target
            )
        except (SupervisorError, TimeoutError):
            raise ManagerError("app_install_failed") from None


async def async_apply_packages(
    hass: HomeAssistant, repository_id: int, revision: Revision, packages: dict[str, Package],
    inventory: Inventory, *, approvals: dict[str, str] | None = None,
) -> None:
    """Apply integrations first so an app can announce itself on startup."""
    for domain in sorted(inventory, key=lambda key: key.startswith("app.")):
        exists, current, _ = inventory[domain]
        if current and current.sha == revision.sha:
            continue
        package = packages[domain]
        if package.permissions is not None:
            await AppInstaller(hass, domain, repository_id).install(
                package, revision, current, approved=(approvals or {}).get(domain)
            )
        else:
            installer = Installer(hass.config.config_dir, domain, repository_id)
            await async_change_installation(
                hass, domain,
                lambda: installer.install(package, revision, expected=current),
                integration_name=package.name, first_install=not exists,
            )


def pending_revision(revision: Revision) -> dict:
    """Store only the immutable target, never archive contents or permission grants."""
    return {"sha": revision.sha, "version": revision.version, "stable": revision.stable}


class ManagerCoordinator(DataUpdateCoordinator[UpdateData]):
    """Serialize checks and package changes by immutable repository identity."""

    def __init__(self, hass: HomeAssistant, entry: ManagerEntry) -> None:
        hours = entry.options.get(CONF_INTERVAL, DEFAULT_INTERVAL)
        super().__init__(
            hass, _LOGGER, config_entry=entry, name=DOMAIN,
            update_interval=timedelta(hours=hours) if hours else None, always_update=False,
        )
        self.repository_id = entry.data[CONF_REPOSITORY_ID]
        self.github = GitHub(
            async_get_clientsession(hass), entry.data[CONF_REPOSITORY], entry.data[CONF_TOKEN]
        )
        self._branch = entry.options.get(CONF_BRANCH, "")
        self._automatic = bool(hours and not self._branch and entry.options.get(CONF_AUTO_INSTALL))
        self._lock = hass.data.setdefault((DOMAIN, self.repository_id), asyncio.Lock())
        self._initial_check = True

    async def async_read_installation(self) -> UpdateData:
        """A missing package is recoverable only while completing a confirmed selection."""
        entry = self.config_entry
        inventory = await async_inventory(self.hass, self.repository_id, entry.data[CONF_PACKAGES])
        pending = entry.data.get(CONF_PENDING)
        installed = {k: item for k, (_, item, _) in inventory.items() if item}
        if len(installed) != len(inventory) and not pending:
            raise ManagerError("installation_changed")
        # A shutdown can occur after the final write but before clearing the target.
        if pending and len(installed) == len(inventory) and all(
            item.sha == pending["sha"] and item.paused == pending.get("rollback", False)
            for item in installed.values()
        ):
            clean = dict(entry.data)
            del clean[CONF_PENDING]
            self.hass.config_entries.async_update_entry(entry, data=clean)
            pending = None
        previous = {k: item for k, (_, _, item) in inventory.items() if item}
        if (len(previous) != len(inventory) or len({p.sha for p in previous.values()}) != 1
                or any(previous[k].sha == item.sha for k, item in installed.items())):
            previous = {}
        candidate = None
        paused = any(s.paused for s in installed.values())
        if pending:
            if pending.get("rollback"):
                # A partially rolled back group can only continue towards the reviewed target.
                previous = {k: item for k, (_, current, item) in inventory.items()
                            if item and current and current.sha != pending["sha"]
                            and item.sha == pending["sha"]}
            else:
                candidate = Revision(**pending)
                previous = {}
        return UpdateData(installed, previous, candidate, bool(pending), paused)

    async def _async_update_data(self) -> UpdateData:
        async with self._lock:
            try:
                data = await self.async_read_installation()
                if data.pending or data.paused:
                    return data
                if await self.github.repository_id() != self.repository_id:
                    raise ManagerError("repository_changed")
                revision = await self.github.latest(self._branch)
                # Never downgrade a newer package after joining legacy entries.
                if (any(item.sha != revision.sha for item in data.installed.values())
                        and (not revision.stable or (
                            all(Version(revision.version) >= Version(item.version)
                                for item in data.installed.values())
                            and any(Version(revision.version) > Version(item.version)
                                    for item in data.installed.values())
                        ))):
                    data = UpdateData(data.installed, data.previous, revision, False, False)
                    if self._automatic and not self._initial_check:
                        try:
                            data = await self._async_apply(data)
                        except ManagerError as err:
                            if self.config_entry.data.get(CONF_PENDING):
                                return await self.async_read_installation()
                            if err.key != "app_permissions":
                                raise
                self._initial_check = False
                return data
            except ManagerError as err:
                if err.key in {"invalid_token", "repository_inaccessible"}:
                    raise ConfigEntryAuthFailed(err.key) from None
                raise UpdateFailed(err.key) from None

    async def async_install(self, *, reviewed: tuple[str, dict[str, str]] | None = None) -> None:
        """Install the offered commit, never a later branch head."""
        async with self._lock:
            data = self.data
            if not self.last_update_success or data.candidate is None or data.paused:
                raise ManagerError("no_update")
            if await self.github.repository_id() != self.repository_id:
                raise ManagerError("repository_changed")
            if reviewed and reviewed[0] != data.candidate.sha:
                raise ManagerError("installation_changed")
            try:
                result = await self._async_apply(data, reviewed[1] if reviewed else None)
            except ManagerError:
                if self.config_entry.data.get(CONF_PENDING):
                    self.async_set_updated_data(await self.async_read_installation())
                raise
            self.async_set_updated_data(result)

    async def _async_apply(
        self, data: UpdateData, approvals: dict[str, str] | None = None,
    ) -> UpdateData:
        entry = self.config_entry
        revision = data.candidate
        assert revision
        raw = await self.github.archive(revision.sha)
        packages = await self.hass.async_add_executor_job(read_packages, raw)
        domains = entry.data[CONF_PACKAGES]
        inventory = await async_inventory(self.hass, self.repository_id, domains)
        if data.installed != {k: item for k, (_, item, _) in inventory.items() if item}:
            raise ManagerError("installation_changed")
        await async_preflight(
            self.hass, self.repository_id, revision, packages, inventory, approvals=approvals
        )
        if len(domains) > 1:
            self.hass.config_entries.async_update_entry(
                entry, data={**entry.data, CONF_PENDING: pending_revision(revision)}
            )
        await async_apply_packages(
            self.hass, self.repository_id, revision, packages, inventory, approvals=approvals
        )
        if CONF_PENDING in entry.data:
            clean = dict(entry.data)
            del clean[CONF_PENDING]
            self.hass.config_entries.async_update_entry(entry, data=clean)
        return await self.async_read_installation()

    async def async_rollback(self, preview: UpdateData) -> None:
        """Recheck every retained version and app permission before restoring any package."""
        async with self._lock:
            data = await self.async_read_installation()
            if data.installed != preview.installed or data.previous != preview.previous:
                raise ManagerError("installation_changed")
            if not data.previous:
                raise ManagerError("rollback_unavailable")
            entry = self.config_entry
            previous = next(iter(data.previous.values()))
            targets = data.previous
            apps_to_restore = [d for d in targets if d.startswith("app.")]
            for domain in targets:
                if domain not in apps_to_restore:
                    ensure_marketplace_released(self.hass, domain)
            if apps_to_restore:
                if not previous.sha or await self.github.repository_id() != self.repository_id:
                    raise ManagerError("rollback_unavailable")
                raw = await self.github.archive(previous.sha)
                packages = await self.hass.async_add_executor_job(read_packages, raw)
                revision = Revision(previous.sha, previous.label, False)
                inventory = await async_inventory(self.hass, self.repository_id, apps_to_restore)
                await async_preflight(
                    self.hass, self.repository_id, revision, packages, inventory,
                    approvals={d: targets[d].permissions for d in apps_to_restore}, rollback=True
                )
            if len(data.installed) > 1:
                self.hass.config_entries.async_update_entry(
                    entry, data={**entry.data, CONF_PENDING: {"rollback": True, "sha": previous.sha}}
                )
            try:
                for domain, old in targets.items():
                    current = data.installed[domain]
                    if domain in apps_to_restore:
                        await AppInstaller(self.hass, domain, self.repository_id).install(
                            packages[domain], revision, current, approved=old.permissions, rollback=True
                        )
                    else:
                        installer = Installer(self.hass.config.config_dir, domain, self.repository_id)
                        await async_change_installation(
                            self.hass, domain, lambda: installer.rollback(current, old),
                            integration_name=entry.title,
                        )
                clean = dict(entry.data)
                clean.pop(CONF_PENDING, None)
                self.hass.config_entries.async_update_entry(entry, data=clean)
            finally:
                self.async_set_updated_data(await self.async_read_installation())

    async def async_resume(self, preview: UpdateData) -> None:
        """Clear rollback pauses together and check without automatic installation."""
        async with self._lock:
            data = await self.async_read_installation()
            if data.pending or data.installed != preview.installed:
                raise ManagerError("installation_changed")
            for domain, item in data.installed.items():
                if not item.paused:
                    continue
                if domain.startswith("app."):
                    await AppInstaller(self.hass, domain, self.repository_id).resume(item)
                else:
                    installer = Installer(self.hass.config.config_dir, domain, self.repository_id)
                    await self.hass.async_add_executor_job(installer.resume, item)
            self._initial_check = True
        await self.async_refresh()
