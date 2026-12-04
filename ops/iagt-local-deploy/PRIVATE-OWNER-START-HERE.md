# IAGT private-owner release

This candidate uses Tailscale Serve for website identity. Connect the PC or iPhone to the approved tailnet identity and open the existing private HTTPS address. Use **Administrator mode** in the account or profile menu, or **Enable administrator mode** on the Admin page. Turning it off revokes that session. Normal mode remains attached to the same stored account as administrator mode. Existing editions, translations, reading state and profiles stay in PostgreSQL.

This release is for disposable staging and independent review first. The real VM, Tailscale version, owner login and UUID mapping, recovery points, and device acceptance still require local evidence. No live Tailscale change or production migration was authorized for creation of this package.

## Verify and prepare on Windows

Use PowerShell 7.2+, the existing trusted Windows OpenSSH identity and the pinned SSH host key. Keep host plans and evidence in the existing protected operator directory. Do not enter your account UUID, Tailscale login, DB URL or credentials into this ZIP, GitHub or chat.

    pwsh -NoProfile -File .\Invoke-IagtPrivateOwner.ps1 -Action VerifyBundle
    pwsh -NoProfile -File .\Invoke-IagtPrivateOwner.ps1 -Action Preflight

Preflight with no plan reads instance metadata and the current systemd tailscaled PID/start time. Confirm the intended database, rollback and previous Serve route from the existing private inventory. Optionally use -Action LoadImage to validate/import the bundled Linux image into local Windows Docker Desktop, then transfer that exact image to your isolated Linux staging environment using the established image-transfer procedure.

In the validated restored PostgreSQL 18 copy, identify your existing IAGT UUID by comparing known bookmarks, reading progress, and preferences. Privately match the exact login emitted by the approved Tailscale Serve instance to that UUID. The only allowlist format is a protected JSON object with these two keys. Values below are deliberately synthetic.

    {"login":"owner@example.invalid","user_id":"11111111-1111-4111-8111-111111111111"}

The app can read this file through a read-only bind. Use a protected Ubuntu file readable by UID/GID 10000 (for example, root:10000 and mode 0640), with a privately recorded SHA-256. The existing protected DB URL file needs corresponding app read access. Do not automatically change the permissions of existing credentials. The app refuses to start unless the single account already exists and is enabled. Imports, enrollment, credential copying or UUID rewriting are outside this cutover.

## Rehearse ingress on isolated Linux

Use the pinned Ubuntu/Docker Compose plan and an isolated restored copy, an independently witnessed Tailscale Serve HTTPS route, and no Funnel. Use Compose 2.24.4+ for the overlay. Confirm the installed Serve version can proxy to a Unix socket. The package does not configure Serve. Obtain separate approval for the site routing step, then use the installed Tailscale CLI and the exact site-approved HTTPS port and path. The candidate upstream is unix:/run/iagt-owner/app.sock. Preserve the prior Serve configuration privately so it can be restored without enabling Funnel. Do not use a forwarding Caddy or LAN TCP listener for this application. Tailscale Serve 1.104.7 sends `Host: localhost` to the Unix backend, sets `X-Forwarded-Host` to the external authority including any nondefault port, and strips inbound identity headers. The site plan must prove those conditions on the installed version.

The owner app serves the private socket only. The approved Ubuntu plan uses an app-owned 0700 /run/iagt-owner directory (UID/GID 10000), a 0600 socket, read-only application root, dropped capabilities, no added privileges and no published Docker ports. The non-root container needs the host PID namespace to compare kernel peer credentials to the observed tailscaled PID, UID, and process start time. A different process, including another local proxy with socket access, fails the kernel check. A tailscaled restart fails closed and requires refreshing the reviewed PID/start information and recreating the app. Host root and Docker administration remain trusted. Use a protected local override only after reviewing its exact material effects. If Serve cannot connect directly to the protected Unix socket or the profile mapping is uncertain, stop.

Check both observed routes before cutover:

