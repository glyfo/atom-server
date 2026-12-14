# Security policy

## Supported versions

Only the latest release of Atom Server receives security fixes.

## Reporting a vulnerability

Please do not open a public issue for a vulnerability. Use **Security → Report a vulnerability** on this repository (GitHub private vulnerability reporting). Say what you found, how to reproduce it, and which version you used. You will get an answer in a few days, and a fix is released as a patch version.

## What the server assumes

- It is meant for a **private network**. It speaks HTTP, not HTTPS, so do not expose port 9077 to the internet (TLS is tracked in an issue).
- Every call except pairing needs the bearer token that `atom pair` issues. Tokens are stored hashed on the node.
- The installer checks the SHA-256 of the release it downloads, and nothing is run with elevated rights.
