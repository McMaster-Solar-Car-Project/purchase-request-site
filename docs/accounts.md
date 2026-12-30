# Club accounts and password recovery

## Member instructions

- **First invitation**. Open the email, choose a private password with 15 to
  256 characters, and sign in. Complete your Finance profile before submitting.
- **Returning members**. Sign in with your previous email and password. Confirm
  that password, enter an address you control and open the verification email.
  Choose a different password. Until then you can only enroll or log out.
  Personal email works. You don't need a school mailbox.
- **Change a password or email**. Open **Account settings** from Home and
  enter your current password. For an address change, confirm the link sent
  to the new mailbox before switching. The old mailbox gets a notice.
  Finance contact and e-transfer details stay separate.
- **Forgotten password**. Use **Forgot password?** on the sign-in page.
  The link goes only to the verified sign-in address and lasts 20 minutes.
  Open it on any device with JavaScript enabled and submit the form.
  A preview or a GET can't redeem it. If you mistype the new password,
  reopen the original email. Request a new link if it expired.
- **Lost mailbox, ambiguous record or no verified address**. Ask a club
  officer to check your membership and send an invitation for your existing
  account. Never give anyone your password or forward a recovery link.

Changing credentials and logging out sign you out on every device. Your
draft stays in the browser under your user ID. Avoid shared browser profiles
for financial documents.

## Club operators

Only trusted operators with shell access to the app host should run these
commands. Confirm membership and ownership of the particular account using
independent club records and a known contact channel. A matching Finance
address alone proves neither. If multiple IDs match, resolve ownership before
issuing anything. Never create a second account to recover an existing one.

Run from the existing Compose project directory. Replace the example address
and ID. The CLI prints account IDs and delivery status. It never prints links.

```sh
docker compose --env-file .env exec -T app python -m src.accounts lookup member@example.org
docker compose --env-file .env exec -T app python -m src.accounts invite new-member@example.org
docker compose --env-file .env exec -T app python -m src.accounts invite recovered@example.org --user-id 42
docker compose --env-file .env exec -T app python -m src.accounts resend 42
docker compose --env-file .env exec -T app python -m src.accounts disable 42
```

- Lookup searches the sign-in and Finance contact fields. Review all matches.
  An invitation without an ID creates an inactive account. With an ID it
  immediately locks the existing account and revokes sessions and old links.
  It keeps the old verified address until activation. The recipient sets
  a password. Invitations expire after 24 hours.
- A resend replaces a pending invitation, even an expired one. If SMTP failed
  after the invitation was saved, fix delivery and resend by ID. Never put a
  password or bearer token on the command line.
- Disabling removes all outstanding links, including invitations, and denies
  access on the next request. It keeps the ID, claims, documents and profile.
  Reactivation requires a new club-verified invitation with that ID.

## Production configuration

Keep secrets in the host's private `.env`. Set `ENVIRONMENT=production` and
configure the following values before the maintenance window.

| Setting | Value |
| --- | --- |
| `SESSION_SECRET` | A new, private, high-entropy value of at least 32 characters. Keep it stable after cutover. |
| `PUBLIC_ORIGIN` | The fixed site origin, for example `https://claims.example.org`. No trailing slash, path, user info, query or fragment. |
| `SMTP_HOST`, `SMTP_PORT`, `MAIL_FROM` | The relay hostname, submission port and authorized sender address. |
| `SMTP_SECURITY` | `starttls` on port 587 or `ssl` on port 465, according to the relay. Plain SMTP is restricted to testing. |
| `SMTP_USERNAME`, `SMTP_PASSWORD` | Supply both for an authenticated relay. Leave both empty only for a trusted relay that needs no authentication. |
| `APP_BIND` | For a host reverse proxy use `127.0.0.1:8000`. Keep the app port private. |
| `FORWARDED_ALLOW_IPS` | Only the actual proxy peer IP as seen by the container, or an isolated proxy subnet. Never trust all peers. |

Terminate TLS at the reverse proxy. Redirect HTTP to the canonical HTTPS
origin there. Reject unknown hosts and overwrite forwarded headers rather
than trusting client-supplied values. For a single nginx edge proxy, use
the following directives inside its HTTPS server block. Match the request
size limit to the upload policy and allow multipart overhead.

```nginx
location / {
    client_max_body_size 110m;
    proxy_pass http://127.0.0.1:8000;
    proxy_set_header Host claims.example.org;
    proxy_set_header X-Forwarded-Proto https;
    proxy_set_header X-Forwarded-For $remote_addr;
}
```

