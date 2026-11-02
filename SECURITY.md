# Security and operator safety

- IMAP connections use TLS. Microsoft/Google OAuth uses the platform sign-in flow.
- Windows Credential Manager stores password-authenticated account secrets by
  unique IMAP host+address; a rejected cached credential is cleared and reprompted.
- Token caches are per account/provider, separate from migration journal.
- Never include passwords, tokens, IMAP transcript payloads or mailbox contents in
  support tickets, diagnostic logs or bug reports.
- CLI reports include email addresses and folder names; protect report files.
- Local EML exports are plaintext, not encrypted. Prefer an encrypted disk and do
  not upload these backup folders to public repositories.
- The tool does **not** include an SMTP sender or a permanent-delete fallback.
- Source deletion is opt-in and uses a separately confirmed source address.
  Messages that cannot be verified at destination stay on the source server.
- The full suite uses simulated providers: test live copy/read-back for each
  provider before opting into source cleanup.
- Releases produced in this environment are **unsigned**. SHA-256 manifests can
  detect inadvertent changes but are not a replacement for a trusted signature.
