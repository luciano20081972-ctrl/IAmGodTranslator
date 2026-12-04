# IAGT Desktop Companion Windows update

Use Windows x64 with standard CPython 3.12 and its Tk support. This distribution bundles the 13 hash-pinned Python wheels. Install Playwright Chromium with `-InstallChromium` if a workflow uses the Playwright provider. The English Wikisource downloader uses Direct HTTP and can run with the offline wheel setup.

Close the existing Companion. Extract into a new versioned folder outside `%LOCALAPPDATA%\GodTranslatorDesktop` and keep the prior program folder for rollback. This launcher creates `.venv` beside the new program files. Existing downloads, configured download paths, jobs, uploads, connection profiles and settings stay in the shared local application-data folder. Use one Companion version at a time.

Compare the ZIP's SHA-256 with the published release evidence before extracting. Run PowerShell from the extracted folder.

```powershell
powershell -NoProfile -File .\Start-IagtDesktop.ps1 -VerifyOnly
powershell -NoProfile -File .\Start-IagtDesktop.ps1
```

For first-time installation without opening the UI, use `-InstallOnly`. To provision Chromium during setup, add `-InstallChromium`. If your organization blocks unsigned local scripts, use its approved script-execution process. This is a source distribution with a SHA-256 manifest and pinned dependencies. Authenticode signing is outside the current qualification.

## Accept on the physical Windows device

1. Confirm existing jobs, downloads and settings are visible after the update. Connect to your tailnet and save the known disposable owner-mode HTTPS staging URL, including `:8444`, in **Sync**. Compare the exact release and frontend identities with the staging manifest. Health should succeed and protected Sync should ask for authentication.
2. Choose **Enable Admin via Tailscale**, then Authenticate. Expect administrator access without a password prompt. Use only a synthetic staging novel for imports.
3. In **New / Update Novel**, select an authorized English Wikisource work or use the approved disposable fixture. Discover and download three chapters to a new scratch output folder. Repeat acquisition and check that existing verified files are skipped. Use **Send to GodTranslator** for that job.
4. Review the preview and the displayed target website before choosing **Execute Import**. Use a synthetic staging destination with one existing English chapter. Expect the existing edition to be preserved and only the two missing chapters to be added. Reimport the same pack and expect zero new chapters.
5. Change the saved destination after preview and confirm execution is blocked. Restore the correct destination. Sign out and confirm protected Sync or import fails. Check the Reader on the actual staging site.
6. Record Windows and Python versions, package digest, source commit, staging commit and build, preview and import counts, and sign-out result. Keep account details and content private.

To roll back, close the update and launch the previous program folder. Use the same local-data directory. No format migration is included in this update.
