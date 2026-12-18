# Third-party notices

keikan is licensed under AGPL-3.0-only (see [LICENSE](LICENSE)). Third-party
components keep their own licences. The ones that influence source in this repository
are listed here; package dependencies keep their own licence files in `.venv`.

## OpenCode — durable sessions, file/shell tools, background subagent/task tool and context compaction

`keikan/agent/session.py` and the durable transcript/resume path in
`keikan/agent/loop.py`, `keikan/agent/subagents.py`, `keikan/worker/triage.py`,
`keikan/worker/review.py`, `keikan/recon/agent.py` follow OpenCode's session store and
runner design: a session row plus ordered message history persisted in SQLite, stable
session IDs (also sent as the provider session header), child sessions for subagents,
durable tool-call/result recording with interrupted tool calls settled before the next
provider turn, rebuilding active context from the latest compaction checkpoint, and
reloading persisted history so an interrupted conversation continues the same session
instead of starting over.

`keikan/agent/tools.py` follows OpenCode's file and shell tool design: parameter names
and descriptions for `read`, `grep`, `write`, `edit` and `bash`; read pagination
(2000-line default, 1-indexed offset, 2000-character line limit with truncation suffix,
50 KB output cap, line-numbered `<path>/<type>/<content>` output and
`<type>directory</type>` listings); grep's 100-match grouped output and include glob;
write/edit success messages and edit's `oldString`/`newString`/`replaceAll` contract;
and bash's `command`/`timeout` (milliseconds)/`workdir` parameters, 2000-line / 50 KB
tail truncation with saved full output, and `<shell_metadata>` timeout notice.

`keikan/agent/subagents.py` and the `task`/`task_cancel` tool structure in
`keikan/worker/triage.py` and `keikan/worker/review.py` are adapted from OpenCode's
`subagent` tool (background launch, task ids, immediate running acknowledgement,
automatic `<subagent>` completion messages, resuming by task id).

`keikan/agent/compact.py` is adapted from OpenCode's session compaction: the
structured summary template and update prompt, the one-nudge template retry, keeping
the newest `keep` tokens verbatim beside the summary, and shortening old exchanges
oldest-first (tool outputs clipped, tool outputs removed, user text only, omitted)
when the summary request itself does not fit.

- Upstream: https://github.com/anomalyco/opencode
- Reference files: `packages/core/src/tool/plugin/subagent.ts` at tag `v2.0.30`
  (and the `task` tool in `packages/opencode/src/tool/task.ts`); compaction from
  `packages/core/src/session/compaction.ts` on `dev` (read 2026-12-16) and
  `services/site/src/docs/content/compaction.mdx`; file/shell tools from
  `packages/opencode/src/tool/{read,grep,write,edit,shell,truncate}.ts` (and
  `tool/read.txt`, `grep.txt`, `write.txt`, `edit.txt`, `shell/prompt.ts`) at tag
  `v1.19.4`; sessions/messages from `packages/core/src/session/{sql,store,history}.ts`
  and `packages/core/src/session/runner/{llm,to-llm-message}.ts`, plus
  `packages/opencode/src/session/{session,session.ts,message-v2.ts}` at tag `v1.19.4`
  (read 2026-12-17)
- Licence: MIT

```
MIT License

Copyright (c) 2025 opencode

Permission is hereby granted, free of charge, to any person obtaining a copy
of this software and associated documentation files (the "Software"), to deal
in the Software without restriction, including without limitation the rights
to use, copy, modify, merge, publish, distribute, sublicense, and/or sell
copies of the Software, and to permit persons to whom the Software is
furnished to do so, subject to the following conditions:

The above copyright notice and this permission notice shall be included in all
copies or substantial portions of the Software.

THE SOFTWARE IS PROVIDED "AS IS", WITHOUT WARRANTY OF ANY KIND, EXPRESS OR
IMPLIED, INCLUDING BUT NOT LIMITED TO THE WARRANTIES OF MERCHANTABILITY,
FITNESS FOR A PARTICULAR PURPOSE AND NONINFRINGEMENT. IN NO EVENT SHALL THE
AUTHORS OR COPYRIGHT HOLDERS BE LIABLE FOR ANY CLAIM, DAMAGES OR OTHER
LIABILITY, WHETHER IN AN ACTION OF CONTRACT, TORT OR OTHERWISE, ARISING FROM,
OUT OF OR IN CONNECTION WITH THE SOFTWARE OR THE USE OR OTHER DEALINGS IN THE
SOFTWARE.
```

## Cloudflare security-audit-skill — unit-review coverage workflow

`keikan/worker/review_plan.py` and the review orchestration in
`keikan/worker/review.py` adapt the unit-review workflow of Cloudflare's
`security-audit-skill`: deterministic non-overlapping review units grouped by
directory and file/byte limits, one independent reviewer per unit, a coverage ledger
that records every file and every exclusion with a reason, and a cross-unit pass that
resolves leads and cross-file issues after the unit reviews. Keikan implements the
planner and ledger in Python for its single-worker VM instead of requiring the
upstream Node.js scripts; reviewer prompts are adapted to keikan's file/shell tools and
finding contract.

- Upstream: https://github.com/cloudflare/security-audit-skill
- Reference files: `skills/security-audit/UNIT-REVIEW.md`,
  `skills/security-audit/unit-review/instructions.md`,
  `skills/security-audit/unit-review/plan-units.cjs` (read 2026-12-18)
- Licence: MIT

```
MIT License

Copyright (c) 2025-2026 Cloudflare, Inc.

Permission is hereby granted, free of charge, to any person obtaining a copy
of this software and associated documentation files (the "Software"), to deal
in the Software without restriction, including without limitation the rights
to use, copy, modify, merge, publish, distribute, sublicense, and/or sell
copies of the Software, and to permit persons to whom the Software is
furnished to do so, subject to the following conditions:

The above copyright notice and this permission notice shall be included in all
copies or substantial portions of the Software.

THE SOFTWARE IS PROVIDED "AS IS", WITHOUT WARRANTY OF ANY KIND, EXPRESS OR
IMPLIED, INCLUDING BUT NOT LIMITED TO THE WARRANTIES OF MERCHANTABILITY,
FITNESS FOR A PARTICULAR PURPOSE AND NONINFRINGEMENT. IN NO EVENT SHALL THE
AUTHORS OR COPYRIGHT HOLDERS BE LIABLE FOR ANY CLAIM, DAMAGES OR OTHER
LIABILITY, WHETHER IN AN ACTION OF CONTRACT, TORT OR OTHERWISE, ARISING FROM,
OUT OF OR IN CONNECTION WITH THE SOFTWARE OR THE USE OR OTHER DEALINGS IN THE
SOFTWARE.
```

## Icons

`keikan/web/templates/_icons.html` is adapted from Feather (MIT) and Lucide (ISC).

## Fonts and palette

Fira Code (SIL Open Font License 1.1; see `keikan/web/static/fonts/OFL.txt`) and the
Catppuccin Mocha palette (MIT).

## Vendored agent skills

`.opencode/skills/` vendors Addy Osmani's Agent Skills (MIT) as process guides for
coding agents; see `.opencode/skills/UPSTREAM` for the upstream commit and update
procedure.
