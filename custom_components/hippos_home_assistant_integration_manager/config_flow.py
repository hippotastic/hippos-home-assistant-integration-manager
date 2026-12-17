"""Configure repository access and confirm the component to install."""

import asyncio
from dataclasses import replace
import json
from typing import Any

import probatio
import voluptuous as vol

from homeassistant.config_entries import (
    ConfigEntry,
    ConfigEntryState,
    ConfigFlow,
    ConfigFlowResult,
    OptionsFlow,
    OptionsFlowWithReload,
)
from homeassistant.const import CONF_TOKEN
from homeassistant.core import HomeAssistant, callback
from homeassistant.data_entry_flow import Optional, Required
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from homeassistant.helpers.selector import (
    SelectOptionDict,
    SelectSelector,
    SelectSelectorConfig,
    SelectSelectorMode,
    TextSelector,
    TextSelectorConfig,
    TextSelectorType,
)

from .apps import AppInstaller
from .archive import read_packages
from .const import (
    CONF_AUTO_INSTALL,
    CONF_BRANCH,
    CONF_CONTENT,
    CONF_PREVIOUS,
    CONF_PACKAGES,
    CONF_PENDING,
    CONF_INTERVAL,
    CONF_MARKETPLACE_TAKEOVER,
    CONF_REPOSITORY,
    CONF_REPOSITORY_ID,
    DEFAULT_INTERVAL,
    DOMAIN,
    INTERVALS,
)
from .coordinator import (
    ManagerEntry, UpdateData, async_apply_packages, async_baseline, async_inventory, async_preflight,
    package_revision,
)
from .github import GitHub, normalize_branch
from .ha import async_change_installation, ensure_marketplace_released, marketplace_owner
from .installer import Installer
from .models import Installation, ManagerError, Package, Revision

_CONFIRM = "confirm"
_TOKEN_SOURCE = "token_source"
_NEW_TOKEN = "new"
_PASSWORD = TextSelector(TextSelectorConfig(type=TextSelectorType.PASSWORD))


def _entries(hass: HomeAssistant, repository_id: int) -> list[ConfigEntry]:
    return [entry for entry in hass.config_entries.async_entries(DOMAIN)
            if entry.data.get(CONF_REPOSITORY_ID) == repository_id]


def _package_schema(packages: dict[str, Package], selected: list[str]) -> vol.Schema:
    options = [
        SelectOptionDict(label=f"{package.name} ({domain})", value=domain)
        for domain, package in packages.items()
    ]
    return vol.Schema({
        vol.Required(CONF_PACKAGES, default=selected): SelectSelector(
            SelectSelectorConfig(options=options, multiple=True, mode=SelectSelectorMode.LIST)
        )
    })


def _access(packages: dict[str, Package], domains: list[str]) -> dict[str, str]:
    return {d: packages[d].permissions for d in domains if packages[d].permissions is not None}


def _summary(packages: dict[str, Package], domains: list[str], revision: Revision) -> dict[str, str]:
    # Only validated package identifiers and versions appear outside permission data.
    access = {d: json.loads(value) for d, value in _access(packages, domains).items()}
    return {
        "packages": "\n".join(f"- {d} ({packages[d].version})" for d in domains),
        "commit": revision.sha[:12],
        "permissions": json.dumps(access, ensure_ascii=True, indent=2).replace(chr(96), r"\u0060"),
    }


def _available(packages: dict[str, Package]) -> dict[str, Package]:
    # A config dialog can stay open indefinitely. Keep only the reviewed metadata.
    return {domain: replace(package, files={}) for domain, package in packages.items()
            if domain not in {DOMAIN, "app.hippos_app_installer"}}


