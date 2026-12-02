# Investor loan access

Investors use their existing Capital Partners account and the **My loans** tab.
The same marketplace approval and waiting-period gate applies. A loan appears
only after a super admin assigns the member to that exact funded facility.
Operator preview does not open investor loan records; staff use the existing
loan-servicing workspace to review them.

## Assignments

In the staff loan workspace, a super admin opens **Investor access**, searches
existing marketplace members, and assigns one or more investors. An investor
may have several loans. Pending members may be assigned in advance but cannot
read the loan until their membership clears. Suspended members cannot receive
new grants and cannot use existing grants.

Access is keyed by `CoverageClosing.id`, not the legacy origination loan ID,
borrower, marketplace listing, subscription, or participation. Refinances and
replacement facilities need separate grants. Removing a grant preserves the
servicing ledger and its audit history.

## Documents

The staff **Investor documents** tab shows the document set shared with every
investor assigned to the loan. Super admins can link existing files from the
attached bucket or upload a new document from this tab. New loan uploads are
linked automatically after validation and completion. Generic borrower-bucket
uploads stay private until explicitly linked to a loan.

A bucket may be shared by several loans. A document may be explicitly linked
to more than one loan without duplicating its storage. Unlinking does not
delete the original file; a replacement file requires a separate association.
Existing accepted terms, filed contracts, and receipts are available only
through their exact funded-facility/version relationships. Profile-wide
contracts and documents do not gain access through a shared borrower identity.

Every list and download request checks current membership, loan assignment,
and document association. Bucket previews/downloads use the existing storage
version and a signed URL lasting 60 seconds. Removing access prevents new URLs;
an already issued URL remains usable until it expires. Recorded agreements and
receipts retain their existing exact-copy evidence handling.

## Financial display

The investor view shows the whole borrower's loan ledger: balances, schedule,
payment activity, credits, and recorded charges. Cash collected and noncash
credits are separate. Unknown balances remain unavailable, and pending,
returned, and refunded transfers retain their recorded states. Viewing access
does not create a financial ownership allocation or change the existing
participation portfolio.

## Investor loan reports

The staff loan header includes **Actions > Print report** for super admins and
loan executives. **List for sale** is in the same menu; the close control stays
separate. Assigned, cleared investors can also use **Download report** in
their loan view. Both actions generate the same investor-safe PDF, with no
change to the financial ledger. Generated reports are audited.

Leave the activity dates blank for the full recorded history, or choose
independent inclusive start/end dates for a reporting period. Dates use
America/New_York and cannot be future-dated. Balances, loan status and
installment states remain current at report generation; selecting an earlier
period does not reconstruct historical balances.

The PDF includes current principal/status, next and past-due payments,
current totals, payment activity, noncash credits, refunds by completion date,
late-fee assessments/waivers, recorded charge terms, financial observations,
and the complete repayment schedule. Cash credited is already net of completed
refunds. Refund-date activity is separate and must not be deducted again.
Unknown principal or missing schedules remain unavailable rather than zero.
No investor distributions are inferred from borrower payments.
The report embeds the existing Qualified Commercial logo on the opening page
and repeats a smaller logo in subsequent page headers. The logo assets are
packaged locally with the backend, so generation does not fetch external media.

The download routes are:

- `GET /api/v1/servicing/loans/{id}/investor-report.pdf` for authorized staff.
- `GET /api/v1/capital/loans/{id}/report.pdf` for assigned, cleared investors.

Both accept optional `from_date` and `to_date` query parameters and return a
private, noncached PDF attachment. Investor downloads recheck the same
membership and exact-loan assignment rules as the loan view. The resulting
file can be shared manually; the feature does not create public access links.
Install the locked backend dependencies, including ReportLab, when releasing.

## Rollout

Deploy the additive backend migration and routes before the dashboard and
Capital Partners portal. The new association tables start empty; there is no
automatic assignment or inferred release of shared-bucket files. Validate two
separate investor accounts against two loans sharing a borrower bucket before
assigning live access. Existing marketplace offering-document releases keep
their existing rules.

The release migration is `0305_investor_loan_access`, following the deployed
`0304_collection_delivery` head. It creates `cp_loan_access` and `cp_loan_files`
without backfilling access or altering servicing balances.

Apply migrations with the repository's normal `alembic upgrade head` deployment
step. If the feature must be withdrawn, remove investor grants and hide the new
navigation while preserving the association audit records and loan evidence.
