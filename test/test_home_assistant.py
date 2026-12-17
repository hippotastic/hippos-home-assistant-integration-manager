"""Exercise production config flows and update actions in Home Assistant Core."""

from dataclasses import replace
from pathlib import Path
import shutil
from tempfile import TemporaryDirectory
from unittest import IsolatedAsyncioTestCase
from unittest.mock import AsyncMock, Mock, patch

from aiohttp import ClientSession

import custom_components

from homeassistant import loader
from homeassistant.auth.const import GROUP_ID_ADMIN, GROUP_ID_USER
from homeassistant.bootstrap import async_from_config_dict
from homeassistant.components import marketplace
from homeassistant.components.homeassistant import async_set_stop_handler
from homeassistant.components.homeassistant import services as core_services
from homeassistant.components.marketplace import base as marketplace_base
from homeassistant.components.marketplace.const import SIGNAL_REPOSITORY_INSTALLED
from homeassistant.components.marketplace.repositories.integration import IntegrationRepository
from homeassistant.components.marketplace.utils.storage import (
    async_load_from_storage,
    get_storage_for_key,
)
from homeassistant.components.repairs import repairs_flow_manager
from homeassistant.components.update import UpdateEntityFeature, websocket_release_notes
from homeassistant.config_entries import (
    ConfigEntry,
    ConfigEntryDisabler,
    ConfigEntryState,
    SOURCE_REAUTH,
    SOURCE_RECONFIGURE,
    SOURCE_USER,
)
from homeassistant.const import MAJOR_VERSION, MINOR_VERSION
from homeassistant.core import Context, CoreState, HomeAssistant
from homeassistant.exceptions import Unauthorized
from homeassistant.helpers import device_registry as dr, entity_registry as er, issue_registry as ir
from homeassistant.helpers.data_entry_flow import FlowManagerIndexView
from homeassistant.helpers.dispatcher import async_dispatcher_send
from homeassistant.helpers.storage import WriteError
from homeassistant.helpers.translation import async_get_translations
from homeassistant.setup import async_setup_component

from custom_components.hippos_home_assistant_integration_manager import config_flow, coordinator, ha as manager_ha, takeover
from custom_components.hippos_home_assistant_integration_manager.archive import read_packages
from custom_components.hippos_home_assistant_integration_manager.const import CONF_MARKETPLACE_TAKEOVER, DOMAIN
from custom_components.hippos_home_assistant_integration_manager.github import GitHub
from custom_components.hippos_home_assistant_integration_manager.models import ManagerError, Revision

from fixtures import DOMAIN as TARGET, FIRST, REPOSITORY, REPOSITORY_ID, SECOND, TOKEN, make_archive