- Same authorized tailnet login loads the Reader; a different tailnet user, no login, tagged device, LAN connection, alternate proxy, and public route cannot reach the owner app. Use only owner-approved test clients. Verify that unrelated services remain untouched.
- Before elevation, Admin, Reference and translation routes are denied. One tap enables administrator mode; one tap exits it. Check the stable UUID, bookmarks, progress, theme and existing translations after toggle and reload.
- Private mode requires an online Tailnet connection. Prior browser location, bookmark and preference keys are retained. The app stops serving a cached private library and retires its previous app-shell worker. Close old tabs on shared devices before cutover. Use a clean Safari or Windows profile for the first privacy acceptance.
- Test the bundled Companion on Windows with **Enable Admin via Tailscale** and a denied protected request after signing out. Keep manual bearer and password options for approved compatibility deployments.
- Test Windows Chromium and a physical iPhone on the exact HTTPS route. On the iPhone, check portrait/landscape, reading layout, touch targets, themes, progress and Reference authorization. Desktop emulation is not physical iPhone acceptance.
- Existing translation cost estimates and budgets, manual execution and edition approval remain required. Do not run a paid or destructive action during acceptance.

## Back up, approve, cut over

Reuse the existing [pinned Homelab backup checkout](https://github.com/luciano20081972-ctrl/homelab-ops/tree/05caf716f8e87289a8929094767bcc87ed8454f3). The launcher delegates to its existing scoped dry run and separately approved encrypted backup. Keep the pre-cutover image and configuration, current data and external covers, and any active sync storage. Verify account/content checksums and restoration in isolation before proceeding.

    .\Invoke-IagtPrivateOwner.ps1 -Action BackupPlan @BackupArgs
    .\Invoke-IagtPrivateOwner.ps1 -Action Backup @BackupArgs -ApprovedBackupScopeSha256 $ApprovedBackupScope
    .\Invoke-IagtPrivateOwner.ps1 -Action Preflight -SshTarget $Target -Plan $Plan

The package includes the exact approved release identity and a private-plan template. Point the deploy Compose list at the observed base plus compose.private-owner.yaml. The rollback files are the prior reviewed Compose stack. Record the exact previous image and upstream. Use only the witnessed app or warm service. The read-only preflight verifies the previous instance, PostgreSQL 18 authority, mapping hash and existing UUID, root tailscaled process, allowed prior or new HTTPS route shape, origin, scoped image, and resolved Compose digest. It stops if another app/warm instance is still active. Prepare the private socket directory and site-specific mounts only within separate explicit owner approval. A local preparation using one app port can be staged before the short approved Serve switch.

Use independent acceptance and a separately approved action/plan SHA. Bind backup, restore, ingress and image evidence to the release and owner mapping. Backup configuration and receipt fields are documented in OPERATOR-RECEIPTS.md. Once the real approved HTTPS upstream points to the owner socket, the launcher can apply only the reviewed service.

    .\Invoke-IagtPrivateOwner.ps1 -Action Deploy -SshTarget $Target -Plan $Plan -ReceiptDirectory $Receipts -ApprovedAction Deploy -ApprovedPlanSha256 $ApprovedDeployPlan

Afterward, verify served commit, build, database and unelevated denials through the private URL. Record actual PC/iPhone owner/administrator checks and confirm preservation of real data without including contents in shared evidence.

## Rollback

Stop if ingress, health, identity, content or backup checks disagree. Preserve evidence and recover only under the approved rollback scope. Restore the exact prior private Serve configuration by the authorized operator before the rollback command. The launcher checks the previous route and requires same-database compatibility with the preserved rollback image. It never restores a live database or enables Funnel.

    .\Invoke-IagtPrivateOwner.ps1 -Action Rollback -SshTarget $Target -Plan $Plan -ReceiptDirectory $Receipts -ApprovedAction Rollback -ApprovedPlanSha256 $ApprovedRollbackPlan

Supabase and native password authentication code remain available in their explicit compatibility modes. Owner mode ignores legacy accounts' browser credentials and issues only its own short, server-revocable elevation. Rollback may require the prior authentication dependency. Do not rewrite account identity or overwrite current app data with a stale copy. If the previous database or app image cannot safely resume, use the separately rehearsed protected recovery procedure.

Sources for the routing contract are Tailscale's [Serve documentation](https://tailscale.com/kb/1312/serve) and its [Serve request implementation](https://github.com/tailscale/tailscale/blob/main/ipn/ipnlocal/serve.go).
