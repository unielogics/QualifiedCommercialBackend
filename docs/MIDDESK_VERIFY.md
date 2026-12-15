# Middesk Verify in Underwriting

## Before a search

Open **Underwriting → Extended Research** on the application. The three setup checks show file access, the legal name on file and the business address. The count indicates how much setup is complete. It does not indicate a verification outcome or a credit decision.

- A Super Admin can use **Enable for this file** for an eligible linked application. The permission stays with that profile and intake. It records who enabled it and when. Loan Executives can use **Check again** after an administrator enables it.
- Use **Edit business details** to correct the registered name, street, city, state and ZIP. Save updates only changed fields on this application. Check the name against the registration, including any legal suffix. If an older name cannot be displayed, correct it in **Contact**.
- This order uses the name and U.S. address. Adding an EIN does not change file access. A Loan Executive needs a saved legal name and can complete missing address fields during order review.
- Review the chosen searches and the business identity. **Confirm and run** submits a potentially billable order. Enabling access, saving details and opening or canceling the review do not order anything.

## Release and diagnosis

Apply migration `0336_middesk_verify_access` before serving the updated API, then update the dashboard. The production master switch and valid production credentials remain required. Existing profile IDs in `MIDDESK_VERIFY_PROFILE_IDS` continue to work. New file permissions are stored in `middesk_verify_access`. A downgrade drops that table and its permission history.

The production GET on `/api/v1/application-profiles/{profile_id}/middesk/production` reads local state. The Super Admin action posts the current intake ID and explicit confirmation to its `/access` route. Repeating it preserves the first grant. New grants cannot follow a reassigned profile or intake. Resolve a changed link on the original file before attempting an order. Files reserved for sandbox use, training files and archived applications cannot be newly enabled through this action.

For a check without a charge, inspect the setup, open the order review on an already enabled file and cancel it. Use synthetic tests for write paths. Never use a provider order as an access check.