The production app rejects HTTP except for the private readiness probe.
Check that the browser receives a Secure, HttpOnly, SameSite=Lax
`__Host-purchase-v2` cookie and that rate limits see the real client IP.
Disable request body, cookie and sensitive URL logging at the proxy, SMTP
relay and monitoring tools. Disable mail click tracking and link rewriting.
Account links use a URL fragment. The browser strips it from history and
submits the token in a CSRF-protected POST. PostgreSQL stores only its
SHA-256 digest, purpose, target address, owner and expiration.

## Irreversible cutover from Batch 1

**Do not run the plaintext image after upgrading the database.** Revision
`0002_accounts` takes an exclusive lock on `users`, hashes each legacy
password once with Argon2id, and drops `users.password` in the same
transaction. There is no downgrade. Plan the maintenance window using a
synthetic dataset of comparable size. Keep PostgreSQL statement parameters
and application debug logging off. The migration needs only `DATABASE_URL`.

1. Review the roster for passwords previously shared by a team or a
   maintainer. Plan to disable those accounts before reopening traffic,
   even if the value appears only once. Require a private replacement and
   have members replace any reused password elsewhere.
2. Select **prepare_only** in the manual main-branch release workflow. Wait
   for the digest pull. Save the release path. A routine deploy refuses
   to cross the plaintext boundary.
3. Block new traffic at the proxy, drain active submissions and pause other
   writers. Follow the [backup procedure](rollout.md#back-up-and-restore)
   for the database, configuration and recovery volume. Verify the backups.
   Pre-cutover dumps, snapshots and database history can still contain
   plaintext. Restrict access, encrypt backups and apply the club's retention
   policy. Keep them out of development and logs.
4. Update `.env`, rotate the session secret and run the prepared release
   from the same project directory. Keep the old container until the script
   finishes migration. For a site **without** the Batch 1 volume, follow
   the [first rollout](rollout.md#first-upgrade-of-an-existing-site) using
   `first` instead of `cutover`. Both paths migrate once.

   ```sh
   cd /home/raj/purchase-request-site
   release=/absolute/path/printed/by/prepare
   bash "$release/ops/release.sh" cutover
   docker compose --env-file .env exec -T app alembic current
   curl -fsS http://127.0.0.1:8000/health
   ```

5. Confirm the [current head](claims.md#interfaces-and-invariants), the original ID and receipt counts, document
   availability and the recovery-file manifest. All legacy addresses start
   unverified. Duplicate normalized addresses, invalid or placeholder
   addresses, empty passwords and passwords repeated across accounts cannot
   self-enroll. Disable any other known shared credentials and use the
   verified invitation path. Test the proxy and mail configuration with a
   club-controlled test account before lifting maintenance.

On migration failure, check the transaction outcome and revision before
allowing traffic. Resolve the cause and retry with writes paused. After
commit, roll forward with an account-compatible image. The release's
`previous-image` may still expect plaintext. If a restore is unavoidable,
restore into a separate private database, reconcile later writes, reapply
the migration, rotate the signing secret and invalidate restored links before
opening access. Never put a restored plaintext database online.

## Tests and operational limits

Run `bash tests/ops/smoke.sh` for disposable PostgreSQL 16, migration and
concurrent redemption checks, and the failed-batch replacement test.
Run `bash tests/ops/accounts.sh` with Docker, uv and Chrome for the Mailpit
rehearsal. It uses a local TLS proxy, two isolated Chrome contexts, a
synthetic profile and local SMTP. It stops Mailpit and signs in again.
Both scripts use temporary projects and remove their volumes.

Login and address/password changes allow five attempts per minute per IP.
Forgot password uses a generic response, the same IP limit and a one-minute
per-account cooldown. Confirmation allows ten attempts per minute per IP.
The IP limits are process-local. Keep one app process until shared rate
limiting is available. Password changes and resets revoke all sessions and
links. Email delivery is best effort after commit. A lost message requires
a new request or resend. Monitor delivery failures without logging mail
contents. Ordinary sign-in has no SMTP dependency.

The implementation uses the [OWASP password storage guidance](https://cheatsheetseries.owasp.org/cheatsheets/Password_Storage_Cheat_Sheet.html)
for Argon2id and the [forgot password guidance](https://cheatsheetseries.owasp.org/cheatsheets/Forgot_Password_Cheat_Sheet.html)
for single-use links and generic responses.

## Account interfaces

Use `src.routers.utils.current_member` and `Principal.id` for ownership.
`session_account` also admits restricted enrollment sessions. `User.email`
and `personal_email` are Finance fields only. Keep the global CSRF check.
See the [draft guide](claims.md#interfaces-and-invariants) for submission APIs.
