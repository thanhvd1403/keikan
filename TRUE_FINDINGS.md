# True findings from the first keikan runs

These are the only two findings marked `true` before the database was wiped on
2026-12-17 for a fresh run. They are kept here as reference while the updated
pipeline rescans from scratch.

## 1. proxyd frontend rate-limit bypass via spoofed `X-Forwarded-For`

- **Finding ID:** 682 (job 14, stage 2 agent review)
- **Target:** `ethereum-optimism/optimism` — https://github.com/ethereum-optimism/optimism
- **Commit:** `0bf643c4147b43cd6f25a759d331ef3a2a61a2a3` (branch `develop`)
- **Bounty:** immunefi, up to $2,000,000 (Optimism bug bounty)
- **Location:** `proxyd/server.go:261`
- **Title:** proxyd rate limiting can be bypassed with a spoofed X-Forwarded-For header
- **Capability / severity / confidence:** `rate-limit-bypass` / `medium` / `0.7`
- **CWE:** CWE-290
- **Fingerprint:** `66687e5735385095c136d387836ab464`

### Detail

## Attack path
1. `HTTP POST /` to proxyd with header `X-Forwarded-For: 1.2.3.<random>` on each request.
2. `populateContext` (proxyd/server.go:544-552) takes `r.Header.Get("X-Forwarded-For")` verbatim and stores it in the request context. The remote address is only consulted when the header is missing/empty.
3. `HandleRPC` (proxyd/server.go:236) runs `stripXFF(...)`, which keeps only the first comma-separated entry — i.e. the value the attacker supplied.
4. `isLimited` (proxyd/server.go:245-267) calls `lim.Take(ctx, xff)`, so the bucket key is the attacker-chosen string. MemoryFrontendRateLimiter (`limitedKeys.Take`, proxyd/frontend_rate_limiter.go:45-56) and RedisFrontendRateLimiter (`rate_limit:<prefix>:<key>:<ts>`, proxyd/frontend_rate_limiter.go:127-131) both key exclusively on that string.
5. Result: an unbounded number of distinct buckets => the configured per-IP limit (`rate_limit.base_rate`) and all `rate_limit.method_overrides` limits are effectively unlimited.
6. Secondary effect: the same unvalidated value is forwarded to the upstream backend as `X-Forwarded-For` (proxyd/backend.go:390-398), so a spoofed/forged client IP is also handed to the backend, and the memory limiter's map grows with one entry per forged key for the duration of the interval.

The existing integration test `proxyd/integration_tests/rate_limit_test.go:76-89` ("multiple xff") actually asserts that two different XFF values get independent buckets, which documents the keying behaviour but not the spoofing problem.

## Preconditions
- proxyd is reachable by untrusted clients (its intended deployment) and is NOT fronted by a proxy that overwrites/authoritatively appends XFF. In that topology the operator usually relies on the limiter to protect the upstream; the limiter is trivially bypassed.
- Even behind a well-behaved proxy that appends to XFF, `stripXFF` keeps the left-most (attacker-supplied) entry rather than the right-most trusted one, so the bypass still works.

## Impact
DoS/abuse of upstream backends and paid RPC providers: full bypass of frontend rate limits, `max_rps`-driven backend protection, and `sender_rate_limit` accounting per client, plus unbounded growth of the in-memory limiter key map.

## Fix
- Make the trust decision explicit: add a `trusted_proxies` / `xff_trusted` config; when the immediate peer is not in that list, ignore the incoming `X-Forwarded-For` and use `r.RemoteAddr`.
- When behind a trusted proxy, use the *right-most* (or N-th from right) entry, not the left-most attacker-controlled one.
- Configure `http.Server` with a hardened `http.ConnContext`/middleware that normalises the client IP once, and store that in the context instead of the raw header.

### Evidence

