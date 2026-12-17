"""Check and apply one pinned revision to the selected packages of a repository."""

import asyncio
from dataclasses import dataclass, replace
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
    CONF_AUTO_INSTALL, CONF_BRANCH, CONF_CONTENT, CONF_INTERVAL, CONF_PACKAGES, CONF_PENDING,
    CONF_PREVIOUS,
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
    version: str | None = None
    previous_version: str | None = None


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
    rollback: bool = False, target: dict | None = None,
) -> None:
    """Check every package before touching the first one. Installers check again at write time."""
    for domain, (exists, current, _) in inventory.items():
        if domain not in packages:
            raise ManagerError("integration_missing")
        if domain in (DOMAIN, "app.hippos_app_installer"):
            raise ManagerError("protected_domain")
        package = packages[domain]
        unchanged = current and target and current.sha == target["packages"][domain]["sha"]
        if target and not unchanged and target["packages"][domain]["sha"] != revision.sha:
            # A skipped build disappeared between attempts. The pinned revision
            # cannot recreate its original build ID.
            raise ManagerError("installation_changed")
        if not unchanged and revision.stable and package.version.removeprefix("v") != revision.version:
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
        app_target = Installation(
            repository_id, revision.sha, package.version, revision.version,
            paused=rollback, permissions=package.permissions,
        )
        try:
            await apps.async_check_app(
                apps.get_supervisor_client(hass), installer.slug, current, state.get("pending"), app_target
            )
        except (SupervisorError, TimeoutError):
            raise ManagerError("app_install_failed") from None


async def async_apply_packages(
    hass: HomeAssistant, repository_id: int, revision: Revision, packages: dict[str, Package],
    inventory: Inventory, target: dict, *, approvals: dict[str, str] | None = None,
) -> None:
    """Apply integrations first so an app can announce itself on startup."""
    for domain in sorted(inventory, key=lambda key: key.startswith("app.")):
        exists, current, _ = inventory[domain]
        if current and current.sha == target["packages"][domain]["sha"]:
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


def package_revision(
    revision: Revision, packages: dict[str, Package], domains: list[str], content: dict | None = None,
) -> dict:
    """Keep the original build SHA when the package already has the desired content."""
    result = {}
    known = (content or {}).get("packages", {})
    for domain in domains:
        if domain not in packages:
            raise ManagerError("integration_missing")
        digest = packages[domain].content_hash
        old = known.get(domain)
        sha = old["sha"] if old and digest and old["hash"] == digest else revision.sha
        result[domain] = {"sha": sha, "hash": digest}
    return {"sha": revision.sha, "version": revision.version, "stable": revision.stable,
            "packages": result}


def _matches(content: dict, installed: dict[str, Installation]) -> bool:
    """Only trust hashes tied to the exact installation markers on this system."""
    records = content.get("packages", {})
    return records.keys() == installed.keys() and all(
        records[key]["sha"] == item.sha for key, item in installed.items()
    )


