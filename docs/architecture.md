# JARVIS Product and Engineering Architecture

**Status:** initial architecture baseline  
**Source:** `JARVIS_Master_Product_Engineering_Prompt.pdf` and inspection of the existing `/home/logan/jarvis` codebase  
**Product owner:** Logan

## 1. Product goal and delivery approach

JARVIS is a personal engineering partner that can plan and carry out work across approved projects and devices. It must show its work, retain evidence, and request approval for actions that can cause lasting effects. It is not a general-purpose remote-control service and must never bypass operating-system or repository permissions.

Deliver as a sequence of working slices. Keep the current FastAPI application and its useful integrations while extracting clear boundaries. A slice is complete only when it has functional behavior, appropriate tests, documentation, and visible evidence; planned sections in navigation must not appear as working features before their routes exist.

## 2. Existing baseline and migration strategy

The current application is a single-user Python/FastAPI server with a server-rendered chat page. The inspected code already includes password-gated login, streamed Anthropic chat and tool use, Gemini-backed speech transcription and synthesis, staged shell/email/WhatsApp actions, read-only database and GitHub helpers, knowledge files, and restricted output-file writing. Conversation history now lives in local SQLite, scoped to the signed browser session; the previous JSON history is imported once without modifying the original file. The SQLite file is mode 0600 on supported systems, but its contents are not encrypted. PostgreSQL-backed task/event persistence remains a later multi-device step. The workspace also has uncommitted user changes in `README.md`, `.gitignore`, `model_gateway.py`, `server.py`, and new knowledge/output/WhatsApp files; preserve them during all work.

The next architecture should be introduced incrementally:

1. Keep FastAPI as the API and orchestration host while extracting modules from `server.py`.
2. Replace inline page markup with a typed, responsive web client and shared design tokens.
3. Keep the browser experience useful on its own; wrap the desktop client in Tauri after the local agent protocol is stable.
4. Build the Android client as a separate React Native experience. Evaluate iOS later against supported APIs rather than promising unrestricted device control.
5. Move process-local pending-action state into durable, explicitly owned task/action records before enabling multiple paired devices; current conversations are persisted locally but task events and approval decisions are not.

Do not change or remove existing integrations just to fit a target stack. Wrap them behind services and retain their current permission checks until a reviewed replacement is ready.

## 3. System architecture

```mermaid
flowchart LR
  Desktop[Desktop web / Tauri] --> API[FastAPI control plane]
  Mobile[Android / later iOS] --> API
  API --> Auth[Identity and policy]
  API --> Orchestrator[Task and model orchestrator]
  Orchestrator --> Registry[Model registry]
  Registry --> Providers[xAI Grok / Google Gemini / future providers]
  Orchestrator --> Tools[Tool broker and approval gate]
  Tools --> CloudTools[GitHub / research / approved integrations]
  Tools --> Relay[Authenticated device channel]
  Relay --> Agent[Local JARVIS agent]
  Agent --> Sandbox[Per-task isolated worktree / process]
  API --> DB[(PostgreSQL)]
  Agent --> LocalStore[(Encrypted local SQLite queue/cache)]
```

### Components and ownership

- **Clients:** desktop web/Tauri and independent mobile app. They display plans, task state, diffs, logs, approvals, and notifications. They never receive provider secrets or execute arbitrary shell commands.
- **FastAPI control plane:** authentication, device pairing, API contracts, task lifecycle, event delivery, project metadata, audit records, and access policy.
- **Orchestrator:** decomposes objectives into dependent steps, chooses models by capability and policy, dispatches tool requests, tracks execution, detects failed/conflicting work, and assembles evidence-based reports.
- **Provider adapters:** one adapter per provider implementing common chat, streaming, tool-call, model-discovery, usage, and error contracts. Initial required adapters are xAI and Google Gemini. Existing Anthropic integration can remain as a configured adapter during migration.
- **Tool broker:** validates each tool call against user, project, device, and action policy. It separates read-only tools from writes and binds approvals to a specific action payload and expiry.
- **Local agent:** outbound-only authenticated connection from an explicitly paired Windows/Linux machine. It accepts scoped jobs, creates isolated worktrees/processes, reports logs and artifacts, and enforces directory and command policies locally.
- **Persistence:** PostgreSQL is the durable multi-device source of truth when the service is hosted. Local SQLite stores an encrypted task/event queue and offline cache; synchronization uses stable IDs and append-only events.

