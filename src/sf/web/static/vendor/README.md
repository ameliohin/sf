# Vendored scripts

Served from `/static/vendor/`; no build step and no CDN at runtime (the CSP allows only
`script-src 'self'`). To upgrade, download the new release, check it, and update this table.

| File | Package | Version | Source | sha256 |
|---|---|---|---|---|
| `htmx.min.js` | htmx.org | 2.0.4 | https://unpkg.com/htmx.org@2.0.4/dist/htmx.min.js | `e209dda5c8235479f3166defc7750e1dbcd5a5c1808b7792fc2e6733768fb447` |

`htmx.config.allowEval` is off (see `base.html`), and the CSP forbids `eval` anyway.