async def async_baseline(
    hass: HomeAssistant, github: GitHub, installed: dict[str, Installation], content: dict,
) -> dict:
    """Recover pre-hash installations or newly reselected packages from their pinned commits."""
    if not installed or _matches(content, installed):
        return content if installed else {}
    records = {}
    archives = {}
    for domain, item in installed.items():
        cached = content.get("packages", {}).get(domain)
        if cached and cached["sha"] == item.sha:
            records[domain] = cached
            continue
        if item.sha and item.sha not in archives:
            try:
                raw = await github.archive(item.sha)
                packages = await hass.async_add_executor_job(read_packages, raw)
                archives[item.sha] = {d: p.content_hash for d, p in packages.items()}
            except ManagerError as err:
                if err.key in {"invalid_token", "rate_limited", "cannot_connect"}:
                    raise
                # A deleted commit cannot prove equality. Keep normal installation checks.
                archives[item.sha] = {}
        records[domain] = {"sha": item.sha, "hash": archives.get(item.sha, {}).get(domain)}
    commits = {item.sha for item in installed.values()}
    return {"sha": commits.pop() if len(commits) == 1 else None,
            "version": " / ".join(sorted({item.label for item in installed.values()})),
            "packages": records}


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
        content = entry.data.get(CONF_CONTENT, {})
        prior = entry.data.get(CONF_PREVIOUS, {})
        # Also finish a batch interrupted between the final write and saving progress.
        if pending and len(installed) == len(inventory):
            complete = (_matches(pending, installed) if "packages" in pending else
                        all(item.sha == pending["sha"] for item in installed.values()))
            if complete:
                clean = dict(entry.data)
                del clean[CONF_PENDING]
                if "packages" in pending:
                    prior = content
                    content = {k: v for k, v in pending.items() if k != "rollback"}
                    clean[CONF_CONTENT] = content
                    clean[CONF_PREVIOUS] = prior
                else:
                    # Legacy operations only knew the shared SHA.
                    clean.pop(CONF_CONTENT, None)
                    clean.pop(CONF_PREVIOUS, None)
                    content = prior = {}
                self.hass.config_entries.async_update_entry(entry, data=clean)
                pending = None
        candidate = None
        previous = {}
        if pending and not pending.get("rollback"):
            candidate = Revision(pending["sha"], pending["version"], pending["stable"])
        elif pending or (_matches(content, installed) and prior):
            # A package retained across commits needs no rollback copy. Require
            # every other copy to match the same previous repository state.
            target = pending or prior
            records = target.get("packages")
            if records is None or records.keys() == inventory.keys():
                for domain, (_, current, old) in inventory.items():
                    sha = records[domain]["sha"] if records else target["sha"]
                    if current and current.sha == sha:
                        continue
                    if not old or old.sha != sha:
                        previous.clear()
                        break
                    previous[domain] = old
        elif len({item.sha for item in installed.values()}) == 1:
            # Entries created before content tracking only recorded a common commit.
            previous = {k: item for k, (_, _, item) in inventory.items() if item}
            if (len(previous) != len(inventory) or len({p.sha for p in previous.values()}) != 1
                    or any(previous[k].sha == item.sha for k, item in installed.items())):
                previous = {}
        version = content.get("version") if _matches(content, installed) else None
        previous_version = (pending or prior).get("version") if previous else None
        paused = any(s.paused for s in installed.values())
        return UpdateData(installed, previous, candidate, bool(pending), paused, version, previous_version)

    async def _async_update_data(self) -> UpdateData:
        async with self._lock:
            try:
                data = await self.async_read_installation()
                if data.pending or data.paused:
                    return data
                if await self.github.repository_id() != self.repository_id:
                    raise ManagerError("repository_changed")
                revision = await self.github.latest(self._branch)
                entry = self.config_entry
                content = await async_baseline(
                    self.hass, self.github, data.installed, entry.data.get(CONF_CONTENT, {})
                )
                if content != entry.data.get(CONF_CONTENT):
                    clean = {**entry.data, CONF_CONTENT: content}
                    clean.pop(CONF_PREVIOUS, None)
                    self.hass.config_entries.async_update_entry(entry, data=clean)
                    data = await self.async_read_installation()
                # Never downgrade a newer package after joining legacy entries.
                if (content["sha"] != revision.sha and (not revision.stable or (
                        all(Version(revision.version) >= Version(item.version)
                            for item in data.installed.values())
                        and any(Version(revision.version) > Version(item.version)
                                for item in data.installed.values())
                ))):
                    target = None
                    if all(record["hash"] for record in content["packages"].values()):
                        raw = await self.github.archive(revision.sha)
                        packages = await self.hass.async_add_executor_job(read_packages, raw)
                        target = package_revision(revision, packages, entry.data[CONF_PACKAGES], content)
                    if target and _matches(target, data.installed):
                        # A documentation-only commit advances the checked revision,
                        # never the build IDs or the last useful rollback point.
                        self.hass.config_entries.async_update_entry(
                            entry, data={**entry.data, CONF_CONTENT: target}
                        )
                        data = await self.async_read_installation()
                    else:
                        data = replace(data, candidate=revision)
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
        content = entry.data.get(CONF_CONTENT, {})
        target = package_revision(revision, packages, domains, content)
        pending = entry.data.get(CONF_PENDING)
        if pending and "packages" in pending:
            # A retry must reproduce the reviewed inputs, including any skipped builds.
            for domain, record in pending["packages"].items():
                if target["packages"][domain]["hash"] != record["hash"]:
                    raise ManagerError("installation_changed")
            target = pending
        await async_preflight(
            self.hass, self.repository_id, revision, packages, inventory,
            approvals=approvals, target=target,
        )
        if len(domains) > 1:
            self.hass.config_entries.async_update_entry(
                entry, data={**entry.data, CONF_PENDING: target}
            )
        await async_apply_packages(
            self.hass, self.repository_id, revision, packages, inventory, target, approvals=approvals
        )
        if len(domains) == 1:
            self.hass.config_entries.async_update_entry(
                entry, data={**entry.data, CONF_CONTENT: target, CONF_PREVIOUS: content}
            )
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
            targets = data.previous
            rollback = entry.data.get(CONF_PENDING)
            if not rollback and _matches(entry.data.get(CONF_CONTENT, {}), data.installed):
                rollback = entry.data.get(CONF_PREVIOUS)
            if not rollback:
                rollback = {"sha": next(iter(targets.values())).sha}
            apps_to_restore = {}
            archives = {}
            for domain, old in targets.items():
                if not domain.startswith("app."):
                    ensure_marketplace_released(self.hass, domain)
                    continue
                if not old.sha or await self.github.repository_id() != self.repository_id:
                    raise ManagerError("rollback_unavailable")
                if old.sha not in archives:
                    raw = await self.github.archive(old.sha)
                    archives[old.sha] = await self.hass.async_add_executor_job(read_packages, raw)
                packages = archives[old.sha]
                digest = rollback.get("packages", {}).get(domain, {}).get("hash")
                if digest and (domain not in packages or packages[domain].content_hash != digest):
                    raise ManagerError("rollback_unavailable")
                revision = Revision(old.sha, old.label, False)
                inventory = await async_inventory(self.hass, self.repository_id, [domain])
                await async_preflight(
                    self.hass, self.repository_id, revision, packages, inventory,
                    approvals={domain: old.permissions}, rollback=True
                )
                apps_to_restore[domain] = (packages[domain], revision)
            self.hass.config_entries.async_update_entry(
                entry, data={**entry.data, CONF_PENDING: {**rollback, "rollback": True}}
            )
            try:
                for domain, old in targets.items():
                    current = data.installed[domain]
                    if domain in apps_to_restore:
                        package, revision = apps_to_restore[domain]
                        await AppInstaller(self.hass, domain, self.repository_id).install(
                            package, revision, current, approved=old.permissions, rollback=True
                        )
                    else:
                        installer = Installer(self.hass.config.config_dir, domain, self.repository_id)
                        await async_change_installation(
                            self.hass, domain, lambda: installer.rollback(current, old),
                            integration_name=entry.title,
                        )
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