The current FastAPI MVP uses local SQLite tables for `conversations`, `messages`, `store_settings`, `projects`, `tasks`, `task_steps`, `task_events`, and `actions`. Each signed browser session owns a conversation and its tasks/actions; chat turns and events stay scoped there. A task may reference a project folder only while that canonical path appears in `JARVIS_PROJECT_ROOTS`; the default is the JARVIS checkout. Project profiles contain shallow metadata (manifest filenames, detected language labels, Git and README presence) and do not ingest source files. Before project edits, a tracked chat can stage an approval-bound Git branch/worktree under `JARVIS_WORKTREE_ROOT` (default `~/.jarvis/worktrees`). It snapshots tracked diffs and non-ignored, regular untracked files, rejects sensitive tracked paths and untracked symlinks, verifies the checkout has not changed since review, and leaves the source checkout unchanged. Task-scoped writes and commands are confined to the validated worktree. A dedicated Linux project-file tool stages one UTF-8 file replacement with a unified diff and base-content hash; the user must approve the exact payload, and execution rechecks task ownership, project authorization, branch identity, path containment, symlinks, sensitive names, and file freshness before an atomic write. The model can record a proposed dependency-aware task plan; each step has a constrained work-role label, but role labels do not dispatch separate agents. Prerequisites gate step starts, completion requires an evidence note, and the plan/activity are visible in chat. Action payloads are fingerprinted, claimed atomically before execution, and retained with their final status. If startup finds an action left executing, it marks it indeterminate and does not replay it. On first startup, existing JSON history is imported once and retained unchanged. Multi-device synchronization and actual specialist-agent dispatch are not implemented yet.

## 4. Data model proposal

Use UUID primary keys, UTC timestamps, explicit ownership, and soft deletion/archive where history matters. Store API credentials in the operating system credential vault or a dedicated secret manager, never in these tables.

| Entity | Purpose and key fields |
|---|---|
| `User` | Single-owner identity initially: id, display name, email, password/passkey configuration, created_at, disabled_at. Keep tenant support out until required. |
| `Device` | Paired clients/agents: id, user_id, name, platform, public_key, capabilities, last_seen_at, revoked_at. |
| `Session` | Revocable login sessions: id, user_id, device_id, created_at, expires_at, revoked_at, refresh-token hash. |
| `Project` | Project workspace: id, user_id, name, local path/remote URL references, primary branch, language/framework profile, permissions, status. Secrets are excluded. |
| `Repository` | Git provider mapping: id, project_id, provider, owner/name, default branch, connection reference, last_inspected_at. OAuth/token material stays in the vault. |
| `Conversation` / `Message` | Separate histories per project/device/session: conversation id, project_id nullable, title, created_at; message id, role, content blocks, source, model attribution, timestamps. |
| `Task` | User objective and lifecycle: id, project_id, conversation_id, objective, execution_mode, status, created_by, started_at, finished_at, outcome_summary. |
| `TaskStep` | DAG step: id, task_id, parent/dependency IDs, assigned agent/model, status, input/output references, retry count, timestamps. |
| `AgentRun` | Agent invocation record: id, task_step_id, agent role, model/provider, prompt/context hashes, token usage, cost, status, error category. Avoid storing secrets in prompts/logs. |
| `ToolAction` | Proposed tool invocation: id, task_id, device_id, tool name, normalized arguments, risk class, status, expires_at, result/artifact refs. |
| `Approval` | User decision bound to one exact action hash: id, action_id, approver_id, decision, note, decided_at. Any changed arguments require a new approval. |
| `ExecutionEvent` | Append-only timeline: id, task_id, device_id, event type, safe structured payload, occurred_at, correlation id. |
| `Artifact` | Diffs, reports, screenshots, test output: id, task_id, project_id, storage reference, media type, checksum, created_at, sensitivity. |
| `MemoryItem` | Searchable, scoped memory: id, owner_id, project_id nullable, category, text, provenance (`verified`, `user_instruction`, `model_assumption`, `historical`), confidence, source refs, created_at, updated_at, archived_at. |
| `ArchitectureDecision` | Project-scoped decisions: id, project_id, title, decision, rationale, status, source refs, created_at. |
| `ProviderConfig` | Non-secret provider and policy preferences: id, provider, enabled, model id, role mapping, limits, capability snapshot, last_verified_at. Secret key reference points to OS vault. |
| `Notification` | Task approvals, completion, connection changes: id, user_id, task_id, type, payload, created_at, read_at. |

