# Translation reliability candidate

R2 draft from PR 27 at 5d1e31c38a7183539e93d9b137fc432400a22a0b.
Owner scope covers translation validation, guidance, spend controls and the two deployment regressions.
This record is builder evidence. Live service identity and network reachability require independent local checks.

## Operation

Select the entire novel, set both limits, estimate and review the exclusions.
The web form requests rolling reservations. A chapter exceeding either absolute limit is excluded.
A job lock serializes claims. An unresolved submission holds its full reservation.
An accounted response releases unused capacity. A restart retains the queue and requires explicit owner Run translation.
Never relaunch an ambiguous chapter without reconciling usage. Review proposed English before activation.
Missing preferred spellings are review hints. Resolve conflicting notes in the preview.
The selector leaves glossary and style records intact. Live pricing and per-account model access need confirmation before spending.

## Install and recover

Use the existing private-owner build and launcher after exact revision qualification.
Verify the supplied manifest, image configuration, source, tree and frontend. Retain the incumbent.
With the reviewed database environment, run `python tools/prepare_translation_queue.py --reading-progress`.
Exit 2 indicates a missing column. Rehearse on a restored copy and obtain database approval before
adding `--apply`. Check again. The additive column can remain on binary rollback.

The direct launcher checks the existing dedicated iagt-egress bridge when a provider key is mounted.
For Compose, layer compose.translation-egress.yaml after the site and private-owner overlays on the translation service.
Verify the resolved database network is retained and the existing egress policy permits only intended destinations.
Check DNS and TLS for api.openai.com on the isolated candidate without sending a provider request.
Do not publish ports. Keep translation autostart disabled. Confirm backup, isolated restore and rollback receipts.
Use the sealed launcher Deploy and Rollback decisions separately. On failed health, retain the database and
restore the approved prior application and private route. See ops/iagt-local-deploy/VERIFIED-RELEASE.md.
