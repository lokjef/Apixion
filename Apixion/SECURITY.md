# Security Policy

## Supported versions

Security fixes are provided for the latest public release. Older revisions may not receive fixes; please update before reporting an issue.

## Reporting a vulnerability

Please do not report exploitable vulnerabilities in public GitHub issues. Use GitHub's **Report a vulnerability** feature (Security tab) if it is enabled for this repository. Include:

- affected version or commit;
- impact and realistic attack prerequisites;
- clear reproduction steps or a minimal proof of concept;
- any suggested mitigation, if known.

Do not include real credentials, personal data, private chat exports, or production database files. If private vulnerability reporting is not enabled, contact the repository owner privately through a channel listed on their GitHub profile.

## Deployment precautions

Apixion can execute tools, access configured MCP servers, and run code in Docker. Restrict Telegram access with `ALLOWED_USER_IDS`, keep administrator IDs minimal, leave host-side MCP stdio disabled unless absolutely necessary, and do not mount host secrets or the Docker socket into sandbox containers. Docker sandboxing is defense in depth, not a complete VM boundary.