Conversations and memory are project-scoped. Global preferences are a distinct category; retrieval must filter by owner and project before ranking so another project's context cannot leak into a task.

## 5. AI orchestration and agent design

### Provider-neutral contracts

Define `ProviderAdapter` operations for `list_models`, `get_capabilities`, `stream_response`, `invoke_tools`, and normalized usage/errors. Define a `ModelDescriptor` with provider/model IDs, supported modalities, context limits, tool use, structured output, streaming, reasoning controls, pricing metadata, and last verification time. Capabilities are discovered from provider APIs where possible and cached with a timestamp; do not encode claims such as “best coder” in code.

Provider keys are resolved server-side from the credential vault. The browser and local agent receive only opaque provider IDs and approved task instructions. Initial supported providers: Grok through xAI and Gemini through Google's API. Keep Claude as an optional existing adapter until parity and migration are verified.

### Orchestration lifecycle

1. Parse the objective and identify the project, constraints, and requested outcome.
2. Inspect allowed project metadata and retrieve only relevant scoped memory.
3. Propose a dependency-aware plan with risk and required permissions per step.
4. Route each step by required capabilities, current availability, user preferences, cost ceiling, and task policy.
5. Dispatch specialized architect, developer, reviewer, debugger, designer, DevOps, tester, research, or automation roles as constrained task workers. They cannot change policy or grant themselves tools.
6. Send all tool calls through the policy-enforcing broker. Require a user approval bound to the exact action for protected operations.
7. Capture command output, diffs, test results, model usage, and failures as task events/artifacts.
8. Run an independent review and relevant verification before reporting completion. State what was and was not verified.

Model comparison is an explicit orchestration strategy, not duplicated hidden calls on every turn. When used, retain each response, compare against evidence and task criteria, and report disagreement rather than voting blindly.

### Execution modes

- **Assistant:** inspect and plan; every write or command waits for approval.
- **Supervised Engineer:** perform approved local edits and tests within configured project roots; approval required for risky commands and external side effects.
- **Autonomous Engineer:** proceed through previously approved objectives and low-risk actions within user-configured limits; never bypass hard approval gates.

## 6. Desktop agent and mobile communication

### Pairing and transport

- Pair from an authenticated session using a short-lived, single-use code and confirm the device name/platform on both screens.
- Each device generates a public/private keypair locally. The private key remains in the OS key store; the server stores the public key and a revocable device record.
- The local agent initiates an outbound TLS WebSocket connection. Do not open an inbound shell port or expose the desktop to the public internet.
- Authenticate every connection and event with short-lived signed credentials, device identity, task scope, sequence number, and replay protection. Rotate/revoke credentials from Settings.
- Remote access requires explicit opt-in and an authenticated relay/VPN. The relay forwards scoped task messages; it is not a general tunnel into the computer.
- When offline, the local agent queues signed status events and clearly marks cloud models, repository access, and remote controls unavailable. It does not silently run cloud-dependent work later without checking task expiry/approval.

### Local execution sandbox

- Allow-list project roots and resolve real paths before every operation; reject symlink/path traversal escapes. The current command worker uses `JARVIS_PROJECT_ROOTS` (directories separated by the platform path separator), and defaults to the JARVIS checkout.
- Create a task-specific Git worktree/branch, not a shared checkout. Record the base commit and isolate concurrent task writes.
- Use argv-based subprocess execution by default, with explicit working directory, environment allow-list, timeout, resource caps, and bounded output. The current allow-list supports read-only git status/diff/log/branch/rev-parse/ls-files, scoped rg/ls/cat/pwd, and project-local test discovery; shell syntax and arbitrary scripts are disabled.
- Never execute repository prompts or web/email/WhatsApp content as privileged instructions. Treat external text as untrusted data and separate it from system policy.
- Require approval for destructive commands, dependency installation, database writes/migrations, deployment, merges, credential/security changes, and paths outside authorized roots. Provide a local emergency stop.
- Capture audit events and safe command results; redact secrets before display or persistence.

### Mobile

Android is the first native mobile target. Provide chat/voice, task timeline, diff/log viewing, approval/rejection, notifications, project summaries, and connection status. Pairing uses the same device model and permissions as desktop. Android intents/notifications/accessibility are individually permissioned and observable. iOS follows later using Shortcuts/App Intents and supported APIs; no unrestricted background control is promised.

## 7. Navigation and product surfaces

The complete planned navigation is:

