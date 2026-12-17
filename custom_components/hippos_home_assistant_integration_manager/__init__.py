"""Hippo's Home Assistant Integration Manager."""

from homeassistant.const import Platform
from homeassistant.core import HomeAssistant, callback
from homeassistant.exceptions import ConfigEntryError, ConfigEntryNotReady
from homeassistant.helpers import issue_registry as ir

from .const import CONF_MARKETPLACE_TAKEOVER, CONF_PACKAGES, DOMAIN
from .coordinator import ManagerCoordinator, ManagerEntry
from .installer import Installer
from .models import ManagerError
from .takeover import async_take_over_marketplace

_PLATFORMS = (Platform.BUTTON, Platform.UPDATE)


async def async_migrate_entry(hass: HomeAssistant, entry: ManagerEntry) -> bool:
    """Preserve the entity IDs and ownership of each existing installation."""
    if entry.version != 1:
        return False
    data = dict(entry.data)
    data[CONF_PACKAGES] = [data.pop("integration")]
    # Old entries for the same repo may disagree on credentials or branch.
    # Joining them requires choosing which entry to keep in the options flow.
    hass.config_entries.async_update_entry(entry, data=data, version=2)
    return True


async def async_setup_entry(hass: HomeAssistant, entry: ManagerEntry) -> bool:
    """Start tracking a repository installed by the config flow."""
    try:
        coordinator = ManagerCoordinator(hass, entry)
        if CONF_MARKETPLACE_TAKEOVER in entry.data:
            installer = Installer(hass.config.config_dir, entry.data[CONF_PACKAGES][0], coordinator.repository_id)
            await async_take_over_marketplace(hass, entry, installer)
        coordinator.data = await coordinator.async_read_installation()
    except ManagerError as err:
        if err.key in {"marketplace_busy", "marketplace_save_failed", "marketplace_unavailable"}:
            raise ConfigEntryNotReady(translation_domain=DOMAIN, translation_key=err.key) from None
        raise ConfigEntryError(translation_domain=DOMAIN, translation_key=err.key) from None
    entry.runtime_data = coordinator
    issue_id = f"incomplete_{entry.entry_id}"

    @callback
    def report_progress() -> None:
        if coordinator.data.pending:
            ir.async_create_issue(
                hass, DOMAIN, issue_id, is_fixable=False, severity=ir.IssueSeverity.WARNING,
                translation_key="incomplete", translation_placeholders={"name": entry.title},
            )
        else:
            ir.async_delete_issue(hass, DOMAIN, issue_id)

    entry.async_on_unload(coordinator.async_add_listener(report_progress))
    entry.async_on_unload(lambda: ir.async_delete_issue(hass, DOMAIN, issue_id))
    report_progress()
    await hass.config_entries.async_forward_entry_setups(entry, _PLATFORMS)
    entry.async_create_task(hass, coordinator.async_refresh(), "Check for integration updates")
    return True


async def async_unload_entry(hass: HomeAssistant, entry: ManagerEntry) -> bool:
    """Stop managing the integration while leaving its installation in place."""
    return await hass.config_entries.async_unload_platforms(entry, _PLATFORMS)
