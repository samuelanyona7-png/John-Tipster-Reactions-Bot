# Browser push notifications

The site can send browser notifications to visitors who opt in. Push delivery needs Firebase Cloud Messaging, Firestore token storage, and the Cloud Functions below; code changes alone do not enable delivery.

## Configure Firebase

1. In Firebase Console for `time-711de`, enable Cloud Messaging and create a Web Push certificate under **Project settings → Cloud Messaging → Web Push certificates**.
2. In Admin → Settings, paste the public Web Push key into **Firebase Web Push VAPID Key** and save.
3. Configure Firebase App Check with a reCAPTCHA v3 provider for the web app, then paste its site key into `FIREBASE_APPCHECK_SITE_KEY` in `index.html`. Once the site is deployed and verified, enable App Check enforcement for Cloud Firestore.
4. `firestore.rules` includes your existing rules plus a notification-token rule. The token must match the document ID, token reads are denied, and a browser can remove only its own token record.

```text
match /notificationSubscriptions/{tokenId} {
  allow read: if false;
  allow create, update: if request.resource.data.keys().hasOnly(["token", "updatedAt"])
    && request.resource.data.token is string
    && request.resource.data.token == tokenId
    && request.resource.data.token.size() >= 100
    && request.resource.data.token.size() <= 1500
    && request.resource.data.updatedAt is timestamp;
  allow delete: if resource.data.token is string
    && resource.data.token == tokenId
    && resource.data.token.size() >= 100
    && resource.data.token.size() <= 1500;
}
```

The notification messages contain only public site updates; VIP notifications do not include private selections. Enable App Check enforcement for Cloud Firestore before deploying the token-collection rule.

## Deploy the sender

From the repository root, install the Firebase CLI if needed, authenticate, then deploy the Cloud Functions:

```text
firebase login
firebase deploy --only firestore:rules,functions
```

Cloud Functions deployment requires the Firebase project to use the Blaze billing plan. The functions send alerts when published predictions, published accumulators, or `settings/site` change. Invalid/expired FCM tokens are removed automatically. Visitors enable or disable alerts from the Contact page; browser notifications require HTTPS and explicit visitor permission.