```json
[
  {"path": "proxyd/server.go", "line": 545, "note": "`xff := r.Header.Get(\"X-Forwarded-For\")` — client-supplied header taken verbatim; remote addr only used if header empty"},
  {"path": "proxyd/server.go", "line": 235, "note": "Comment claims XFF 'will automatically be replaced by the remote IP' — no such replacement exists"},
  {"path": "proxyd/server.go", "line": 236, "note": "`xff := stripXFF(GetXForwardedFor(ctx))` keeps the left-most, attacker-controlled entry"},
  {"path": "proxyd/server.go", "line": 261, "note": "`ok, err := lim.Take(ctx, xff)` — attacker-chosen string is the rate-limit key"},
  {"path": "proxyd/backend_rate_limiter.go", "line": 874, "note": "stripXFF definition (backend.go:873-876) returns ipList[0]"},
  {"path": "proxyd/config.go", "line": 41, "note": "RateLimitConfig has no trusted-proxy / XFF trust option"}
]
```

### Reproduction steps

```json
[
  "Configure proxyd with `rate_limit.base_rate = 1`, `base_interval =",
  "and a backend (e.g. run `proxyd/integration_tests` config `testdata/frontend_rate_limit.toml`).",
  "Send 3 requests with the same header: `for i in 1 2 3; do curl -s -o /dev/null -w '%{http_code}\\n' -X POST http://127.0.0.1:8545/ -H 'content-type: application/json' -H 'X-Forwarded-For: 9.9.9.9' -d '{\"jsonrpc\":\"2.0\",\"method\":\"eth_chainId\",\"params\":[],\"id\":1}'; done` -> expect one 429 (this is what `TestFrontendMaxRPSLimit`/\"non-exempt over limit\" shows).",
  "Now send 50 requests with a distinct forged value each time: `for i in $(seq 1 50); do curl -s -o /dev/null -w '%{http_code}\\n' -X POST http://127.0.0.1:8545/ -H 'content-type: application/json' -H \"X-Forwarded-For: 9.9.9.$i\" -d '{\"jsonrpc\":\"2.0\",\"method\":\"eth_chainId\",\"params\":[],\"id\":1}'; done`",
  "Expected result: all 50 return HTTP 200 — the 1-request-per-interval limit is completely bypassed, and each distinct value also creates a new entry in the limiter map and a new rate_limit key in Redis when `rate_limit.use_redis = true`."
]
```

### Stage-2 verdict reason

proxyd derives the client identity used as the frontend and sender rate-limit key from the client-supplied `X-Forwarded-For` header (proxyd/server.go:545-552, then stripXFF at 236, used as the limiter key at 261). The code comment at server.go:235 asserts "it will automatically be replaced by the remote IP", but nothing in proxyd replaces or validates that header: if the header is non-empty it is trusted verbatim, and the socket peer address is only used as a fallback when the header is absent. proxyd has no `trusted_proxies`/allow-list option (proxyd/config.go has no such field), so on the default deployment where proxyd is the internet-facing edge, any client can rotate the first XFF entry per request and obtain a fresh rate-limit bucket, defeating both `rate_limit.base_rate` and every `method_overrides` limiter, and consuming the backend's RPS/concurrency capacity (and any paid upstream quota) without limit.

### Review caveats recorded after the run

The core finding and fix remain valid. Two inaccuracies in the original write-up were
noted during manual review:

- `sender_rate_limit` is not keyed by XFF; it keys `sender:nonce`. The frontend
  `rate_limit` and `method_overrides` keyed by the spoofed XFF are the real bypass.
- The evidence path/line `proxyd/backend_rate_limiter.go:874` was wrong: `stripXFF` is
  defined in `proxyd/backend.go:873-876`.

---

## 2. Discord Jive import script shell interpolation of remote API data

- **Finding ID:** 827 (job 18, stage 1 triage; the job was reset before stage 2 ran)
- **Target:** `discourse/discourse` — https://github.com/discourse/discourse
- **Commit:** `5d76fd2baee232ea141368402e2a83685db57ee6` (branch `main`)
- **Location:** `script/import_scripts/jive_api.rb:504`
- **Title:** Shell interpolation of remote API data into backtick curl command in Jive import script
- **Capability / severity / confidence:** `command injection` / `low` / `0.55`
- **CWE:** CWE-78
- **Fingerprint:** `b82571262a9ac2cebbeda8018fc1d539`
- **Scanner:** ast-grep `rb-system` (scanner severity `high`; triage downgraded to `low`)

### Detail

Attack path: admin runs `BASE_URI=... USERNAME=... PASSWORD=... ruby script/import_scripts/jive_api.rb`. `import_place_contents` reads `content["resources"]["likes"|"comments"|"messages"]["ref"]` from Jive API JSON and passes them to `import_likes`/`import_comments`/`import_messages`, which interpolate them into `"#{url}?&count=...&startIndex=..."` → `get`. `get` (lines 483-505) assembles `%w[curl --silent]`, appends `"\"#{url_or_path}\""` or `"\"#{@base_uri}/api/core/v3/#{url_or_path}\""`, then runs the joined string in a shell via backticks. A `"` in a remote-supplied `ref` terminates the double-quoted token, letting `$(...)`/backticks execute in the admin's shell (the `?&count=` suffix is appended after the payload, so use a form like `x"$(id)"` and tolerate the trailing junk). Fix: use `Open3.capture2("curl", "--silent", *auth_args, url)` (argv form, no shell) and validate that remote-provided ref URLs stay on `@base_uri`.