class IntegrationManagerConfigFlow(ConfigFlow, domain=DOMAIN):
    """Select packages from a single GitHub repository."""

    VERSION = 2
    _github: GitHub
    _token: str
    _repository_id: int
    _revision: Revision
    _branch: str
    _packages: dict[str, Package]
    _domain: str
    _installation_preview: tuple[bool, Installation | None]
    _takeover_preview: dict[str, str]

    @staticmethod
    @callback
    def async_get_options_flow(config_entry: ConfigEntry) -> OptionsFlow:
        """Manage the update policy and locally retained version."""
        return IntegrationManagerOptionsFlow()

    async def async_step_user(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        """Check access and discover integrations at a pinned commit."""
        token_entries = self._token_entries()
        errors = {}
        if user_input is not None:
            try:
                self._token = self._resolve_token(user_input, token_entries)
                self._branch = normalize_branch(user_input.get(CONF_BRANCH, ""))
                self._github = GitHub(
                    async_get_clientsession(self.hass), user_input[CONF_REPOSITORY], self._token
                )
                self._repository_id = await self._github.repository_id()
                if _entries(self.hass, self._repository_id):
                    return self.async_abort(reason="repository_configured")
                await self.async_set_unique_id(f"repo_{self._repository_id}")
                self._abort_if_unique_id_configured()
                self._revision = await self._github.latest(self._branch)
                self._packages = _available(await self._async_packages())
                if not self._packages:
                    raise ManagerError("protected_domain")
            except ManagerError as err:
                errors["base"] = err.key
            else:
                if len(self._packages) == 1:
                    return await self.async_step_select(
                        {CONF_PACKAGES: list(self._packages)}
                    )
                return await self.async_step_select()

        return self.async_show_form(
            step_id="user",
            data_schema=probatio.Schema(
                {
                    Required(CONF_REPOSITORY): str,
                    **self._token_fields(token_entries),
                    Optional(CONF_BRANCH): str,
                }
            ),
            errors=errors,
        )

    async def async_step_select(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        """Present one selection for apps and integrations."""
        if user_input is None:
            return self.async_show_form(step_id="select", data_schema=_package_schema(self._packages, []))
        chosen = user_input[CONF_PACKAGES]
        self._domains = [d for d in self._packages if d in chosen]
        if not self._domains or len(chosen) != len(self._domains):
            return self.async_abort(reason="integration_missing")
        self._domain = self._domains[0]
        if len(self._domains) > 1:
            return await self.async_step_confirm_packages()
        if self._packages[self._domain].permissions is not None:
            return await self.async_step_confirm_app()
        return await self.async_step_confirm()

    async def async_step_confirm_packages(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        """Review the complete selection before any transfer or directory exchange."""
        try:
            if not user_input or not user_input.get(_CONFIRM):
                self._preview = await async_inventory(self.hass, self._repository_id, self._domains)
                await async_preflight(
                    self.hass, self._repository_id, self._revision, self._packages, self._preview,
                    approvals=_access(self._packages, self._domains),
                )
                return self.async_show_form(
                    step_id="confirm_packages",
                    data_schema=vol.Schema({vol.Required(_CONFIRM, default=False): bool}),
                    description_placeholders=_summary(self._packages, self._domains, self._revision),
                )
            async with self.hass.data.setdefault((DOMAIN, self._repository_id), asyncio.Lock()):
                if _entries(self.hass, self._repository_id):
                    raise ManagerError("repository_configured")
                if await self._github.repository_id() != self._repository_id:
                    raise ManagerError("repository_changed")
                fresh = await self._async_packages()
                inventory = await async_inventory(self.hass, self._repository_id, self._domains)
                if self._preview != inventory:
                    raise ManagerError("installation_changed")
                approved = _access(self._packages, self._domains)
                target = package_revision(self._revision, fresh, self._domains)
                self._packages = _available(fresh)
                await async_preflight(
                    self.hass, self._repository_id, self._revision, fresh, inventory, approvals=approved
                )
                try:
                    await async_apply_packages(
                        self.hass, self._repository_id, self._revision, fresh, inventory, target, approvals=approved
                    )
                except ManagerError:
                    # Keep an entry with an actionable retry when a later package fails.
                    return self._create_installation_entry(pending=target)
        except ManagerError as err:
            return self.async_abort(reason=err.key)
        return self._create_installation_entry()

    async def async_step_confirm_app(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Show the exact revision and its requested Supervisor access before any writes."""
        if "hassio" not in self.hass.config.components:
            return self.async_abort(reason="supervisor_required")
        package = self._packages[self._domain]
        permissions = package.permissions
        name, version = package.name, package.version
        if user_input and user_input.get(_CONFIRM):
            try:
                if await self._github.repository_id() != self._repository_id:
                    raise ManagerError("repository_changed")
                package = (await self._async_packages(self._domain))[self._domain]
                installer = AppInstaller(self.hass, self._domain, self._repository_id)
                await installer.install(package, self._revision, None, approved=permissions)
                self._packages[self._domain] = replace(package, files={})
            except ManagerError as err:
                return self.async_abort(reason=err.key)
            return self._create_installation_entry()
        return self.async_show_form(
            step_id="confirm_app",
            data_schema=vol.Schema({vol.Required(_CONFIRM, default=False): bool}),
            description_placeholders={
                "repository": self._github.repository, "app": name, "version": version,
                "slug": self._domain[4:], "commit": self._revision.sha[:12],
                "permissions": permissions.replace(chr(96), r"\u0060"),
            },
        )

    async def async_step_confirm(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        """Review the selected integration before installing it."""
        return await self._async_confirm_installation(user_input, replacing=False)

    async def async_step_confirm_replace(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Ask for explicit consent to replace existing integration files."""
        return await self._async_confirm_installation(user_input, replacing=True)

    async def _async_confirm_installation(
        self, user_input: dict[str, Any] | None, *, replacing: bool
    ) -> ConfigFlowResult:
        """Install only if the confirmation matches the previewed directory state."""
        try:
            if user_input is None:
                if marketplace_owner(self.hass, self._domain) is not None:
                    return await self.async_step_takeover()
            else:
                ensure_marketplace_released(self.hass, self._domain)
            installer = Installer(self.hass.config.config_dir, self._domain, self._repository_id)
            exists, current, _ = await self.hass.async_add_executor_job(installer.inspect)
            if current is not None and current.repository_id != self._repository_id:
                raise ManagerError("installation_owned")
        except ManagerError as err:
            return self.async_abort(reason=err.key)

        package = self._packages[self._domain]
        name, version = package.name, package.version
        if user_input is not None:
            try:
                if exists != replacing or (exists, current) != self._installation_preview:
                    raise ManagerError("installation_changed")
                if await self._github.repository_id() != self._repository_id:
                    raise ManagerError("repository_changed")
                package = (await self._async_packages(self._domain))[self._domain]
                await async_change_installation(
                    self.hass, self._domain,
                    lambda: installer.install(
                        package, self._revision, adopt=exists and current is None, expected=current
                    ),
                    integration_name=package.name,
                    first_install=not exists,
                )
                self._packages[self._domain] = replace(package, files={})
            except ManagerError as err:
                return self.async_abort(reason=err.key)
            return self._create_installation_entry()

        self._installation_preview = (exists, current)
        placeholders = {
            "repository": self._github.repository,
            "integration": name,
            "domain": self._domain,
            "version": version,
            "commit": self._revision.sha[:12],
        }
        if exists:
            placeholders["existing"] = f"custom_components/{self._domain}"

        return self.async_show_form(
            step_id="confirm_replace" if exists else "confirm",
            data_schema=vol.Schema({}),
            description_placeholders=placeholders,
        )

    async def async_step_takeover(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Ask before taking over an installed Marketplace component in place."""
        try:
            owner = marketplace_owner(self.hass, self._domain)
            if owner is None:
                raise ManagerError("installation_changed")
            if owner.installing:
                raise ManagerError("marketplace_busy")
            installer = Installer(self.hass.config.config_dir, self._domain, self._repository_id)
            version = await self.hass.async_add_executor_job(installer.takeover_version)
            consent = {"id": owner.data.id, "version": version}
            if user_input is not None:
                if consent != self._takeover_preview:
                    raise ManagerError("installation_changed")
                if await self._github.repository_id() != self._repository_id:
                    raise ManagerError("repository_changed")
                return self._create_installation_entry(consent)
        except ManagerError as err:
            return self.async_abort(reason=err.key)

        self._takeover_preview = consent
        return self.async_show_form(
            step_id="takeover",
            data_schema=vol.Schema({}),
            description_placeholders={
                "integration": self._packages[self._domain].name,
                "version": version,
                "marketplace_repository": owner.data.full_name,
                "repository": self._github.repository,
            },
        )

    @callback
    def _create_installation_entry(
        self, takeover: dict[str, str] | None = None, *, pending: dict | None = None
    ) -> ConfigFlowResult:
        data: dict[str, Any] = {
            CONF_REPOSITORY: self._github.repository,
            CONF_TOKEN: self._token,
            CONF_REPOSITORY_ID: self._repository_id,
            CONF_PACKAGES: self._domains,
        }
        if pending:
            data[CONF_PENDING] = pending
        elif takeover is None:
            data[CONF_CONTENT] = package_revision(self._revision, self._packages, self._domains)
        if takeover is not None:
            data[CONF_MARKETPLACE_TAKEOVER] = takeover
        return self.async_create_entry(
            title=self._packages[self._domain].name if len(self._domains) == 1 else self._github.repository,
            data=data,
            options={CONF_BRANCH: self._branch},
        )

    async def _async_packages(self, domain: str | None = None) -> dict[str, Package]:
        contents = await self._github.archive(self._revision.sha)
        return await self.hass.async_add_executor_job(read_packages, contents, domain)

    async def async_step_reauth(self, entry_data: dict[str, Any]) -> ConfigFlowResult:
        """Replace an expired or revoked GitHub token."""
        return await self.async_step_reauth_confirm()

    async def async_step_reauth_confirm(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Repair access without changing the repository or channel."""
        return await self._async_token_form(self._get_reauth_entry(), "reauth_confirm", user_input)

    async def async_step_reconfigure(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Rotate a token before GitHub expires it."""
        return await self._async_token_form(
            self._get_reconfigure_entry(), "reconfigure", user_input
        )

    async def _async_token_form(
        self, entry: ConfigEntry, step: str, user_input: dict[str, Any] | None
    ) -> ConfigFlowResult:
        token_entries = self._token_entries(exclude_entry_id=entry.entry_id)
        errors = {}
        if user_input is not None:
            try:
                token = self._resolve_token(user_input, token_entries)
                github = GitHub(async_get_clientsession(self.hass), entry.data[CONF_REPOSITORY], token)
                if await github.repository_id() != entry.data[CONF_REPOSITORY_ID]:
                    raise ManagerError("repository_changed")
                await github.latest(entry.options.get(CONF_BRANCH, ""))
            except ManagerError as err:
                errors["base"] = err.key
            else:
                return self.async_update_reload_and_abort(entry, data_updates={CONF_TOKEN: token})

        return self.async_show_form(
            step_id=step,
            data_schema=probatio.Schema(self._token_fields(token_entries)),
            description_placeholders={"repository": entry.data[CONF_REPOSITORY]},
            errors=errors,
        )

    @callback
    def _token_entries(self, exclude_entry_id: str | None = None) -> dict[str, ConfigEntry]:
        return {
            entry.entry_id: entry
            for entry in self.hass.config_entries.async_entries(DOMAIN)
            if entry.entry_id != exclude_entry_id and entry.data.get(CONF_TOKEN)
        }

    @staticmethod
    def _token_fields(entries: dict[str, ConfigEntry]) -> dict[Required, SelectSelector | TextSelector]:
        if not entries:
            return {Required(CONF_TOKEN): _PASSWORD}
        return {
            Required(_TOKEN_SOURCE, default=_NEW_TOKEN): SelectSelector(
                SelectSelectorConfig(
                    mode=SelectSelectorMode.DROPDOWN,
                    translation_key=_TOKEN_SOURCE,
                    options=[
                        SelectOptionDict(label="Enter a new token", value=_NEW_TOKEN),
                        *(
                            SelectOptionDict(
                                label=f"{entry.title} ({entry.data[CONF_REPOSITORY]})",
                                value=entry_id,
                            )
                            for entry_id, entry in entries.items()
                        ),
                    ],
                )
            ),
            Required(CONF_TOKEN, visible={"field": _TOKEN_SOURCE, "value": _NEW_TOKEN}): _PASSWORD,
        }

    @staticmethod
    def _resolve_token(user_input: dict[str, Any], entries: dict[str, ConfigEntry]) -> str:
        source = user_input.get(_TOKEN_SOURCE, _NEW_TOKEN)
        if source == _NEW_TOKEN:
            return user_input[CONF_TOKEN].strip()
        # The source entry may have been removed since the selector was shown.
        if (entry := entries.get(source)) is None:
            raise ManagerError("token_source_unavailable")
        return entry.data[CONF_TOKEN]


class IntegrationManagerOptionsFlow(OptionsFlowWithReload):
    """Configure polling and expose rollback and resume to administrators."""

    config_entry: ManagerEntry
    _rollback_preview: UpdateData

    async def async_step_init(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        """Offer the operations currently available for this installation."""
        if self.config_entry.state is ConfigEntryState.LOADED:
            data = self.config_entry.runtime_data.data
            options = ["settings"]
            entries = _entries(self.hass, self.config_entry.data[CONF_REPOSITORY_ID])
            if len(entries) > 1:
                options.append("merge")
            elif not data.pending and not data.paused:
                options.append("packages")
            if data.candidate and any(d.startswith("app.") for d in self.config_entry.data[CONF_PACKAGES]):
                options.append("review_app")
            if data.previous:
                options.append("rollback")
            if data.paused and not data.pending:
                options.append("resume")
            return self.async_show_menu(step_id="init", menu_options=options)
        return await self.async_step_settings()

    async def async_step_merge(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        """Keep the selected entry's token, options and registry IDs. Do not reinstall files."""
        entry = self.config_entry
        repository_id = entry.data[CONF_REPOSITORY_ID]
        async with self.hass.data.setdefault((DOMAIN, repository_id), asyncio.Lock()):
            entries = _entries(self.hass, repository_id)
            if len(entries) < 2 or any(
                other.state is not ConfigEntryState.LOADED or CONF_PENDING in other.data
                or CONF_MARKETPLACE_TAKEOVER in other.data for other in entries
            ):
                return self.async_abort(reason="installation_changed")
            domains = list(dict.fromkeys(d for e in entries for d in e.data[CONF_PACKAGES]))
            preview = [(e.entry_id, e.modified_at) for e in entries]
            if not user_input or not user_input.get(_CONFIRM):
                self._merge_preview = preview
                return self.async_show_form(
                    step_id="merge",
                    data_schema=vol.Schema({vol.Required(_CONFIRM, default=False): bool}),
                    description_placeholders={
                        "keep": entry.title,
                        "others": ", ".join(e.title for e in entries if e is not entry),
                        "packages": ", ".join(domains),
                        "branch": entry.options.get(CONF_BRANCH) or "Release",
                        "interval": str(entry.options.get(CONF_INTERVAL, DEFAULT_INTERVAL)),
                        "automatic": "✓" if entry.options.get(CONF_AUTO_INSTALL, False) else "✗",
                    },
                )
            if preview != self._merge_preview:
                return self.async_abort(reason="installation_changed")
            try:
                if await entry.runtime_data.github.repository_id() != repository_id:
                    raise ManagerError("repository_changed")
                inventory = await async_inventory(self.hass, repository_id, domains)
                if any(not current for _, current, _ in inventory.values()):
                    raise ManagerError("installation_changed")
            except ManagerError as err:
                return self.async_abort(reason=err.key)
            if preview != [(e.entry_id, e.modified_at) for e in _entries(self.hass, repository_id)]:
                return self.async_abort(reason="installation_changed")
            # Save the union first so a restart between removals never drops a package.
            merged = {**entry.data, CONF_PACKAGES: domains}
            merged.pop(CONF_PREVIOUS, None)
            self.hass.config_entries.async_update_entry(entry, data=merged)
            for other in entries:
                if other is not entry:
                    await self.hass.config_entries.async_remove(other.entry_id)
            self.hass.config_entries.async_schedule_reload(entry.entry_id)
        return self.async_abort(reason="merged")

    async def async_step_packages(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        """Choose the packages to keep managing, including newly published packages."""
        entry = self.config_entry
        coordinator = entry.runtime_data
        selected = entry.data[CONF_PACKAGES]
        if user_input is not None and (
            self._source != (entry.entry_id, entry.modified_at) or self._coordinator is not coordinator
        ):
            return self.async_abort(reason="installation_changed")
        if coordinator.data.pending or coordinator.data.paused:
            return self.async_abort(reason="installation_changed")
        try:
            if user_input is None:
                self._coordinator = coordinator
                self._source = (entry.entry_id, entry.modified_at)
                if await coordinator.github.repository_id() != coordinator.repository_id:
                    raise ManagerError("repository_changed")
                self._revision = await coordinator.github.latest(entry.options.get(CONF_BRANCH, ""))
                raw = await coordinator.github.archive(self._revision.sha)
                self._packages = _available(await self.hass.async_add_executor_job(read_packages, raw))
                return self.async_show_form(
                    step_id="packages",
                    data_schema=_package_schema(self._packages, [d for d in selected if d in self._packages]),
                )
            chosen = user_input[CONF_PACKAGES]
            self._domains = [d for d in self._packages if d in chosen]
            if not self._domains or len(chosen) != len(self._domains):
                raise ManagerError("integration_missing")
            if set(self._domains) == set(selected):
                return self.async_abort(reason="unchanged")
            self._selected = list(selected)
            self._preview = await async_inventory(self.hass, coordinator.repository_id, self._domains)
            return await self.async_step_confirm_packages()
        except ManagerError as err:
            return self.async_abort(reason=err.key)

    async def async_step_confirm_packages(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        """Detach without uninstalling. A new selection installs the reviewed revision."""
        entry = self.config_entry
        coordinator = entry.runtime_data
        removed = [d for d in self._selected if d not in self._domains]
        adding = any(d not in self._selected for d in self._domains)
        if not user_input or not user_input.get(_CONFIRM):
            return self.async_show_form(
                step_id="confirm_packages",
                data_schema=vol.Schema({vol.Required(_CONFIRM, default=False): bool}),
                description_placeholders={
                    **_summary(self._packages, self._domains, self._revision),
                    "removed": ", ".join(removed) or "–",
                },
            )
        async with self.hass.data.setdefault((DOMAIN, coordinator.repository_id), asyncio.Lock()):
            if (self._selected != entry.data[CONF_PACKAGES] or self._coordinator is not coordinator
                    or self._source != (entry.entry_id, entry.modified_at)
                    or CONF_PENDING in entry.data or coordinator.data.paused):
                return self.async_abort(reason="installation_changed")
            updated = {**entry.data, CONF_PACKAGES: self._domains}
            updated.pop(CONF_PREVIOUS, None)
            try:
                if adding:
                    if await coordinator.github.repository_id() != coordinator.repository_id:
                        raise ManagerError("repository_changed")
                    raw = await coordinator.github.archive(self._revision.sha)
                    packages = await self.hass.async_add_executor_job(read_packages, raw)
                    approved = _access(self._packages, self._domains)
                    inventory = await async_inventory(self.hass, coordinator.repository_id, self._domains)
                    if inventory != self._preview:
                        raise ManagerError("installation_changed")
                    installed = {d: item for d, (_, item, _) in inventory.items() if item}
                    content = await async_baseline(
                        self.hass, coordinator.github, installed, entry.data.get(CONF_CONTENT, {})
                    )
                    target = package_revision(self._revision, packages, self._domains, content)
                    await async_preflight(
                        self.hass, coordinator.repository_id, self._revision, packages, inventory,
                        approvals=approved, target=target,
                    )
                    self.hass.config_entries.async_update_entry(
                        entry, data={**updated, CONF_PENDING: target}
                    )
                    await async_apply_packages(
                        self.hass, coordinator.repository_id, self._revision, packages, inventory,
                        target, approvals=approved,
                    )
                    updated[CONF_CONTENT] = target
            except ManagerError as err:
                if CONF_PENDING in entry.data:
                    self.hass.config_entries.async_schedule_reload(entry.entry_id)
                    return self.async_abort(reason="incomplete")
                return self.async_abort(reason=err.key)
            self.hass.config_entries.async_update_entry(entry, data=updated)
            self.hass.config_entries.async_schedule_reload(entry.entry_id)
        return self.async_abort(reason="packages_changed")

    async def async_step_settings(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        """Set the channel, interval, and opt in to automatic stable updates."""
        errors = {}
        if user_input is not None:
            try:
                branch = normalize_branch(user_input.get(CONF_BRANCH, ""))
                hours = int(user_input[CONF_INTERVAL])
                automatic = user_input[CONF_AUTO_INSTALL]
                if automatic and (branch or hours == 0):
                    raise ManagerError("automatic_requires_stable_polling")
                if branch != self.config_entry.options.get(CONF_BRANCH, ""):
                    data = self.config_entry.data
                    github = GitHub(
                        async_get_clientsession(self.hass), data[CONF_REPOSITORY], data[CONF_TOKEN]
                    )
                    if await github.repository_id() != data[CONF_REPOSITORY_ID]:
                        raise ManagerError("repository_changed")
                    await github.latest(branch)
            except ManagerError as err:
                errors["base"] = err.key
            else:
                return self.async_create_entry(
                    data={CONF_BRANCH: branch, CONF_INTERVAL: hours, CONF_AUTO_INSTALL: automatic}
                )

        options = self.config_entry.options
        return self.async_show_form(
            step_id="settings",
            data_schema=vol.Schema(
                {
                    vol.Optional(CONF_BRANCH, default=options.get(CONF_BRANCH, "")): str,
                    vol.Required(
                        CONF_INTERVAL, default=str(options.get(CONF_INTERVAL, DEFAULT_INTERVAL))
                    ): SelectSelector(
                        SelectSelectorConfig(
                            options=[str(interval) for interval in INTERVALS],
                            translation_key="check_interval",
                        )
                    ),
                    vol.Required(
                        CONF_AUTO_INSTALL, default=options.get(CONF_AUTO_INSTALL, False)
                    ): bool,
                }
            ),
            errors=errors,
        )

    async def async_step_review_app(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Authorize only the displayed permissions and revision."""
        coordinator = self.config_entry.runtime_data
        candidate = coordinator.data.candidate
        if candidate is None:
            return self.async_abort(reason="no_update")
        try:
            if user_input and user_input.get(_CONFIRM):
                await coordinator.async_install(reviewed=self._reviewed)
                return self.async_abort(reason="app_updated")
            if await coordinator.github.repository_id() != coordinator.repository_id:
                raise ManagerError("repository_changed")
            raw = await coordinator.github.archive(candidate.sha)
            packages = await self.hass.async_add_executor_job(read_packages, raw)
            domains = self.config_entry.data[CONF_PACKAGES]
            if not set(domains) <= packages.keys():
                raise ManagerError("integration_missing")
            permissions = _summary(packages, domains, candidate)["permissions"]
            self._reviewed = (candidate.sha, _access(packages, domains))
        except ManagerError as err:
            return self.async_abort(reason=err.key)
        return self.async_show_form(
            step_id="review_app",
            data_schema=vol.Schema({vol.Required(_CONFIRM, default=False): bool}),
            description_placeholders={
                "commit": candidate.sha[:12],
                "permissions": permissions.replace(chr(96), r"\u0060"),
            },
        )

    async def async_step_rollback(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        """Confirm a rollback to the local previous version."""
        coordinator = self.config_entry.runtime_data
        data = coordinator.data
        if not data.previous:
            return self.async_abort(reason="rollback_unavailable")
        if user_input is not None and user_input[_CONFIRM]:
            try:
                await coordinator.async_rollback(self._rollback_preview)
            except ManagerError as err:
                return self.async_abort(reason=err.key)
            return self.async_abort(reason="rolled_back")

        self._rollback_preview = data
        return self.async_show_form(
            step_id="rollback",
            data_schema=vol.Schema({vol.Required(_CONFIRM, default=False): bool}),
            description_placeholders={"version": data.previous_version or next(iter(data.previous.values())).label},
        )

    async def async_step_resume(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        """Resume checks after a rollback."""
        coordinator = self.config_entry.runtime_data
        try:
            await coordinator.async_resume(coordinator.data)
        except ManagerError as err:
            return self.async_abort(reason=err.key)
        return self.async_abort(reason="resumed")
