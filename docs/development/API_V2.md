# Pullbox API v2

V2 is additive. Do not point a v1 client at v2 or reuse its credential.
Existing v1 keys, the browser session and the operator-only registry are not
v2 integration credentials. The registry in **Security > API Access** creates
and revokes keys for either version. The raw key appears only at creation.

## Discovering access

Send a scoped key in the `X-API-Key` header over HTTPS, never in the URL.
`GET /api/v2/capabilities` returns the scopes granted to that key and the
implemented operations it can use. For example, the default read key returns:

```json
{
  "version": "v2",
  "scopes": ["read"],
  "operations": ["GET /api/v2/capabilities", "GET /api/v2/library/stats"]
}
```

`GET /api/v2/library/stats` uses the same library counts as v1. It does not
start a scan or contact providers. This is the first read operation, not a
promise of metadata editing or job support in the current version.

| Scope | Intended access |
| --- | --- |
| `read` | Library reads |
| `metadata:write` | Metadata decisions |
| `acquisition:write` | Search and download actions |
| `library:write` | Managed library and file operations |
| `admin` | Administrative operations exposed to integrations |

Scopes are independent. No permission implies another, and even `admin`
cannot mint keys. Choose only the permissions needed. Reserved permissions
will apply to future operations as they become available. Revoke and replace
a key to change its grants. Revocation, expiry and inactive accounts take
effect on the next authentication.

## Shared contracts

- Register public operations before building the integration contract. Use
  one `Require` dependency and its `schema` as the operation's `openapi_extra`.
  Every listed scope is required. A missing or mismatched declaration stops
  registration. Keep interactive controls out of the integration contract.
- Use strict input models that reject unrecognized fields. Do not silently
  discard edits. Use shared library services and the metadata data contract;
  do not reimplement provider priority or treat raw evidence as accepted data.
- Use `Page` for lists: `limit` defaults to 50 (1 to 200), `offset` defaults
  to 0. Return `items`, `total`, `limit`, `offset` and `has_more`.
- Errors use `{"error":{"code":"...","message":"..."}}`. Use the HTTP status
  and code, not message text. An invalid key returns 401, insufficient grants
  return 403, and invalid input returns 422. Include `X-Request-ID` from the
  response in support reports, not the credential.
- Preserve v1 URLs, public schemas and validation responses. An operator
  request specifying scopes must never silently create an unrestricted v1 key.