### Evidence

```json
[
  {"path": "script/import_scripts/jive_api.rb", "line": 504, "note": "JSON.parse `#{command.join(\" \")}` — shell execution of joined command string via backticks"},
  {"path": "script/import_scripts/jive_api.rb", "line": 494, "note": "url_or_path interpolated into a double-quoted shell token only; no Shellwords.escape"},
  {"path": "script/import_scripts/jive_api.rb", "line": 489, "note": "@username/@password from ENV interpolated into an unquoted --user shell argument"},
  {"path": "script/import_scripts/jive_api.rb", "line": 288, "note": "import_likes(resources[\"likes\"][\"ref\"], ...) — URL sourced from remote Jive API JSON"},
  {"path": "script/import_scripts/jive_api.rb", "line": 292, "note": "import_comments(resources[\"comments\"][\"ref\"], ...) — remote-supplied URL"},
  {"path": "script/import_scripts/jive_api.rb", "line": 295, "note": "import_messages(resources[\"messages\"][\"ref\"], ...) — remote-supplied URL"},
  {"path": "script/import_scripts/jive_api.rb", "line": 309, "note": "get(\"#{url}?&count=#{USER_COUNT}&startIndex=#{start_index}\", true) — remote URL interpolated into the shell command"},
  {"path": "script/import_scripts/jive_api.rb", "line": 510, "note": "ImportScripts::JiveApi.new.perform — CLI-only import script, not a production request path"}
]
```

### Reproduction steps

```json
[
  "Static trace: script/import_scripts/jive_api.rb:483-505; `command` is a string array joined with spaces and executed through backticks.",
  "Server-side payload: in a Jive API content object return `resources.likes.ref` = `x\\\"$(touch /tmp/pwned)\\\"` (with likeCount > 0).",
  "Run the importer: `BASE_URI=http://attacker USERNAME=u PASSWORD=p ruby script/import_scripts/jive_api.rb`; import_likes calls get(\"x\\\\\\\"$(touch /tmp/pwned)\\\\\\\"?&count=1000&startIndex=0\").",
  "The shell runs `curl --silent --user u:p \"http://attacker/api/core/v3/x\"$(touch /tmp/pwned)\"\"...\"`, creating /tmp/pwned on the admin host.",
  "Fix verification: replacing the backticks with `Open3.capture2(\"curl\", \"--silent\", *args, url)` removes shell interpretation entirely."
]
```

### Stage-1 verdict reason

script/import_scripts/jive_api.rb:489-504 builds a shell command string and executes it via backticks (`JSON.parse \`#{command.join(" ")}\``) — no argv/array form, no Shellwords escaping. The URL argument is interpolated unescaped and only wrapped in double quotes (`"\"#{url_or_path}\""`), and `url_or_path` frequently comes from the remote Jive API's own JSON response: `users["links"]["next"]`, `contents["links"]["next"]`, `likes/comments/messages["links"]["next"]` and `content["resources"]["likes"]["ref"]` etc. A value containing a double quote plus `$(...)` or a backtick breaks out of the quoting and executes in the admin's shell. `@username`/`@password` from ENV are likewise interpolated unquoted. Not a production request path (run manually by an admin; `ImportScripts::JiveApi.new.perform` at line 510), so an attacker must control the Jive API responses (compromised instance, or MITM if BASE_URI is http / TLS unverified) — low severity, moderate confidence, but the data flow remote-content -> shell string is real and unsanitized.
