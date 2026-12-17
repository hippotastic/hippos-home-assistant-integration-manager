# hippos-home-assistant-integration-manager

## 0.3.1

### Patch Changes

- 297970c: Compare package contents across commits. Keep unchanged apps running during integration updates, skip updates outside selected packages, and preserve the original builds for retries and rollback.

## 0.3.0

### Minor Changes

- 1d349dd: Select multiple integrations and local apps from a repository and manage them with one update entity. Merge older entries from Configure, review access before installing a shared revision and retry incomplete updates at the original commit.

## 0.2.1

### Patch Changes

- 71e1e1d: Show the manager's icon in the app list and on the App Installer page. Explain when the installer runs and why it normally stays stopped.

## 0.2.0

### Minor Changes

- e90e932: Install local Supervisor apps from private GitHub repositories with explicit permission review. The manager starts a one-shot installer for each approved transfer. Existing integrations retain their current installation and update behavior.

## 0.1.8

### Patch Changes

- 3632bff: Add a Restart button to repairs that require a Home Assistant restart. Replace an older restart notice when a different version has been installed so the displayed time reflects that installation.

## 0.1.7

### Patch Changes

- 8151db8: Show the integration's display name in Home Assistant restart notices.

## 0.1.6

### Patch Changes

- 6f0d86b: Show the replacement warning for existing integration files and confirm installation or migration directly with the action button.
- 6f0d86b: Choose a GitHub token from another Manager entry or enter a new one during setup and token replacement.

## 0.1.5

### Patch Changes

- 0789db4: Make newly installed integrations with a setup dialog available immediately after installation. Show a restart repair when Home Assistant cannot load the new integration in the current session.

## 0.1.4

### Patch Changes

- 73804bb: Show release notes and development commit messages directly in the Home Assistant update dialog.

## 0.1.3

### Patch Changes

- cf5148c: Shorten the display name in Home Assistant and the Marketplace to Hippo's Integration Manager.

## 0.1.2

### Patch Changes

- 1c599fc: Use the current Home Assistant device removal API when taking over a Marketplace integration.

## 0.1.1

### Patch Changes

- Add an integration icon based on the Toolbox mascot.

## 0.1.0

- Install custom integrations from GitHub and offer updates through Home Assistant.
- Take over Marketplace installations while keeping their installed version and Home Assistant setup.
- Support stable releases, development branches, and local rollback.
