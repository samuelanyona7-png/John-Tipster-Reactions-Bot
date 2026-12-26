PRIME TIPS EMPIRE — prediction appearance and VIP payments

Files updated:
- index.html: plain-text prediction documents, configurable packages/crypto checkout, customer payment history, and admin VIP/payment screens.
- main.py: authenticated payment APIs, PayHero verification and idempotent VIP activation, crypto payment submissions/manual review, private proof links, analytics, and WhatsApp Cloud API notifications.
- firestore.rules: existing payment ledger remains server-only; admins retain access to settings and customer records.
- storage.rules: prediction backgrounds remain public; cryptocurrency payment screenshots are private to their owner and active admins.
- firebase.json: deploys the Firestore and Storage rules.
- render.yaml: Render service environment variables.
- requirements.txt: includes the QR-code generator used for cryptocurrency wallet addresses.

VIP packages:
If no package list exists—or the untouched legacy Weekly/Monthly/Quarterly defaults are still present—the site uses Daily VIP (KSh 100/1 day), Weekly VIP (KSh 350/7 days), Monthly VIP (KSh 999/30 days, recommended), Quarterly VIP (KSh 2,499/90 days), and Yearly VIP (KSh 7,999/365 days). Administrators can edit prices, durations, benefits, availability and the recommended flag under Admin → Settings. Saving those settings persists the new package list in settings/site.

Payment/security behavior:
- PayHero checkout continues to use the existing server integration. VIP is granted only after the backend queries PayHero's transaction-status endpoint and verifies success; callbacks alone do not grant access. Provider amounts and merchant references are checked when returned.
- Cryptocurrency options are configured under Admin → Settings. Configure public receiving addresses, network, the exchange rate in KSh per coin, amount precision, instructions and minimum confirmations. The customer receives a wallet QR code, amount, network and a private screenshot-upload flow.
- This repository does not contain a blockchain transaction verifier. Cryptocurrency submissions therefore remain pending until an administrator independently verifies the transaction hash, wallet, network, amount and required confirmations, then approves or rejects it. A screenshot or hash by itself never activates VIP.
- Crypto transaction hashes are reserved server-side to prevent duplicate submissions. Payment proof is stored in a private Firebase Storage path and is only returned to an active admin through a five-minute signed URL. Proof generation is checked before review and approved/rejected evidence is copied into an admin-only archive. Owners may read their own original proof; public reads are denied.
- VIP grants and payment status changes use Firestore transactions. Renewal time is appended to an active expiry; expired access is not extended from the old expiry. Access checks and the customer dashboard use the stored expiry.
- WhatsApp notification credentials and the private administrator destination are backend-only. The existing public WhatsApp contact field in Admin → Settings remains a separate public customer-support link. Never put the private notification destination in that public field.

Deployment:
1. Confirm the Firebase project `time-711de` has Firestore and Firebase Storage enabled and the configured storage bucket exists.
2. Deploy rules from the repository root:
   firebase use time-711de
   firebase deploy --only firestore:rules,storage
   The Firestore rules keep web_payment_orders and admin_private_settings inaccessible to browser clients. The Storage rules prevent public access to crypto proofs.
3. Deploy the existing FastAPI service with the Render configuration in render.yaml. The build installs requirements.txt and runs `uvicorn main:app`.
4. Set these Render service environment variables:
   - FIREBASE_SERVICE_ACCOUNT_JSON: service-account JSON with Firebase Admin access to Firestore and Storage. Keep it secret.
   - FIREBASE_STORAGE_BUCKET: the exact Firebase Storage bucket name (the supplied default is time-711de.firebasestorage.app).
   - PUBLIC_URL: the deployed FastAPI service base URL, used to form the default PayHero callback URL.
   - PAYHERO_CALLBACK_URL: preferably the full URL `https://<api-host>/payhero/callback`.
   - CORS_ORIGINS: comma-separated exact frontend origins, including the production domain and any staging domain.
   - To use the same PayHero account as `main (16).py`, set the same existing `PAYHERO_AUTH_TOKEN` (or `PAYHERO_API_USERNAME` and `PAYHERO_API_PASSWORD`), `PAYHERO_CHANNEL_ID`, and, if required, `PAYHERO_CREDENTIAL_ID` on this service. Keep these values private and configure them as backend environment variables only.
   - Keep this service's `PAYHERO_CALLBACK_URL` pointed at this service's `/payhero/callback` endpoint. The website and `main (16).py` use separate callback handlers and payment ledgers; this website stores orders in Firebase `web_payment_orders`, not the other app's SQL `web_orders`.
   - PUBLIC_SITE_URL: public frontend origin used in administrator notification links (defaults to https://primetips.site).
   - Optional WhatsApp Cloud API values: WHATSAPP_ACCESS_TOKEN, WHATSAPP_PHONE_NUMBER_ID, WHATSAPP_GRAPH_API_VERSION (for example `v21.0`), WHATSAPP_TEMPLATE_NAME, and WHATSAPP_TEMPLATE_LANGUAGE (default `en_US`). These are secrets/configuration and must remain on the backend.
5. In index.html, replace PAYMENT_API_BASE with the deployed Render API base URL, then publish the frontend.
6. Sign into the website with an account whose admins/{uid}.active field is boolean true. Configure packages/crypto under Admin → Settings and configure the private WhatsApp recipient and event switches in Admin → VIP & Payments. Never configure the private notification number in public site settings.

WhatsApp Cloud API setup:
1. Create/configure a Meta WhatsApp Business Platform app and connect an approved WhatsApp Business phone number. Complete any Meta business verification, phone-number registration and messaging approval that Meta requires.
2. Create and get approval for a WhatsApp message template in the configured language. The backend sends one body component with nine text placeholders, in this order: customer name; package; amount (KSh and crypto equivalent when relevant); payment method; transaction reference/hash; payment status; UTC date/time; customer account details; secure admin-panel link. Include the static heading “NEW VIP PAYMENT” in the approved template text. The provider template must accept all nine parameters.
3. Set a backend system-user access token, phone-number ID, Graph API version, exact approved template name and language in Render. In Admin → VIP & Payments, enter the administrator recipient in international format, select notification events, enable notifications, save, and use “Send test notification.”
4. Message delivery state is recorded on the payment entry and shown to admins. A missing/invalid provider configuration does not reverse or block a verified payment; inspect the delivery status and backend logs.

Admin workflows:
- Admin → VIP & Payments shows KSh revenue, crypto units separately, subscribers and payment history; filter by status and search customer/reference/hash.
- Use View proof for the short-lived private proof link. Verify crypto details externally before using Approve. Reject, request another screenshot, or return a submission to pending as appropriate; internal notes remain on the payment record.
- Subscriber entries include active and expired memberships. Extend grants access through the trusted backend; existing user records and authentication are retained.
- Customers can review package, expiry, remaining access, payment status and payment references under My Dashboard. Pending crypto proofs can be continued from there.

Validation and production checks:
- Python syntax was checked with Pylance. This environment does not have a Python runtime or Firebase/PayHero/WhatsApp credentials, so live provider, Storage-rule deployment, payment callbacks, WhatsApp delivery and admin review could not be exercised here.
- Before production, use staging credentials/accounts to test PayHero initiation and verified callback, duplicate/out-of-order callbacks, crypto submission with a valid proof, duplicate hashes, an admin proof link, approval/rejection/request-another-screenshot, renewal and expiry, and each WhatsApp notification event.
- Do not advertise automatic on-chain verification or automatic crypto approval unless a trusted blockchain verifier is separately implemented and configured.
