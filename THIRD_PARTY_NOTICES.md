# Third-party notices

keikan is licensed under AGPL-3.0-only (see [LICENSE](LICENSE)). Third-party
components keep their own licences. The ones that influence source in this repository
are listed here; package dependencies keep their own licence files in `.venv`.

## OpenCode — background subagent/task tool

`keikan/agent/subagents.py` and the `task`/`task_cancel` tool structure in
`keikan/worker/triage.py` and `keikan/worker/review.py` are adapted from OpenCode's
`subagent` tool (background launch, task ids, immediate running acknowledgement,
automatic `<subagent>` completion messages, resuming by task id):

- Upstream: https://github.com/anomalyco/opencode
- Reference file: `packages/core/src/tool/plugin/subagent.ts` at tag `v2.0.30`
  (and the `task` tool in `packages/opencode/src/tool/task.ts`)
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

## Icons

`keikan/web/templates/_icons.html` is adapted from Feather (MIT) and Lucide (ISC).

## Fonts and palette

Fira Code (SIL Open Font License 1.1; see `keikan/web/static/fonts/OFL.txt`) and the
Catppuccin Mocha palette (MIT).

## Vendored agent skills

`.opencode/skills/` vendors Addy Osmani's Agent Skills (MIT) as process guides for
coding agents; see `.opencode/skills/UPSTREAM` for the upstream commit and update
procedure.
