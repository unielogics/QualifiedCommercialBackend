# Initial funding and resale listings

Actual loan funding retires the matching original marketplace raise as
**Funded**. It does not reset that offer to Draft or change its subscriptions,
participations, first-sale date, publication snapshot or offering documents.
An unpublished draft remains private after retirement.

The funding confirmation, executed stage-two attestation and funded-loan
closing paths use the same reconciliation service inside their existing
transaction. Replays are idempotent. Exact term kind, term-sheet identity and
version match the original published financing; another loan on the same
borrower file is not sufficient evidence.

Manual funding without an exact financing link places preexisting uncertain
offers into **Funding review required**. These offers are excluded from the
investor marketplace and cannot accept new subscriptions or publication. Staff
can review the actual funding evidence and use **Mark funded**, with a required
reason recorded in the history. An exact subsequent closing can also resolve
the linkage. Existing signed subscriptions can still settle; a partial investor
payment or a fully reserved allocation does not establish actual loan funding.

## Earlier listings

Use **Marketplace listings > Sync funding status** to reconcile listings funded
before these hooks existed. This super-admin action updates proven matches and
reports uncertain offers requiring review. It never publishes an offer or
creates an investor assignment. The subscription, signature and publication
paths also check authoritative funding under the same profile/listing locks.

## Resale

Open the exact funded loan and use **Actions > List for sale**. This creates or
opens its separate **Resale** draft, linked by `servicing_facility_id` and the
frozen term reference. Review the participation amount, minimum investment,
investor distribution cadence, PPM and offering documents before publication.

The original loan terms, recorded security and source file remain fixed. A
resale PPM uses those funded terms and the current reviewed sale allocation;
it does not use the application's next financing proposal. Ordinary file
refresh, AI redrafting from the current proposal and package replacement are
blocked for resale. New documents can still be uploaded and reviewed in the
offering workspace. Existing investor-to-investor participation transfers
continue to use the separate secondary-transfer workflow.

No schema migration or automatic relisting is required.