class HomeAssistantTests(IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        temporary = self.enterContext(TemporaryDirectory())
        self.config = Path(temporary)
        component = Path(__file__).parents[1] / "custom_components" / DOMAIN
        shutil.copytree(component, self.config / "custom_components" / DOMAIN)
        session = await self.enterAsyncContext(ClientSession())
        # Use the real Marketplace runtime without multicast or external refreshes.
        self.enterContext(
            patch.object(marketplace_base, "async_get_clientsession", return_value=session)
        )
        self.enterContext(patch.object(marketplace, "_async_start_once_started"))
        self.target = self.config / "custom_components" / TARGET
        # Network-less Docker has no multicast interface for HA's DNS resolver.
        # The GitHub client methods below are already replaced by fixtures.
        for module in (config_flow, coordinator):
            self.enterContext(patch.object(module, "async_get_clientsession", return_value=object()))
        self.repository_id = self.enterContext(
            patch.object(GitHub, "repository_id", return_value=REPOSITORY_ID)
        )
        self.latest = self.enterContext(patch.object(GitHub, "latest", return_value=FIRST))
        self.archive = self.enterContext(
            patch.object(
                GitHub, "archive",
                side_effect=lambda sha: make_archive(FIRST.version if sha == FIRST.sha else SECOND.version),
            )
        )
        await self._boot_home_assistant()

    async def _boot_home_assistant(self):
        self.hass = HomeAssistant(str(self.config))
        self.addAsyncCleanup(self._stop_home_assistant, self.hass)
        loader.async_setup(self.hass)
        self.assertIs(await async_from_config_dict({}, self.hass), self.hass)
        await self.hass.async_start()
        await self.hass.async_block_till_done()
        self.market_entry, = self.hass.config_entries.async_entries("marketplace")
        self.assertIs(self.market_entry.state, ConfigEntryState.LOADED)
        self.market = self.market_entry.runtime_data

    @staticmethod
    async def _stop_home_assistant(hass):
        if hass.state is not CoreState.stopped:
            await hass.async_stop(force=True)

    async def _marketplace_installation(self, *, catalog: bool = False):
        files = read_packages(make_archive(FIRST.version))[TARGET].files
        files["__init__.py"] = (
            b"async def async_setup_entry(hass, entry):\n    return True\n"
            b"async def async_unload_entry(hass, entry):\n    return True\n"
        )
        for path, content in files.items():
            destination = self.target / path
            destination.parent.mkdir(parents=True, exist_ok=True)
            destination.write_bytes(content)

        repository = IntegrationRepository(self.market, REPOSITORY)
        repository.data.id = str(REPOSITORY_ID)
        repository.data.domain = TARGET
        repository.data.installed = True
        repository.data.installed_version = FIRST.version
        repository.data.installed_commit = FIRST.sha
        self.market.repositories.register(repository, default=catalog)
        if not catalog:
            self.market.common.custom_repositories.add(repository.data.id)
        await self.market.data.async_write()
        async_dispatcher_send(self.hass, SIGNAL_REPOSITORY_INSTALLED, repository)

        await repository.reload_custom_components()
        entry = ConfigEntry(
            version=1, minor_version=1, domain=TARGET, title="Existing settings",
            data={"setting": "keep this"}, options={"custom_option": 7},
            source=SOURCE_USER, unique_id="existing-instance",
            discovery_keys={}, subentries_data=[],
        )
        await self.hass.config_entries.async_add(entry)
        device = dr.async_get(self.hass).async_get_or_create(
            config_entry_id=entry.entry_id, identifiers={(TARGET, "test-device")},
            name="Keep this device",
        )
        entity = er.async_get(self.hass).async_get_or_create(
            "sensor", TARGET, "test-reading", config_entry=entry, device_id=device.id,
            suggested_object_id="keep_this_sensor",
        )
        await self.hass.async_block_till_done()
        update = er.async_get(self.hass).async_get_entity_id("update", "marketplace", repository.data.id)
        self.assertIsNotNone(update)
        return repository, files, entry, device, entity, update

    async def _start_flow(self):
        result = await self.hass.config_entries.flow.async_init(DOMAIN, context={"source": SOURCE_USER})
        return await self.hass.config_entries.flow.async_configure(
            result["flow_id"], {"repository": REPOSITORY, "token": TOKEN}
        )

    async def _configure(self):
        result = await self._start_flow()
        self.assertEqual(result.get("step_id"), "confirm", result)
        self.assertFalse(self.target.exists())
        self.assertNotIn("existing", result["description_placeholders"])
        self.assertEqual(result["data_schema"]({}), {})
        self.assertNotIn(TOKEN, repr(result))
        result = await self.hass.config_entries.flow.async_configure(
            result["flow_id"], {}
        )
        self.assertEqual(result["type"], "create_entry", result)
        entry = result["result"]
        await self.hass.async_block_till_done()
        self.assertIs(entry.state, ConfigEntryState.LOADED)
        return entry

    async def test_fresh_config_flow_is_available_in_same_core_session(self):
        target = "example_first_install"
        self.target = self.target.with_name(target)
        # The unittest runner imported the workspace namespace before Core mounted the test config.
        self.enterContext(patch.object(custom_components, "__path__", [str(self.target.parent)]))
        self.archive.side_effect = lambda sha: make_archive(
            FIRST.version if sha == FIRST.sha else SECOND.version,
            config_flow=True, domain=target,
        )
        self.assertNotIn(target, await loader.async_get_config_flows(self.hass))

        manager_entry = await self._configure()
        self.assertIn(target, await loader.async_get_config_flows(self.hass))
        self.assertNotIn((DOMAIN, f"restart_{target}"), ir.async_get(self.hass).issues)

        flow = self.hass.config_entries.flow
        setup = await flow.async_init(target, context={"source": SOURCE_USER})
        self.assertEqual(setup["type"], "form", setup)
        setup = await flow.async_configure(setup["flow_id"], {})
        self.assertEqual(setup["type"], "create_entry", setup)
        await self.hass.async_block_till_done()
        self.assertIs(setup["result"].state, ConfigEntryState.LOADED)

        self.latest.return_value = SECOND
        await manager_entry.runtime_data.async_refresh()
        await manager_entry.runtime_data.async_install()
        self.assertIn((DOMAIN, f"restart_{target}"), ir.async_get(self.hass).issues)

    async def test_first_install_without_config_flow_requests_restart(self):
        await self._configure()
        self.assertNotIn(TARGET, await loader.async_get_config_flows(self.hass))
        issue = ir.async_get(self.hass).issues[(DOMAIN, f"restart_{TARGET}")]
        self.assertEqual(issue.issue_domain, TARGET)
        self.assertTrue(issue.is_fixable)
        self.assertEqual(issue.translation_placeholders, {"integration": "Example Extension"})

    async def test_restart_repair_requires_confirmation_and_handles_restart_refusal(self):
        await self._configure()
        self.assertTrue(await async_setup_component(self.hass, "repairs", {}))
        registry = ir.async_get(self.hass)
        issue_id = f"restart_{TARGET}"
        flow = repairs_flow_manager(self.hass)
        self.assertIsNotNone(flow)
        context = {"issue_id": issue_id}
        # Exercise the real Core restart service without stopping the test instance.
        stop = AsyncMock()
        async_set_stop_handler(self.hass, stop)

        form = await flow.async_init(DOMAIN, context=context)
        self.assertEqual(form["step_id"], "confirm_restart")
        self.assertEqual(form["data_schema"]({}), {})
        self.assertEqual(form["description_placeholders"], {"integration": "Example Extension"})
        translations = await async_get_translations(self.hass, "en", "issues", {DOMAIN})
        submit_key = f"component.{DOMAIN}.issues.restart_required.fix_flow.step.confirm_restart.submit"
        self.assertEqual(translations[submit_key], "Restart")
        stop.assert_not_awaited()
        flow.async_abort(form["flow_id"])
        stop.assert_not_awaited()
        self.assertIsNotNone(registry.async_get_issue(DOMAIN, issue_id))

        form = await flow.async_init(DOMAIN, context=context)
        with (
            patch.object(core_services.conf_util, "async_check_ha_config_file", return_value="Invalid fixture"),
            self.assertLogs(core_services.__name__, level="ERROR"),
        ):
            result = await flow.async_configure(form["flow_id"], {})
        self.assertEqual(result["errors"], {"base": "restart_failed"})
        self.assertIsNotNone(registry.async_get_issue(DOMAIN, issue_id))
        stop.assert_not_awaited()

        with patch.object(core_services.conf_util, "async_check_ha_config_file", return_value=None):
            result = await flow.async_configure(form["flow_id"], {})
        self.assertEqual(result["type"], "create_entry")
        stop.assert_awaited_once_with(self.hass, True)
        self.assertIsNone(registry.async_get_issue(DOMAIN, issue_id))

    async def test_first_install_requests_restart_if_discovery_fails(self):
        self.archive.side_effect = None
        self.archive.return_value = make_archive(FIRST.version, config_flow=True)
        with (
            patch.object(manager_ha, "async_get_custom_components", side_effect=OSError),
            self.assertLogs(manager_ha.__name__, level="ERROR"),
        ):
            await self._configure()
        self.assertTrue(self.target.is_dir())
        self.assertIn((DOMAIN, f"restart_{TARGET}"), ir.async_get(self.hass).issues)

    async def test_first_install_over_resolved_domain_requests_restart(self):
        self.archive.side_effect = None
        self.archive.return_value = make_archive(FIRST.version, config_flow=True)
        with (
            patch.object(manager_ha, "async_get_loaded_integration") as loaded,
            patch.object(manager_ha, "async_get_custom_components") as discovery,
        ):
            await self._configure()
        loaded.assert_called_once_with(self.hass, TARGET)
        discovery.assert_not_awaited()
        self.assertIn((DOMAIN, f"restart_{TARGET}"), ir.async_get(self.hass).issues)

    async def test_native_update_and_offline_rollback(self):
        entry = await self._configure()
        coordinator = entry.runtime_data
        registry = ir.async_get(self.hass)
        issue_id = f"restart_{TARGET}"
        original_issue = registry.issues[(DOMAIN, issue_id)]
        updates = er.async_get(self.hass).async_get_entity_id("update", DOMAIN, f"repo_{REPOSITORY_ID}")
        self.assertIsNotNone(updates)
        self.assertEqual(self.hass.states.get(updates).state, "off")
        self.assertEqual(self.hass.states.get(updates).attributes["installed_version"], FIRST.version)

        self.latest.return_value = SECOND
        self.archive.side_effect = lambda sha: make_archive(SECOND.version, name="Renamed Extension")
        await coordinator.async_refresh()
        self.assertEqual(registry.issues[(DOMAIN, issue_id)].created, original_issue.created)
        self.assertEqual(self.hass.states.get(updates).state, "on")
        self.assertEqual(self.hass.states.get(updates).attributes["latest_version"], SECOND.version)

        admin = await self.hass.auth.async_create_user("Admin", group_ids=[GROUP_ID_ADMIN])
        user = await self.hass.auth.async_create_user("User", group_ids=[GROUP_ID_USER])
        self.assertFalse(user.is_admin)
        for person, authorized in ((user, False), (admin, True)):
            operation = self.hass.services.async_call(
                "update", "install", {"entity_id": updates},
                blocking=True, context=Context(user_id=person.id),
            )
            if authorized:
                await operation
            else:
                with self.assertRaises(Unauthorized):
                    await operation

        self.archive.assert_awaited_with(SECOND.sha)
        self.assertEqual(self.hass.states.get(updates).state, "off")
        self.assertEqual((self.target / "blueprints/automation/example.yaml").read_text(), "1.1.0")
        issue = registry.issues[(DOMAIN, issue_id)]
        self.assertGreater(issue.created, original_issue.created)
        self.assertEqual(issue.translation_placeholders, {"integration": "Renamed Extension"})

        self.latest.side_effect = ManagerError("cannot_connect")
        await coordinator.async_refresh()
        self.assertEqual(self.hass.states.get(updates).state, "unavailable")
        options = self.hass.config_entries.options
        result = await options.async_init(entry.entry_id)
        self.assertIn("rollback", result["menu_options"])
        result = await options.async_configure(result["flow_id"], {"next_step_id": "rollback"})
        self.assertEqual(result["description_placeholders"]["version"], FIRST.version)
        requests_before = self.archive.await_count
        result = await options.async_configure(result["flow_id"], {"confirm": True})
        self.assertEqual(result["reason"], "rolled_back")
        self.assertEqual(self.archive.await_count, requests_before)
        self.assertTrue(coordinator.data.paused)
        self.assertEqual((self.target / "blueprints/automation/example.yaml").read_text(), "1.0.0")
        restored_issue = registry.issues[(DOMAIN, issue_id)]
        self.assertGreater(restored_issue.created, issue.created)
        self.assertEqual(restored_issue.translation_placeholders, {"integration": "Example Extension"})

        self.latest.side_effect = None
        result = await options.async_init(entry.entry_id)
        result = await options.async_configure(result["flow_id"], {"next_step_id": "resume"})
        self.assertEqual(result["reason"], "resumed")
        self.assertEqual(self.hass.states.get(updates).state, "on")

    async def test_release_notes_use_home_assistant_update_api(self):
        entry = await self._configure()
        updates = er.async_get(self.hass).async_get_entity_id("update", DOMAIN, f"repo_{REPOSITORY_ID}")
        admin = await self.hass.auth.async_create_user("Admin", group_ids=[GROUP_ID_ADMIN])
        user = await self.hass.auth.async_create_user("User", group_ids=[GROUP_ID_USER])
        connection = Mock(user=admin)
        message = {"id": 1, "type": "update/release_notes", "entity_id": updates}
        notes = "## Private release\n\n- Keep the existing settings."
        self.latest.return_value = replace(SECOND, notes=notes)
        await entry.runtime_data.async_refresh()

        state = self.hass.states.get(updates)
        self.assertEqual(state.state, "on")
        self.assertIsNone(state.attributes["release_url"])
        self.assertTrue(state.attributes["supported_features"] & UpdateEntityFeature.RELEASE_NOTES)
        self.assertNotIn(notes, repr(state.attributes))
        requests = (self.repository_id.await_count, self.latest.await_count, self.archive.await_count)
        with self.assertRaises(Unauthorized):
            websocket_release_notes(self.hass, Mock(user=user), message)
        websocket_release_notes(self.hass, connection, message)
        await self.hass.async_block_till_done()
        if (MAJOR_VERSION, MINOR_VERSION) >= (2026, 12):
            connection.send_result.assert_called_once_with(1, {"release_notes": notes, "messages": []})
        else:
            connection.send_result.assert_called_once_with(1, notes)
        self.assertEqual(
            (self.repository_id.await_count, self.latest.await_count, self.archive.await_count),
            requests,
        )

        self.latest.return_value = SECOND
        await entry.runtime_data.async_refresh()
        state = self.hass.states.get(updates)
        self.assertEqual(state.state, "on")
        self.assertIsNone(state.attributes["release_url"])
        self.assertEqual(state.attributes["supported_features"], UpdateEntityFeature.INSTALL)

    async def test_confirmation_offers_explicit_replacement_for_existing_files(self):
        installed = read_packages(make_archive(SECOND.version))[TARGET]
        self.target.mkdir()
        (self.target / "manifest.json").write_bytes(installed.files["manifest.json"])
        local_file = self.target / "local.py"
        local_file.write_text("# existing installation")

        result = await self._start_flow()
        self.assertEqual(result.get("step_id"), "confirm_replace", result)
        self.assertEqual(result["data_schema"]({}), {})
        self.assertEqual(
            result["description_placeholders"]["existing"], f"custom_components/{TARGET}"
        )
        self.assertTrue(local_file.exists())
        result = await self.hass.config_entries.flow.async_configure(
            result["flow_id"], {}
        )
        self.assertEqual(result["type"], "create_entry", result)
        self.assertFalse(local_file.exists())
        self.assertEqual((self.target / "blueprints/automation/example.yaml").read_text(), FIRST.version)

    async def test_fresh_confirmation_cannot_replace_directory_added_after_preview(self):
        result = await self._start_flow()
        self.assertEqual(result.get("step_id"), "confirm", result)
        self.target.mkdir()
        local_file = self.target / "local.py"
        local_file.write_text("# appeared after confirmation")

        result = await self.hass.config_entries.flow.async_configure(
            result["flow_id"], {}
        )
        self.assertEqual(result["reason"], "installation_changed")
        self.assertEqual(local_file.read_text(), "# appeared after confirmation")

    async def test_closing_install_confirmation_aborts_before_installing(self):
        result = await self._start_flow()
        self.assertEqual(result.get("step_id"), "confirm", result)
        self.hass.config_entries.flow.async_abort(result["flow_id"])

        self.assertFalse(self.target.exists())
        self.assertEqual(self.hass.config_entries.async_entries(DOMAIN), [])

    async def test_confirmation_refuses_changed_repository_identity(self):
        result = await self._start_flow()
        self.assertEqual(result.get("step_id"), "confirm", result)
        self.repository_id.return_value = REPOSITORY_ID + 1
        result = await self.hass.config_entries.flow.async_configure(
            result["flow_id"], {}
        )
        self.assertEqual(result["reason"], "repository_changed")
        self.assertFalse(self.target.exists())

    async def test_marketplace_takeover_preserves_setup_and_survives_restart(self):
        repository, files, target_entry, device, entity, old_update = (
            await self._marketplace_installation()
        )
        self.latest.return_value = SECOND
        result = await self._start_flow()
        self.assertEqual(result.get("step_id"), "takeover", result)
        self.assertEqual(result["data_schema"]({}), {})
        self.assertEqual(result["description_placeholders"]["version"], FIRST.version)
        self.assertTrue(repository.data.installed)
        self.assertIsNotNone(self.hass.states.get(old_update))
        market_device_id = er.async_get(self.hass).async_get(old_update).device_id
        devices = dr.async_get(self.hass)
        other_market_device = devices.async_get_or_create(
            config_entry_id=self.market_entry.entry_id,
            identifiers={("marketplace", str(REPOSITORY_ID + 1))},
            name="Another Marketplace repository",
        )
        result = await self.hass.config_entries.flow.async_configure(
            result["flow_id"], {}
        )
        managed = result["result"]
        await self.hass.async_block_till_done()
        self.assertIs(managed.state, ConfigEntryState.LOADED, managed.reason)
        self.assertEqual(self.archive.await_count, 1)
        self.assertNotIn((DOMAIN, f"restart_{TARGET}"), ir.async_get(self.hass).issues)
        self.assertIsNone(devices.async_get(market_device_id))
        self.assertEqual(devices.async_get(other_market_device.id), other_market_device)

        await self._stop_home_assistant(self.hass)
        await self._boot_home_assistant()
        current = self.hass.config_entries.async_get_entry(target_entry.entry_id)
        self.assertEqual(dict(current.data), dict(target_entry.data))
        self.assertEqual(dict(current.options), dict(target_entry.options))
        self.assertEqual(dr.async_get(self.hass).async_get(device.id).name, device.name)
        registry = er.async_get(self.hass)
        self.assertEqual(registry.async_get(entity.entity_id).id, entity.id)
        self.assertIsNone(registry.async_get(old_update))
        self.assertIsNone(self.hass.states.get(old_update))
        self.assertIsNone(dr.async_get(self.hass).async_get(market_device_id))
        self.assertIsNone(self.market.repositories.get_by_id(repository.data.id))
        self.assertNotIn(repository.data.id, self.market.common.custom_repositories)
        managed = self.hass.config_entries.async_get_entry(managed.entry_id)
        self.assertIs(managed.state, ConfigEntryState.LOADED, managed.reason)
        self.assertIsNone(managed.runtime_data.data.installed[TARGET].sha)
        self.assertEqual(managed.runtime_data.data.candidate, SECOND)
        self.assertNotIn(CONF_MARKETPLACE_TAKEOVER, managed.data)
        for path, content in files.items():
            self.assertEqual((self.target / path).read_bytes(), content)

        update = registry.async_get_entity_id("update", DOMAIN, f"repo_{REPOSITORY_ID}")
        await self.hass.services.async_call("update", "install", {"entity_id": update}, blocking=True)
        self.assertEqual((self.target / "blueprints/automation/example.yaml").read_text(), SECOND.version)
        self.assertEqual(managed.runtime_data.data.previous[TARGET].version, FIRST.version)
        self.assertEqual(registry.async_get(entity.entity_id).id, entity.id)

    async def test_catalog_repository_stays_listed_after_takeover(self):
        repository, _, _, _, _, update = await self._marketplace_installation(catalog=True)
        result = await self._start_flow()
        self.assertEqual(result.get("step_id"), "takeover", result)
        result = await self.hass.config_entries.flow.async_configure(
            result["flow_id"], {}
        )
        self.assertIs(result["result"].state, ConfigEntryState.LOADED, result["result"].reason)
        self.assertIs(self.market.repositories.get_by_id(repository.data.id), repository)
        self.assertTrue(self.market.repositories.is_default(repository.data.id))
        self.assertFalse(repository.data.installed)
        self.assertIsNone(er.async_get(self.hass).async_get(update))

    async def test_marketplace_write_failure_restores_previous_ownership(self):
        repository, files, target_entry, device, entity, old_update = (
            await self._marketplace_installation()
        )
        result = await self._start_flow()
        self.assertEqual(result.get("step_id"), "takeover", result)
        repository_store = get_storage_for_key(self.hass, "repositories")
        write = type(repository_store)._async_write_data
        fail = True

        async def fail_once(store, data):
            nonlocal fail
            if store is repository_store and fail:
                fail = False
                raise WriteError("Synthetic Marketplace storage failure")
            await write(store, data)

        with patch.object(type(repository_store), "_async_write_data", fail_once):
            result = await self.hass.config_entries.flow.async_configure(
                result["flow_id"], {}
            )
        managed = result["result"]
        self.assertIs(managed.state, ConfigEntryState.SETUP_RETRY, managed.reason)
        self.assertTrue(repository.data.installed)
        self.assertIs(self.market.repositories.get_by_id(repository.data.id), repository)
        saved = await async_load_from_storage(self.hass, "repositories")
        self.assertTrue(saved[repository.data.id]["installed"])
        self.assertIn(repository.data.id, self.market.common.custom_repositories)
        self.assertIsNotNone(er.async_get(self.hass).async_get(old_update))
        self.assertIsNotNone(er.async_get(self.hass).async_get(entity.entity_id))
        self.assertIsNotNone(dr.async_get(self.hass).async_get(device.id))
        self.assertIs(self.hass.config_entries.async_get_entry(target_entry.entry_id), target_entry)
        for path, content in files.items():
            self.assertEqual((self.target / path).read_bytes(), content)

        await self.hass.config_entries.async_reload(managed.entry_id)
        self.assertIs(managed.state, ConfigEntryState.LOADED, managed.reason)
        self.assertIsNone(er.async_get(self.hass).async_get(old_update))

    async def test_restart_completes_handover_interrupted_after_marketplace_save(self):
        repository, _, target_entry, device, entity, old_update = (
            await self._marketplace_installation()
        )
        result = await self._start_flow()
        self.assertEqual(result.get("step_id"), "takeover", result)
        with patch.object(
            takeover, "_remove_marketplace_update",
            side_effect=ManagerError("marketplace_save_failed"),
        ):
            result = await self.hass.config_entries.flow.async_configure(
                result["flow_id"], {}
            )
        managed = result["result"]
        self.assertIs(managed.state, ConfigEntryState.SETUP_RETRY)
        self.assertIn(CONF_MARKETPLACE_TAKEOVER, managed.data)
        self.assertIsNone(self.market.repositories.get_by_id(repository.data.id))
        self.assertIsNotNone(er.async_get(self.hass).async_get(old_update))

        await self._stop_home_assistant(self.hass)
        await self._boot_home_assistant()
        managed = self.hass.config_entries.async_get_entry(managed.entry_id)
        self.assertIs(managed.state, ConfigEntryState.LOADED, managed.reason)
        self.assertNotIn(CONF_MARKETPLACE_TAKEOVER, managed.data)
        self.assertIsNone(er.async_get(self.hass).async_get(old_update))
        self.assertIsNotNone(er.async_get(self.hass).async_get(entity.entity_id))
        self.assertIsNotNone(dr.async_get(self.hass).async_get(device.id))
        self.assertIsNotNone(self.hass.config_entries.async_get_entry(target_entry.entry_id))

    async def test_manual_token_rotation_reloads_same_entry(self):
        entry = await self._configure()
        flow = self.hass.config_entries.flow
        result = await flow.async_init(
            DOMAIN, context={"source": SOURCE_RECONFIGURE, "entry_id": entry.entry_id}
        )
        self.assertEqual(result.get("step_id"), "reconfigure", result)
        self.assertEqual([str(field) for field in result["data_schema"].schema], ["token"])
        new_token = "github_pat_" + "b" * 40
        result = await flow.async_configure(result["flow_id"], {"token": new_token})
        self.assertEqual(result["reason"], "reconfigure_successful")
        self.assertEqual(entry.data["token"], new_token)
        self.assertEqual(self.archive.await_count, 2)

    async def test_setup_reuses_token_from_another_entry(self):
        source = await self._configure()
        flow = self.hass.config_entries.flow
        result = await flow.async_init(DOMAIN, context={"source": SOURCE_USER})
        fields = {
            field["name"]: field
            for field in FlowManagerIndexView(flow)._prepare_result_json(result)["data_schema"]
        }
        select = fields["token_source"]["selector"]["select"]
        self.assertEqual(fields["token_source"]["default"], "new")
        self.assertEqual(select["translation_key"], "token_source")
        self.assertEqual(
            select["options"][1],
            {"label": f"{source.title} ({REPOSITORY})", "value": source.entry_id},
        )
        self.assertEqual(fields["token"]["visible"], {"field": "token_source", "value": "new"})
        self.assertNotIn(TOKEN, repr(fields))

        form = {"repository": "example-owner/second-repository", "token_source": source.entry_id}
        self.repository_id.side_effect = ManagerError("repository_inaccessible")
        result = await flow.async_configure(result["flow_id"], form)
        self.assertEqual(result["errors"]["base"], "repository_inaccessible")
        self.assertEqual(self.hass.config_entries.async_entries(DOMAIN), [source])

        self.repository_id.side_effect = None
        self.repository_id.return_value = REPOSITORY_ID + 1
        self.archive.side_effect = lambda sha: make_archive(
            FIRST.version, domain="example_other_extension"
        )
        result = await flow.async_configure(result["flow_id"], {**form, "token": "ignored"})
        self.assertEqual(result["step_id"], "confirm")
        result = await flow.async_configure(result["flow_id"], {})
        self.assertEqual(result["type"], "create_entry")
        self.assertEqual(result["result"].data["token"], TOKEN)
        self.assertNotIn("token_source", result["result"].data)

    async def test_token_replacement_can_use_another_entry_or_a_new_token(self):
        entry = await self._configure()
        other_token = "github_pat_" + "b" * 40
        other = ConfigEntry(
            version=1, minor_version=1, domain=DOMAIN, title="Other extension",
            data={**entry.data, "repository": "example-owner/other-repository", "token": other_token},
            options={}, source=SOURCE_USER, unique_id="example_other_extension",
            discovery_keys={}, subentries_data=[], disabled_by=ConfigEntryDisabler.USER,
        )
        await self.hass.config_entries.async_add(other)
        flow = self.hass.config_entries.flow
        result = await flow.async_init(
            DOMAIN, context={"source": SOURCE_RECONFIGURE, "entry_id": entry.entry_id}
        )
        fields = FlowManagerIndexView(flow)._prepare_result_json(result)["data_schema"]
        self.assertEqual(
            [option["value"] for option in fields[0]["selector"]["select"]["options"]],
            ["new", other.entry_id],
        )
        result = await flow.async_configure(result["flow_id"], {"token_source": other.entry_id})
        self.assertEqual(result["reason"], "reconfigure_successful")
        self.assertEqual(entry.data["token"], other_token)

        result = await flow.async_init(
            DOMAIN, context={"source": SOURCE_REAUTH, "entry_id": entry.entry_id}, data=entry.data
        )
        self.assertEqual(result["step_id"], "reauth_confirm")
        result = await flow.async_configure(result["flow_id"], {"token_source": "new", "token": TOKEN})
        self.assertEqual(result["reason"], "reauth_successful")
        self.assertEqual(entry.data["token"], TOKEN)
        self.assertEqual(other.data["token"], other_token)

        result = await flow.async_init(
            DOMAIN, context={"source": SOURCE_RECONFIGURE, "entry_id": entry.entry_id}
        )
        await self.hass.config_entries.async_remove(other.entry_id)
        result = await flow.async_configure(result["flow_id"], {"token_source": other.entry_id})
        self.assertEqual(result["errors"]["base"], "token_source_unavailable")
        self.assertEqual([str(field) for field in result["data_schema"].schema], ["token"])
        self.assertEqual(entry.data["token"], TOKEN)

    async def test_automatic_settings_require_stable_polling(self):
        entry = await self._configure()
        self.latest.return_value = SECOND
        options = self.hass.config_entries.options
        result = await options.async_init(entry.entry_id)
        result = await options.async_configure(result["flow_id"], {"next_step_id": "settings"})
        self.assertEqual(result.get("step_id"), "settings", result)
        result = await options.async_configure(
            result["flow_id"], {"interval": "0", "auto_install": True}
        )
        self.assertEqual(result["errors"]["base"], "automatic_requires_stable_polling")
        result = await options.async_configure(
            result["flow_id"], {"interval": "24", "auto_install": True}
        )
        self.assertEqual(result["type"], "create_entry")
        await self.hass.async_block_till_done()
        coordinator = entry.runtime_data
        self.assertEqual(coordinator.data.installed[TARGET].sha, FIRST.sha)
        self.assertEqual(coordinator.data.candidate, SECOND)
        await coordinator.async_refresh()
        self.assertEqual(coordinator.data.installed[TARGET].sha, SECOND.sha)


    def _supervisor(self):
        from io import BytesIO
        import json
        from types import SimpleNamespace
        from app_installer.install import install

        self.hass.config.components.add("hassio")
        helper = SimpleNamespace(
            slug="abc_hippos_app_installer", version_latest="0.1.0", version="0.1.0",
            state="stopped", repository="abc", installed=False, protected=True, stdin=True,
            full_access=False, host_network=False, supervisor_api=False, homeassistant_api=False,
            docker_api=False,
        )
        sources = []
        store_apps = []
        live = []
        source_root = self.config / "local_apps"
        source_root.mkdir()
        staged = SimpleNamespace(slug="local_demo", repository="local")
        api = Mock()
        api.store.info = AsyncMock(return_value=SimpleNamespace(repositories=sources, addons=store_apps))
        api.addons.list = AsyncMock(return_value=live)

        async def add_repository(options):
            sources.append(SimpleNamespace(slug="abc", source=options.repository))
            store_apps.append(helper)

        async def install_app(slug, options=None):
            if slug == helper.slug:
                helper.installed = True
            else:
                self.assertEqual(slug, staged.slug)
                self.assertEqual(helper.state, "stopped")
                staged.version = staged.version_latest
                if not live:
                    live.append(staged)

        async def reload():
            manifest = json.loads((source_root / "demo/config.json").read_bytes())
            staged.version_latest = manifest["version"]
            if staged not in store_apps:
                store_apps.append(staged)

        async def start(slug):
            self.assertEqual(slug, helper.slug)
            helper.state = "started"
            helper.input = BytesIO()

        async def stdin(slug, data):
            self.assertEqual(slug, helper.slug)
            helper.input.write(data + b"\n")
            if data == b".":
                helper.input.seek(0)
                options = api.addons.set_addon_options.call_args.args[1]
                await self.hass.async_add_executor_job(
                    install, source_root, options.config["digest"], helper.input
                )
                helper.state = "stopped"

        api.store.add_repository = AsyncMock(side_effect=add_repository)
        api.store.install_addon = AsyncMock(side_effect=install_app)
        api.store.update_addon = AsyncMock(side_effect=install_app)
        api.store.reload = AsyncMock(side_effect=reload)
        api.store.addon_info = AsyncMock(return_value=staged)
        api.addons.addon_info = AsyncMock(side_effect=lambda slug: helper if slug == helper.slug else staged)
        api.addons.set_addon_options = AsyncMock()
        api.addons.start_addon = AsyncMock(side_effect=start)
        api.addons.write_addon_stdin = AsyncMock(side_effect=stdin)
        self.enterContext(patch(f"custom_components.{DOMAIN}.apps.get_supervisor_client", return_value=api))
        return api, staged, sources

    async def test_app_select_review_install_update_and_rollback(self):
        from test_apps import app_archive

        api, staged, sources = self._supervisor()
        self.archive.side_effect = lambda sha: (app_archive(FIRST.version) if sha == FIRST.sha
                                                else app_archive(SECOND.version, "host_network: true\n"))
        result = await self._start_flow()
        self.assertEqual(result.get("step_id"), "confirm_app", result)
        self.assertEqual(result["description_placeholders"]["permissions"], "{}")
        self.assertFalse(sources)
        flow = self.hass.config_entries.flow
        result = await flow.async_configure(result["flow_id"], {"confirm": True})
        self.assertEqual(result["type"], "create_entry", result)
        entry = result["result"]
        await self.hass.async_block_till_done()
        self.assertIs(entry.state, ConfigEntryState.LOADED)
        self.assertEqual(staged.version, "1.0.0-aaaaaaaaaaaa")
        self.assertFalse(self.target.exists())
        self.latest.return_value = SECOND
        manager = entry.runtime_data
        await manager.async_refresh()
        with self.assertRaisesRegex(ManagerError, "app_permissions"):
            await manager.async_install()
        self.assertEqual(api.addons.start_addon.await_count, 1)
        options = self.hass.config_entries.options
        menu = await options.async_init(entry.entry_id)
        preview = await options.async_configure(menu["flow_id"], {"next_step_id": "review_app"})
        self.assertIn("host_network", preview["description_placeholders"]["permissions"])
        updated = await options.async_configure(preview["flow_id"], {"confirm": True})
        self.assertEqual(updated["reason"], "app_updated")
        self.assertEqual(staged.version, "1.1.0-bbbbbbbbbbbb")
        await manager.async_rollback(manager.data)
        self.assertTrue(manager.data.paused)
        self.assertEqual(staged.version, "1.0.0-aaaaaaaaaaaa")
        self.assertEqual(api.store.add_repository.await_count, 1)
        self.assertEqual(api.addons.start_addon.await_count, 3)
        self.assertEqual(api.addons.set_addon_options.call_args.args[1].config, {"digest": ""})
        self.assertNotIn(TOKEN, repr(api.mock_calls))

    def _mixed_archive(self, sha, access=""):
        version = FIRST.version if sha == FIRST.sha else SECOND.version
        root = "example-owner-example-repository-abcdef0"
        return make_archive(version, (
            (f"{root}/repository.yaml", "name: Example"),
            (f"{root}/demo/config.yaml",
             f"name: Demo\nslug: demo\narch: [amd64]\nversion: '{version}'\n{access}"),
            (f"{root}/demo/Dockerfile", "FROM scratch"),
        ))

    async def _mixed_setup(self, branch=""):
        flow = self.hass.config_entries.flow
        form = await flow.async_init(DOMAIN, context={"source": SOURCE_USER})
        result = await flow.async_configure(
            form["flow_id"], {"repository": REPOSITORY, "token": TOKEN, "branch": branch}
        )
        self.assertEqual(result.get("step_id"), "select", result)
        fields = FlowManagerIndexView(flow)._prepare_result_json(result)["data_schema"]
        self.assertTrue(fields[0]["selector"]["select"]["multiple"])
        chosen = await flow.async_configure(
            result["flow_id"], {"packages": ["app.demo", TARGET]}
        )
        self.assertEqual(chosen.get("step_id"), "confirm_packages", chosen)
        self.assertNotIn(TOKEN, repr(chosen))
        self.assertIn("app.demo", chosen["description_placeholders"]["permissions"])
        self.assertFalse(self.target.exists())
        result = await flow.async_configure(chosen["flow_id"], {"confirm": True})
        self.assertEqual(result.get("type"), "create_entry", result)
        await self.hass.async_block_till_done()
        entry = result["result"]
        self.assertIs(entry.state, ConfigEntryState.LOADED, entry.reason)
        return entry

    def _content_archive(self, *, code="one", image="one", docs="one", version=FIRST.version):
        root = "example-owner-example-repository-abcdef0"
        return make_archive(version, (
            (f"{root}/repository.yaml", "name: Example"),
            (f"{root}/README.md", docs),
            (f"{root}/custom_components/{TARGET}/asset.txt", code),
            (f"{root}/demo/config.yaml",
             f"name: Demo\nslug: demo\narch: [amd64]\nversion: '{FIRST.version}'\n"),
            (f"{root}/demo/Dockerfile", f"FROM scratch\n# {image}"),
        ))

    async def test_branch_content_updates_keep_actual_builds_and_group_rollback(self):
        api, staged, _ = self._supervisor()
        archives = {
            "a": self._content_archive(),
            "b": self._content_archive(code="two"),
            "c": self._content_archive(code="two", docs="two"),
            "d": self._content_archive(code="two", image="two"),
            "e": self._content_archive(code="three", image="three"),
        }
        self.archive.side_effect = lambda sha: archives[sha[0]]
        self.latest.return_value = Revision(FIRST.sha, "main@aaaaaaaaaaaa", False)
        entry = await self._mixed_setup("main")
        entity = er.async_get(self.hass).async_get_entity_id("update", DOMAIN, entry.unique_id)
        asset = self.target / "asset.txt"

        # Upgrade an actual pre-hash entry with the next commit already on the branch.
        legacy = dict(entry.data)
        del legacy["content"]
        self.hass.config_entries.async_update_entry(entry, data=legacy)
        self.latest.return_value = Revision(SECOND.sha, "main@bbbbbbbbbbbb", False)
        await self.hass.config_entries.async_reload(entry.entry_id)
        await self.hass.async_block_till_done()
        self.assertEqual(self.hass.states.get(entity).state, "on")
        await self.hass.services.async_call("update", "install", {"entity_id": entity}, blocking=True)
        self.assertEqual(asset.read_text(), "two")
        inode = asset.stat().st_ino
        self.assertEqual(staged.version, "1.0.0-aaaaaaaaaaaa")
        api.store.update_addon.assert_not_awaited()
        self.assertEqual(api.addons.start_addon.await_count, 1)
        state = self.hass.states.get(entity)
        self.assertEqual(state.state, "off")
        self.assertEqual(state.attributes["installed_version"], "main@bbbbbbbbbbbb")
        self.assertEqual(state.attributes["packages"]["app.demo"], "main@aaaaaaaaaaaa")

        manager = entry.runtime_data
        self.latest.return_value = Revision("c" * 40, "main@cccccccccccc", False)
        await manager.async_refresh()
        self.assertEqual(self.hass.states.get(entity).state, "off")
        self.assertEqual(manager.data.version, "main@cccccccccccc")
        self.assertEqual(set(manager.data.previous), {TARGET})
        count = self.archive.await_count
        await manager.async_refresh()
        self.assertEqual(self.archive.await_count, count)
        api.store.update_addon.assert_not_awaited()

        self.latest.return_value = Revision("d" * 40, "main@dddddddddddd", False)
        await manager.async_refresh()
        await self.hass.services.async_call("update", "install", {"entity_id": entity}, blocking=True)
        self.assertEqual(asset.stat().st_ino, inode)
        self.assertEqual(staged.version, "1.0.0-dddddddddddd")
        self.assertEqual(set(manager.data.previous), {"app.demo"})
        options = self.hass.config_entries.options
        menu = await options.async_init(entry.entry_id)
        rollback = await options.async_configure(menu["flow_id"], {"next_step_id": "rollback"})
        self.assertEqual(rollback["description_placeholders"]["version"], "main@cccccccccccc")
        result = await options.async_configure(rollback["flow_id"], {"confirm": True})
        self.assertEqual(result["reason"], "rolled_back")
        self.assertEqual(asset.stat().st_ino, inode)
        self.assertEqual(staged.version, "1.0.0-aaaaaaaaaaaa")
        self.assertTrue(manager.data.paused)
        self.assertFalse(manager.data.pending)
        self.latest.return_value = Revision("e" * 40, "main@eeeeeeeeeeee", False)
        await manager.async_resume(manager.data)
        await self.hass.services.async_call("update", "install", {"entity_id": entity}, blocking=True)
        self.assertEqual(asset.read_text(), "three")
        self.assertEqual(staged.version, "1.0.0-eeeeeeeeeeee")
        await manager.async_rollback(manager.data)
        self.assertEqual(asset.read_text(), "two")
        self.assertEqual(staged.version, "1.0.0-aaaaaaaaaaaa")
        self.assertFalse(manager.data.pending)

    async def test_stable_integration_update_and_offline_rollback_leave_app_running(self):
        api, staged, _ = self._supervisor()
        self.archive.side_effect = lambda sha: self._content_archive(
            version=FIRST.version if sha == FIRST.sha else SECOND.version
        )
        entry = await self._mixed_setup()
        manager = entry.runtime_data
        self.latest.return_value = SECOND
        await manager.async_refresh()
        await manager.async_install()
        self.assertEqual(manager.data.version, SECOND.version)
        self.assertEqual(manager.data.installed[TARGET].sha, SECOND.sha)
        self.assertEqual(manager.data.installed["app.demo"].sha, FIRST.sha)
        self.archive.side_effect = ManagerError("cannot_connect")
        await manager.async_rollback(manager.data)
        self.assertEqual(manager.data.installed[TARGET].sha, FIRST.sha)
        self.assertTrue(manager.data.paused)
        self.assertFalse(manager.data.pending)
        self.assertEqual(staged.version, "1.0.0-aaaaaaaaaaaa")
        api.store.update_addon.assert_not_awaited()
        self.assertEqual(api.addons.start_addon.await_count, 1)

    async def test_retry_app_only_counts_unchanged_integration_after_reload(self):
        api, staged, _ = self._supervisor()
        self.archive.side_effect = lambda sha: self._content_archive(image=sha)
        self.latest.return_value = Revision(FIRST.sha, "main@aaaaaaaaaaaa", False)
        entry = await self._mixed_setup("main")
        entity = er.async_get(self.hass).async_get_entity_id("update", DOMAIN, entry.unique_id)
        inode = self.target.stat().st_ino
        self.latest.return_value = Revision(SECOND.sha, "main@bbbbbbbbbbbb", False)
        await entry.runtime_data.async_refresh()
        install = api.store.update_addon.side_effect
        api.store.update_addon.side_effect = TimeoutError
        with self.assertRaisesRegex(ManagerError, "app_install_failed"):
            await entry.runtime_data.async_install()
        self.latest.return_value = Revision("c" * 40, "main@cccccccccccc", False)
        await self.hass.config_entries.async_reload(entry.entry_id)
        await self.hass.async_block_till_done()
        self.assertEqual(self.hass.states.get(entity).attributes["installed_version"], "1/2")
        api.store.update_addon.side_effect = install
        await self.hass.services.async_call("update", "install", {"entity_id": entity}, blocking=True)
        self.assertEqual(staged.version, "1.0.0-bbbbbbbbbbbb")
        self.assertEqual(self.target.stat().st_ino, inode)
        self.assertEqual(self.hass.states.get(entity).state, "off")
        self.assertFalse(entry.runtime_data.data.pending)

    async def test_repository_selection_permissions_update_and_rollback(self):
        api, staged, _ = self._supervisor()
        self.archive.side_effect = lambda sha: self._mixed_archive(
            sha, "host_network: true\n" if sha == SECOND.sha else ""
        )
        entry = await self._mixed_setup()
        self.assertEqual(entry.data["packages"], [TARGET, "app.demo"])
        self.assertEqual(staged.version, "1.0.0-aaaaaaaaaaaa")
        registry = er.async_get(self.hass)
        entities = er.async_entries_for_config_entry(registry, entry.entry_id)
        self.assertCountEqual([e.domain for e in entities], ["button", "update"])
        repeat = await self.hass.config_entries.flow.async_init(
            DOMAIN, context={"source": SOURCE_USER}
        )
        duplicate = await self.hass.config_entries.flow.async_configure(
            repeat["flow_id"], {"repository": REPOSITORY, "token_source": entry.entry_id}
        )
        self.assertEqual(duplicate["reason"], "repository_configured")
        self.latest.return_value = SECOND
        manager = entry.runtime_data
        await manager.async_refresh()
        with self.assertRaisesRegex(ManagerError, "app_permissions"):
            await manager.async_install()
        self.assertEqual((self.target / "blueprints/automation/example.yaml").read_text(), FIRST.version)
        self.assertEqual(api.addons.start_addon.await_count, 1)
        options = self.hass.config_entries.options
        menu = await options.async_init(entry.entry_id)
        review = await options.async_configure(menu["flow_id"], {"next_step_id": "review_app"})
        self.assertIn("host_network", review["description_placeholders"]["permissions"])
        result = await options.async_configure(review["flow_id"], {"confirm": True})
        self.assertEqual(result["reason"], "app_updated")
        self.assertEqual(staged.version, "1.1.0-bbbbbbbbbbbb")
        self.assertEqual((self.target / "blueprints/automation/example.yaml").read_text(), SECOND.version)
        menu = await options.async_init(entry.entry_id)
        rollback = await options.async_configure(menu["flow_id"], {"next_step_id": "rollback"})
        result = await options.async_configure(rollback["flow_id"], {"confirm": True})
        self.assertEqual(result["reason"], "rolled_back")
        self.assertTrue(all(item.paused for item in manager.data.installed.values()))
        self.assertEqual(staged.version, "1.0.0-aaaaaaaaaaaa")
        self.assertEqual((self.target / "blueprints/automation/example.yaml").read_text(), FIRST.version)
        self.assertNotIn(TOKEN, repr(api.mock_calls))

    async def test_incomplete_update_pins_commit_across_reload(self):
        api, staged, _ = self._supervisor()
        self.archive.side_effect = self._mixed_archive
        self.latest.return_value = Revision(FIRST.sha, "main@aaaaaaaaaaaa", False)
        entry = await self._mixed_setup("main")
        self.assertEqual(entry.options["branch"], "main")
        manager = entry.runtime_data
        self.latest.return_value = Revision(SECOND.sha, "main@bbbbbbbbbbbb", False)
        await manager.async_refresh()
        install = api.store.update_addon.side_effect
        api.store.update_addon.side_effect = TimeoutError
        with self.assertRaisesRegex(ManagerError, "app_install_failed"):
            await manager.async_install()
        self.assertTrue(manager.data.pending)
        self.assertEqual(staged.version, "1.0.0-aaaaaaaaaaaa")
        wide = self.target / "blueprints/automation/example.yaml"
        self.assertEqual(wide.read_text(), SECOND.version)
        inode = wide.stat().st_ino
        self.latest.return_value = Revision("c" * 40, "main@cccccccccccc", False)
        await self.hass.config_entries.async_reload(entry.entry_id)
        await self.hass.async_block_till_done()
        self.assertEqual(entry.runtime_data.data.candidate.sha, SECOND.sha)
        entity = er.async_get(self.hass).async_get_entity_id("update", DOMAIN, entry.unique_id)
        state = self.hass.states.get(entity)
        self.assertEqual(state.attributes["installed_version"], "1/2")
        self.assertTrue(state.attributes["incomplete"])
        issues = ir.async_get(self.hass)
        self.assertIsNotNone(issues.async_get_issue(DOMAIN, f"incomplete_{entry.entry_id}"))
        api.store.update_addon.side_effect = install
        await self.hass.services.async_call("update", "install", {"entity_id": entity}, blocking=True)
        self.assertEqual(staged.version, "1.1.0-bbbbbbbbbbbb")
        self.assertEqual(wide.stat().st_ino, inode)
        self.assertNotIn("pending", entry.data)
        self.assertIsNone(issues.async_get_issue(DOMAIN, f"incomplete_{entry.entry_id}"))
        self.assertEqual(self.hass.states.get(entity).state, "off")
        self.assertEqual(api.addons.start_addon.await_count, 2)

    async def test_first_install_failure_and_change_selection(self):
        api, staged, _ = self._supervisor()
        self.archive.side_effect = self._mixed_archive
        install = api.store.install_addon.side_effect

        async def fail_build(slug):
            if slug == "local_demo":
                raise TimeoutError
            await install(slug)

        api.store.install_addon.side_effect = fail_build
        entry = await self._mixed_setup()
        self.assertTrue(entry.runtime_data.data.pending)
        api.store.install_addon.side_effect = install
        options = self.hass.config_entries.options
        menu = await options.async_init(entry.entry_id)
        review = await options.async_configure(menu["flow_id"], {"next_step_id": "review_app"})
        retry = await options.async_configure(review["flow_id"], {"confirm": True})
        self.assertEqual(retry["reason"], "app_updated")
        self.assertEqual(staged.version, "1.0.0-aaaaaaaaaaaa")
        for selected in ([TARGET], [TARGET, "app.demo"]):
            menu = await options.async_init(entry.entry_id)
            packages = await options.async_configure(menu["flow_id"], {"next_step_id": "packages"})
            preview = await options.async_configure(packages["flow_id"], {"packages": selected})
            result = await options.async_configure(preview["flow_id"], {"confirm": True})
            self.assertEqual(result["reason"], "packages_changed")
            await self.hass.async_block_till_done()
            self.assertEqual(entry.data["packages"], selected)
            self.assertEqual(list(entry.runtime_data.data.installed), selected)
            self.assertEqual(staged.version, "1.0.0-aaaaaaaaaaaa")
            self.assertEqual(api.addons.start_addon.await_count, 1)

    async def test_legacy_merge_keeps_first_entities_and_existing_installations(self):
        api, staged, _ = self._supervisor()
        self.archive.side_effect = self._mixed_archive
        installed = await self._mixed_setup()
        await self.hass.config_entries.async_remove(installed.entry_id)
        entries = []
        for domain in ("app.demo", TARGET):
            entry = ConfigEntry(
                version=1, minor_version=1, domain=DOMAIN, title=domain,
                data={"repository_id": REPOSITORY_ID, "repository": REPOSITORY,
                      "integration": domain, "token": TOKEN},
                options={"branch": "main" if not entries else ""},
                source=SOURCE_USER, unique_id=domain, discovery_keys={}, subentries_data=[],
            )
            await self.hass.config_entries.async_add(entry)
            entries.append(entry)
        await self.hass.async_block_till_done()
        keep, remove = entries
        self.assertEqual(keep.version, 2)
        registry = er.async_get(self.hass)
        before = {e.id: e.entity_id for e in er.async_entries_for_config_entry(registry, keep.entry_id)}
        self.assertEqual(len(before), 2)
        options = self.hass.config_entries.options
        menu = await options.async_init(keep.entry_id)
        merge = await options.async_configure(menu["flow_id"], {"next_step_id": "merge"})
        self.assertNotIn(TOKEN, repr(merge))
        self.assertEqual(merge["description_placeholders"]["branch"], "main")
        self.assertEqual(len(self.hass.config_entries.async_entries(DOMAIN)), 2)
        result = await options.async_configure(merge["flow_id"], {"confirm": True})
        self.assertEqual(result["reason"], "merged")
        await self.hass.async_block_till_done()
        self.assertEqual(self.hass.config_entries.async_entries(DOMAIN), [keep])
        self.assertEqual(keep.data["packages"], ["app.demo", TARGET])
        self.assertEqual(keep.options["branch"], "main")
        self.assertEqual({e.id: e.entity_id for e in er.async_entries_for_config_entry(
            registry, keep.entry_id)}, before)
        self.assertFalse(er.async_entries_for_config_entry(registry, remove.entry_id))
        self.assertEqual(staged.version, "1.0.0-aaaaaaaaaaaa")
        self.assertEqual(api.addons.start_addon.await_count, 1)

    async def test_preflight_refuses_missing_package_and_foreign_app_before_first_write(self):
        api, staged, _ = self._supervisor()
        self.archive.side_effect = self._mixed_archive
        entry = await self._mixed_setup()
        original = (self.target / "__init__.py").stat().st_ino
        self.latest.return_value = SECOND
        await entry.runtime_data.async_refresh()
        self.archive.side_effect = lambda sha: make_archive(SECOND.version)
        with self.assertRaisesRegex(ManagerError, "integration_missing"):
            await entry.runtime_data.async_install()
        self.archive.side_effect = self._mixed_archive
        staged.repository = "foreign"
        with self.assertRaisesRegex(ManagerError, "installation_changed"):
            await entry.runtime_data.async_install()
        self.assertEqual((self.target / "__init__.py").stat().st_ino, original)
        self.assertEqual(api.addons.start_addon.await_count, 1)
        self.assertNotIn("pending", entry.data)

    async def test_select_one_then_add_app_at_existing_commit(self):
        api, staged, _ = self._supervisor()
        self.archive.side_effect = self._mixed_archive
        flow = self.hass.config_entries.flow
        select = await self._start_flow()
        result = await flow.async_configure(select["flow_id"], {"packages": [TARGET]})
        self.assertEqual(result["step_id"], "confirm")
        result = await flow.async_configure(result["flow_id"], {})
        entry = result["result"]
        await self.hass.async_block_till_done()
        self.assertFalse(api.addons.start_addon.called)
        original = (self.target / "__init__.py").stat().st_ino
        options = self.hass.config_entries.options
        menu = await options.async_init(entry.entry_id)
        packages = await options.async_configure(menu["flow_id"], {"next_step_id": "packages"})
        fields = FlowManagerIndexView(options)._prepare_result_json(packages)["data_schema"]
        self.assertEqual(fields[0]["default"], [TARGET])
        preview = await options.async_configure(
            packages["flow_id"], {"packages": [TARGET, "app.demo"]}
        )
        self.assertNotIn(TOKEN, repr(preview))
        self.assertFalse(api.addons.start_addon.called)
        outcome = await options.async_configure(preview["flow_id"], {"confirm": True})
        self.assertEqual(outcome["reason"], "packages_changed")
        await self.hass.async_block_till_done()
        self.assertEqual(entry.data["packages"], [TARGET, "app.demo"])
        self.assertEqual(staged.version, "1.0.0-aaaaaaaaaaaa")
        self.assertEqual((self.target / "__init__.py").stat().st_ino, original)
        self.assertEqual(len(self.hass.config_entries.async_entries(DOMAIN)), 1)
        self.assertFalse(entry.runtime_data.data.previous)
