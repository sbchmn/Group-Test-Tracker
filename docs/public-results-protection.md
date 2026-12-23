# Public Results certificate protection

Open **Admin → Public Results → Access Settings** to control certificate protection
and anonymous viewing independently. Protection defaults to **Enabled**. Published
results still require login unless anonymous viewing is enabled.

With protection enabled, previews and downloads are watermarked with the site name
and Public Result ID. Signed-in copies also carry an opaque viewer code derived from
the site's session secret. The code contains no username or email. Rotating this
secret changes viewer codes and invalidates existing application sessions.
Admins can paste a viewer code or full watermark into **Certificate watermark
lookup** on **Manage Users** to identify an account using the current secret.

Active admins can use **Download original** on Edit Public Result and Public Result
Detail. The original stays byte-for-byte intact for admins and AI analysis.
`certificate_download_audits` records the admin ID, Public Result ID, optional
attachment ID, source version, and UTC download time.

Group Test certificate previews and downloads also carry a viewer watermark,
using the Group Test ID and the same viewer code. Approved participants can view
certificates for closed tests once their lab payment is confirmed. Admins can
download originals from the Group Test result or edit page. These downloads are
also audited with the Group Test ID. The Public Results protection switch and
certificate CAPTCHA apply to Public Results. External lab links continue to
open at their source.

## Configuration

Create a widget on Cloudflare's [Turnstile Free plan](https://developers.cloudflare.com/turnstile/plans/).
Then open **Admin → Settings → Turnstile**, enter the site key, secret key, and exact allowed
hostname, and enable Turnstile. Settings take effect on the next request. The app
encrypts the saved secret and leaves it out of the form. Leave the secret field blank
to keep the current secret.

| Environment variable | Value |
| --- | --- |
| `TURNSTILE_ENABLED`, `TURNSTILE_SITE_KEY`, `TURNSTILE_SECRET_KEY`, `TURNSTILE_HOSTNAME` | Existing deployment values remain defaults until an administrator saves Turnstile settings in GTM. |
| `TURNSTILE_FORCE_DISABLED` | Set to `true` to recover access if saved widget settings prevent signing in. Clear it after correcting the settings. |
| `RATELIMIT_STORAGE_URI` | PostgreSQL and MySQL deployments use the existing application database by default. An explicitly configured `redis://` or `rediss://` backend still works. Local SQLite deployments default to in-memory limits and need shared storage before enabling Turnstile. |
| `TRUSTED_PROXY_HOPS` | Exact number of trusted proxies that set forwarded headers. Use `0` for direct connections. Defaults to the previous one-proxy deployment behavior. |
| `PUBLIC_RESULTS_RATE_LIMIT` | Shared rate for My Results and Public Result detail per account or guest IP. Default `60 per minute`. |
| `PUBLIC_CERTIFICATE_RATE_LIMIT` | Shared rate for cover files, named attachments, and original downloads. Default `120 per minute`. |
| `CERTIFICATE_CACHE_DIR` | Dedicated private directory owned by the app user with mode `0700`. Defaults to `instance/certificate-cache`, with a private directory under the system temporary directory when the default cannot be opened safely. |

Restrict direct traffic to proxied origins. Configure the outer proxy to discard
client-supplied forwarding headers. Use the same Flask session secret across workers
for one site and a different secret per site. Certificate verification lasts 15 minutes
and is bound to the current browser session and account. Signing in or out revokes the
current grant. A valid grant still counts toward the rate limit.

The private derivative cache uses local disk and SQLite. The derivative cache expires entries after one hour and limits
storage to approximately 512 MiB per replica. Workers on the same replica share its
directory. Applications check the current attachment and publication status before
consulting the cache, so replaced or removed files lose access immediately and
unreachable derivatives age out. Configure CDN routes to honor
`Cache-Control: private, no-store` for certificate bytes and previews.

Rendering accepts images and PDFs up to the 50 MiB upload ceiling. PDF copies are
limited to 100 pages. Images are limited to 80 frames and 50 million total decoded
pixels. A separate renderer caps memory, CPU, elapsed time, and output bytes.
Unsupported or malformed files show a retry page. For persistent failures,
download the original as admin and upload a supported replacement. Use the original
to verify signatures, since rendering produces a derivative.

## Deployment and existing files

1. Install the dependencies and run `python -m flask --app app:create_app db upgrade`
   before starting web workers. Start the existing `run-worker` process to prune
   expired grants.
2. Keep protected originals private at the storage origin. New Group Test
   certificates are uploaded privately. Review bucket policies and remove public
   ACLs from previously public originals, including older Group Test files. Clear public
   CDN copies and allow previously issued presigned URLs to expire before relying
   on the new access controls.
3. Run `python -m flask --app app:create_app check-public-certificates` with the
   target tenant's database and storage settings. It probes the storage origin
   without credentials and renders or warms guest watermarks for published hosted
   files. It exits with an error if a check fails. Check unpublished legacy objects
   separately if they were ever public.
4. Configure the Turnstile widget in GTM with the database migration applied, then enable Turnstile. Verify
   signup, login, password-reset requests, guest and signed-in PDF previews, and an
   explicit admin original download on the deployed instance.

For a single failing result, run `check-public-certificates --result-id 27` with
the same Flask application and deployment environment. A certificate request that
returns 503 logs the result, attachment, and a reason such as `cache_not_private`,
`storage_read_failed`, or `renderer_timeout`. Renderer exit status is logged
when available.

An admin can explicitly set certificate protection to **Disabled** to restore the
previous delivery behavior. While disabled, uploads honor the existing storage
public-read option, which remains off by default. Editing protection does not
rewrite existing object ACLs. Before re-enabling, make affected originals private,
clear any public CDN copies, and run the readiness check again.