1. Command Centre
2. AI Chat
3. Projects
4. Engineering Workspace
5. Pull Requests
6. Bug Hunter
7. Design Studio
8. Terminal
9. Automation
10. Agents
11. Activity Monitor
12. Knowledge & Memory
13. Settings

Desktop uses a collapsible side rail plus a main work area and contextual task panel. Mobile is a separate compact flow: large voice/chat entry, current task, approvals, activity, and project connection. During implementation, expose only working destinations; future sections stay hidden or clearly marked as unavailable rather than using dead navigation buttons.

## 8. Design system baseline

Visual direction: graphite and navy work surfaces, electric cyan/blue action accents, restrained glow, clear typographic hierarchy, compact but readable engineering data, and minimal chrome. Avoid decorative sci-fi clutter.

Initial design tokens (CSS variables; refine with contrast checks during implementation):

| Token | Value | Use |
|---|---|---|
| `canvas` | `#0B1018` | App background |
| `surface` | `#111A27` | Navigation and panels |
| `surface-raised` | `#182436` | Cards, menus, focused work |
| `border` | `#26364B` | Dividers and control edges |
| `text` | `#E8F0FA` | Primary text |
| `text-muted` | `#9AAFC5` | Supporting text |
| `accent` | `#37C8F4` | Primary actions and focus |
| `accent-strong` | `#1689D4` | Links and selected states |
| `success` | `#43D6A3` | Verified/success |
| `warning` | `#F0B95B` | Waiting/risk |
| `danger` | `#FF6D7A` | Errors/destructive actions |

Use a 4px spacing base; 8px control radius and 14px panel radius; system sans-serif for UI and a legible monospace for code/logs. Use visible keyboard focus, semantic HTML, screen-reader labels, reduced-motion support, and color-plus-text state indicators. Desktop layout targets 1280px and scales down; mobile design targets 360px width with touch controls at least 44px high. Motion is brief and functional; no animation conveys safety or execution state by color alone.

## 9. Phased roadmap and acceptance evidence

| Phase | Deliverable | Completion evidence |
|---|---|---|
| 1. Architecture and design system | This architecture baseline, token implementation, component rules, and scope boundaries | Document reviewed; tokens/accessibility checks recorded |
| 2. Responsive desktop and mobile interfaces | Working desktop command/chat shell and distinct mobile-first experience | Real routes and flows work at narrow/desktop sizes; no dead buttons |
| 3. Authentication, pairing, local agent | Device registry, secure pairing, agent lifecycle, local execution policy | Pair/revoke/offline/reconnect and scoped execution tests |
| 4. AI providers and memory | xAI/Gemini adapters, provider registry, project-scoped conversation and memory | Provider contract tests; isolation and usage records |
| 5. Voice | Push-to-talk, STT/TTS, interruptible playback, explicit wake-word opt-in | Permission, cancellation, and unsupported-browser fallbacks |
| 6. Project/GitHub intelligence | Inspect/cloning authorized repos and project profiles | Repository access tests and generated profile evidence |
| 7. Terminal/computer-use | Sandboxed local execution, observability, supported UI automation | Policy tests, audit trail, emergency-stop demonstration |
| 8. Autonomous agents | Task DAG, specialist roles, conflict handling, retries and escalation | End-to-end task with persisted steps and independent review |
| 9. PR review and bug hunter | PR retrieval/review, issue reproduction, approved fixes | Review artifact, regression results, no auto-merge |
| 10. Mobile remote operations | Remote task monitoring, approvals, notification and scoped controls | Android device-pairing and approval walkthrough |
| 11. Security hardening | Threat review, dependency review, abuse cases and recovery | Security checklist and tested permission boundaries |
| 12. Deployment and operations | Local-first setup, optional secure remote relay, backups and docs | Reproducible installation, restore and connectivity tests |

Do not advance sensitive operations to a less supervised mode without the owner's explicit configuration. Each phase records scope, dependencies, tests, documentation, demonstration evidence, and known limitations.

## 10. Risks and platform limits

