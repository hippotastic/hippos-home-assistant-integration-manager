# Hippo's Home Assistant Integration Manager

Allows installing Home Assistant integrations from private GitHub repositories using repository-scoped read-only credentials. Each repository has one entry for the selected integrations and local apps. Their shared update appears in the standard Home Assistant update view.

## Install the manager

Requires Home Assistant 2026.11 or later. Open **Settings → Marketplace → Add from link**, add `hippotastic/hippos-home-assistant-integration-manager` as an integration, and install it. The Marketplace can update the manager from the same link.

## Add a repository

1. If you need a new token, create a [fine-grained GitHub token](https://docs.github.com/en/authentication/keeping-your-account-and-data-secure/managing-your-personal-access-tokens) for the selected repository with **Contents: Read-only**. Give each Home Assistant installation its own token so you can revoke access independently.
2. In **Settings → Devices & services → Add integration**, choose **Hippo's Integration Manager** and enter the repository. Enter a new token or select another Manager entry whose token can access that repository. Leave **Development branch** empty to use the default release mode.
3. If the repository contains multiple packages, select one or more. Check the commit and any requested app permissions before confirming. For an existing Marketplace integration, select it separately to [take over from Marketplace](#take-over-an-existing-installation), then add other packages in the entry's options.
4. For a first install with a setup dialog, return to **Add integration** and set it up. If Home Assistant needs a restart, the manager shows a repair under **Settings → System → Repairs**.

### Manage packages together

Open **Configure → Packages** to change the selection. Adding packages applies the reviewed revision to the selection, skipping packages whose installed contents already match. Removing a package from the selection leaves it installed and stops managing its updates. Keep at least one package, or remove the manager entry to stop tracking the repository.

If a previous release created several entries for the same repository, open **Configure → Merge entries** on the one to keep. Check the token source, branch and update preferences before confirming. This retains that entry's check button and update entity and removes the other manager entries and their entities. Check any automations that use them first. Installed apps, integrations and their own configuration entries stay in place.

### Version source

- **Stable releases (default).** For installation and update checks, the manager uses the latest stable release published on GitHub. It downloads the source at that release's tag. The repository needs a published stable release with a tag such as `v1.2.3` and a matching manifest version.
- **Development branch (opt-in).** Enter a branch such as `main` to track its latest commit. The update entity includes the commit in the displayed version, so new commits can be offered even when the manifest version stays the same.

The manager installs the selected `custom_components/<domain>/` tree. A repository with `__init__.py` and `manifest.json` at its root is also supported. Packages that need a newer HA version or a Marketplace `persistent_directory` are blocked before installation.

## Update and roll back

Each repository has one check button, one update entity and one version source. All selected packages and app permissions are checked before the first write. If an app requests changed access, use **Configure → Review update and app access** to inspect and approve the exact revision.

The manager compares a SHA-256 hash of each package's relative paths and file contents. An integration-only update leaves an unchanged app running. Changes outside the selected package directories, such as a repository README, advance the checked revision without offering an update. Files inside a package, including version changes, count toward its hash. The update entity shows the common repository revision and lists the actual installed builds under `packages`.

For installations made before content tracking, the manager retrieves the original pinned commits to establish the hashes. If the original source is unavailable or the installation has no known commit, the manager cannot assume it is unchanged.

Home Assistant applies each installation separately. After a partial failure the update entity shows progress such as `1/2` and lists the installed package versions in its attributes. Retry the update to finish the original commit, even if the development branch has advanced. A pending app installation may require another permission review. A shared rollback restores only the packages that changed. It requires a matching retained copy for each of those packages.

The manager checks daily by default. Use **Check for updates** on the config entry for an immediate check. Install an offered revision in Home Assistant's update view. When a restart is needed to load the new code, open the repair and select **Restart**.

Home Assistant admins can read the GitHub release notes directly in the update dialog with their Home Assistant login. In development branch mode, the dialog shows the commit message instead.

Use the config entry's options to change the check interval, select a development branch, or enable automatic installation of stable releases. The first check after startup, options changes, or resuming updates only reports the available version.

To rotate a GitHub token, choose **Reconfigure** from the config entry menu. Home Assistant also offers reauthentication if GitHub rejects the existing token. In both dialogs you can enter a new token or copy one from another Manager entry. Each entry stores its own copy, so rotating a token in one entry affects only that entry.

Once two managed versions have been installed, the options menu can restore the previous one from disk. A rollback pauses update checks until you resume them. The manager retains one previous installation. Removing the manager's config entry leaves the managed integration files and the retained copy on disk.

## Take over an existing installation

If the integration is installed through the Marketplace, choose **Take over from Marketplace** during setup. The manager keeps the installed version, existing Home Assistant settings, devices, and entity IDs. The takeover itself needs no restart. Future updates come from the GitHub repository you entered.

The manager replaces the Marketplace update entity with its own. A repository added by link disappears from the local Marketplace list. Catalog entries remain available in the catalog as uninstalled. To continue an existing automation for installing updates, select the manager's new update entity.

The confirmation dialog can also replace a manually installed integration with a GitHub revision for the same domain, preserving the integration's HA config entries.

## Credentials and trusted releases

The token stays in the Home Assistant config entry. Protect the configuration directory and its backups. The manager sends the token to `api.github.com` and uses GitHub's short-lived URL for the archive download. The archive is bounded and checked before any integration files are replaced.

Custom integrations run with Home Assistant's privileges. Only install releases from maintainers you trust. GitHub [immutable releases](https://docs.github.com/en/code-security/concepts/supply-chain-security/immutable-releases) can lock published tags to their commits. A fine-grained token limits GitHub access to the selected repository when you configure it with the permissions above.

See [CONTRIBUTING.md](CONTRIBUTING.md) for validation and the release workflow.

## Manage a private Supervisor app

Use the same repository and token dialog on Home Assistant OS. A repository with a root `repository.yaml` or `repository.json` can contain one or more app folders. Each needs a Supervisor configuration, a three-part version and a Dockerfile or an image. Select the app and any accompanying integrations. Review the commit, requested access and app settings before confirming. Configure the installed app under Settings → Apps before starting it.

On the first transfer, the manager adds this public repository to the Supervisor store and installs Hippo's App Installer. It sends a one-time digest to the stopped helper via Supervisor options and the selected files via standard input. The helper exits after one request. It has write access to **all local app sources** while running. Keep protection mode enabled. It has no listening service, HA configuration mount, Docker socket or GitHub token. The installation refuses to take over existing local directories.

The Supervisor builds or pulls the target app. The manager adds a commit suffix to its local version to distinguish development revisions. The manager checks GitHub and offers new versions through its update entity. Changed access requires an explicit review under the manager entry's options, including when automatic updates are enabled. App updates request an app backup. Rolling back app code needs the previous commit to remain downloadable. It does not roll back app data or configuration. Keep backups of your installation.

Review the repository itself, including its Dockerfile, image sources and dependencies. Installing or automatically updating an app trusts its maintainers to supply executable code. A permission comparison cannot establish that the code is safe. Changes to trusted code can affect any resource that code can already access. Never put secrets into repository URLs, default options or source files.
