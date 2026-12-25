# Production hosting

The production site at `https://world-illustrated.com/` is hosted on
Sprinthost shared hosting. Its document root is
`~/domains/world-illustrated.com/public_html/`.

## Server configuration

The following `.htaccess` is installed in the document root:

```apacheconf
RewriteEngine On
RewriteCond %{HTTP:X-Forwarded-Proto} !^https$ [NC,OR]
RewriteCond %{HTTP_HOST} !^world-illustrated\.com$ [NC]
RewriteRule ^ https://world-illustrated.com%{REQUEST_URI} [R=301,L,NE]

DirectoryIndex index.html index.php
```

Sprinthost terminates HTTPS in front of Apache, so the redirect checks its
`X-Forwarded-Proto` header. The Let's Encrypt wildcard certificate covers the
apex and `www` names and is renewed automatically by the hosting service.

## Deployment

- Build with `BASE_PATH=/` (the default) and publish the contents of `dist/`
  into the document root.
- Preserve the host-side `.htaccess` and the provider's default `index.php`.
  The first deployment replaces the temporary `index.html` with `noindex`.
- Use the dedicated CI SSH key in the protected GitHub `production`
  environment and target only this site's document root. See the [deployment
  and recovery procedure](DEPLOYMENT.md#deploy-and-recover-the-production-site).

Sprinthost support confirmed the following restrictions for shared hosting:

- FTPS is unavailable. The FTP server rejected `AUTH TLS` on port 21, and
  port 990 refused connections during the verification on 2026-12-23.
- SFTP and SSH are available only under the main hosting account, which has
  access to all sites on the account.
- Separate FTP profiles can be confined to a directory, but use unencrypted
  FTP.

The provider's standard SFTP profile grants access to the shared account. This
account-wide file access risk is accepted in #82. The deployment workflow
restricts its operations to the document root and requires approval in the
protected `production` environment.

## SFTP connection

- Host: `world-illustrated.com` (`141.8.194.164` when verified on 2026-12-23).
- Port: `22`.
- Username: the existing hosting account login, kept in private deployment
  configuration.
- Authentication: dedicated Ed25519 key `world-illustrated-ci`.
- Document root: `~/domains/world-illustrated.com/public_html/`.
- Host-key algorithm: `ssh-ed25519`.
- Host-key fingerprint: `SHA256:TUH5JBPA7XOXxV9V1PgGreR7v/Jaey24BRmij/Lr8MU`.

Use the following pinned `known_hosts` entry. The deployment SFTP client
uses `.github/production_known_hosts` and rejects unknown or changed host
keys. For OpenSSH, use `StrictHostKeyChecking=yes`:

```text
world-illustrated.com ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIJosVgTmpKg7T5Gp7461fMfK+Rs1SCsPDcmUN3kZ+FNv
```

The public key is authorized in `~/.ssh/authorized_keys` with the
`restrict,command="internal-sftp"` options. The directory has mode `700` and
the file has mode `600`. The dedicated private key is stored in the GitHub
`production` environment secret `SFTP_PRIVATE_KEY`. The original local copy
is in `~/.ssh/world-illustrated-ci` with mode `600`. The hosting login is
stored in the environment secret `SFTP_USERNAME`.

To revoke CI access, remove the line for `world-illustrated-ci` from the
server's `~/.ssh/authorized_keys` and remove its private key from the GitHub
`production` environment.

On 2026-12-23, the SSH host key was independently verified by creating a
random 256-bit challenge in a private file (mode `600`) through the authenticated
Sprinthost HTTPS control panel and comparing it byte-for-byte with the file
retrieved over SFTP using the pinned candidate host key and the dedicated CI
key. Password and keyboard-interactive authentication were disabled.
Sprinthost support subsequently confirmed the same SHA-256 fingerprint. The
verified public host key is also stored locally in
`~/.ssh/world-illustrated-ci.known_hosts`.

With strict host-key checking enabled, the dedicated key successfully uploaded
and retrieved a temporary file in the document root. Both the SFTP download
and the HTTPS response matched the original file byte-for-byte. The temporary
files were removed, and the test URL returned HTTP 404. Attempting to execute
an SSH command with the same key was rejected by the forced SFTP service. The
SFTP access retains the account-wide file permissions of the hosting login.

## Host-side verification

On 2026-12-23, both names resolved to the hosting service and presented valid
HTTPS certificates. HTTP and `www` requests for the root and a static file
returned permanent redirects to `https://world-illustrated.com`, preserving
the path and query string. The root served the temporary `index.html`.

The hosting plan has four of five site slots in use and approximately 5 GB of
free storage. Sprinthost support confirmed that traffic is unlimited on all
hosting plans. All four sites on the hosting account returned HTTP 200 over
HTTPS after the SFTP test.

Provider documentation: [HTTPS configuration](https://help.sprinthost.ru/howto/https),
[Apache configuration](https://help.sprinthost.ru/howto/htaccess),
and [SSH/SFTP](https://help.sprinthost.ru/file-transfer/ssh-and-sftp).