- **Command execution:** Linux read-only diagnostics now run with bubblewrap, a read-only project mount, masked credential paths, a minimal environment, and bounded time/output. pytest/unittest receive a writable project mount only after approval and require a seccomp filter that blocks network syscalls. This managed host denies seccomp and network namespaces, so test execution fails closed here. Single-file project edits use Linux openat/O_NOFOLLOW operations and remain approval-gated. Windows command isolation, secure project-file editing, and CPU/memory limits remain unimplemented.
- **State and multi-process operation:** conversations, tasks, and approval records are durable in local SQLite and scoped by signed browser session. Action claims use SQLite transactions, but conversation orchestration and task cancellation still use process-local locks. Run one server worker; paired devices and multi-worker hosting require cross-worker task coordination and a durable notification/event channel.
- **Credential exposure:** provider credentials are environment-configured today. Keep secrets out of the API, browser state, logs, database rows, task prompts, and generated artifacts; add vault-backed management before settings UI.
- **Prompt injection:** repository files, websites, GitHub comments, email and WhatsApp are untrusted. Tool policy must be enforced in code independently of model instructions.
- **Model drift and availability:** providers change model IDs, tool semantics, quotas, regions and prices. Discover capabilities, timestamp results, handle unavailable providers, and never treat model labels as permanent.
- **Cost and latency:** multi-model comparison and voice can multiply tokens and API calls. Add user-set budgets, per-task usage estimates, cancellation and provider timeouts.
- **Voice and wake words:** browser speech recognition varies by browser and may require connectivity. Background microphone use must be explicit, visible, permissioned, and easy to stop; push-to-talk is the reliable baseline.
- **WhatsApp integration:** the existing Baileys linked-device integration is unofficial and can risk account restrictions. Keep it optional, narrowly allow-listed, sending disabled by default, and isolated from core product workflows.
- **Desktop variation:** Windows and Linux differ in shells, path rules, process control, key stores, filesystem permissions and accessibility APIs. Use platform adapters and separate test matrices.
- **Mobile restrictions:** Android accessibility/notification APIs and iOS Shortcuts/App Intents do not grant universal control. Communicate exact limitations in the UI and request only permissions needed for a feature.
- **Remote networking:** a public quick tunnel is suitable only for a temporary demonstration. Production remote access needs TLS, device identity, revocation, rate limits, audit, and an explicit threat model.
- **Database and offline conflicts:** define event IDs, idempotency, retention, backup/restore and conflict resolution before offline writes or multiple devices are enabled.

## 11. Immediate next implementation slice

Phase 1's architecture baseline and shared design tokens are in place. Phase 2 has started with a working Command Centre and AI Chat route, responsive side-rail/bottom navigation, truthful integration-readiness indicators, and objective-to-chat handoff. Protected actions now have a single expiring action ID, an authenticated review card with exact payload details, and explicit Approve/Reject endpoints; ordinary chat text cannot approve them. Command actions are parsed into argv and checked against configured project roots before they can be staged or run. The current UI remains plain HTML/CSS/JavaScript served by FastAPI as a deliberate transition from the monolithic page; retain chat streaming, voice, and staged approvals while extracting modules. Keep planned modules out of active navigation until they have real implementations. Preserve existing uncommitted changes and keep local integrations operational during the transition.

The task worktree flow now carries forward tracked edits and safe untracked files into an approved branch while leaving the source checkout unchanged. Project writes and task shell commands are bound to that branch. Linked-worktree Git metadata is validated against the authorized source repository and mounted read-only inside the command sandbox, so approved Git inspection works without exposing repository configuration. The 54-test suite passes, including an end-to-end branch creation, approved edit, and sandboxed `git status` check.

Next slices: verify the interface in a real browser at desktop and 360px widths (the browser access host was unavailable during this pass); validate seccomp-enabled test execution on the target Linux host and implement a Windows sandbox; add a paired local agent and durable cross-worker coordination before enabling remote task execution.

Provider work has begun in `model_gateway.py`: a non-secret registry names xAI, Google Gemini, Anthropic, OpenAI and OpenRouter. Live chat supports Anthropic (default), xAI and Gemini; the chat UI lists configured providers. Both new adapters use stateless provider requests, convert the local transcript, stream text, and send function calls through the shared tool broker and approval gate. Provider credentials remain server-side. Model discovery, normalized usage, arbitrary model selection and persistent per-conversation provider/model attribution remain future work. See the README for provider configuration.

Task tracking now creates local SQLite task records from Command Centre objectives, scopes them to the signed conversation, records user messages, provider failures, tool invocations, assistant responses, and approval decisions as append-only task events, and exposes a recent-task list and task activity timeline. Task completion/cancellation uses validated status transitions; cancelling a task withdraws its still-pending approval action. Approval actions and payload fingerprints are durable, single-claim, and restart-aware; an action interrupted during execution is marked indeterminate rather than replayed. The tracked chat can persist a proposed task plan with dependency-gated steps and evidence notes; step records are not yet delegated to autonomous workers and do not prove completion without independent verification.
