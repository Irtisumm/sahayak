# Sahayak V2 — Master Plan
Version 1.1 | Owner requirements consolidated on 19 December 2026 | Seven-repository integration decision added

## 1. Mission and scope

Build one personal autonomous AI assistant that Jahid can direct in ordinary Bengali, English or Banglish. It should understand the goal, choose appropriate models and tools, execute real work, validate the result, retain relevant context and deliver useful results. It should remain usable without a running laptop.

The five primary roles are personal assistant, coding agent, browser agent, research agent and business assistant. Existing document generation, scheduling, calculator, memory, skills, MCP and other working capabilities remain available to support those roles. This is an application and integration project using existing AI providers. Model training and a custom mobile application are outside scope.

Use the original Telegram identity @Amar_sahayak_bot. Reuse the currently deployed Sahayak core, Railway production service, Hermes workers, database, provider bridge, tools and existing infrastructure. Official Hermes Mobile, Desktop and Webapp are planned additional interfaces. WhatsApp is optional if practical. Each interface must reach the same logical Sahayak assistant, authorization state, workspaces and relevant memory. Do not create a second permanent assistant or a disconnected memory store.

## 2. Starting point and evidence

The owner provided reports of an existing Phase 6 cloud migration and live production operation on Railway sahaya-prod. Reports identify the production bot, persistent SQLite data, Token Harbor qwen3.7-flash via the existing bridge, isolated Hermes workers, a MCP tool adapter, progress notifications, semantic chat/tool/hermes_task routing, document generation, scheduling and backup/rollback rehearsals. The last reported deployment is ff9a8bf9-0c75-4add-8e7c-83bad4f8d537.

The main gaps are reliable task completion, persistent development projects, production-quality browser interaction, source-grounded research and continuity across clients. The university-report incident established a real failure in Hermes source retrieval and artifact handling. ZCode subsequently compiled and delivered a PDF separately and deployed partial-result handling. This delivered the requested file but did not establish autonomous end-to-end research success. Previous website, Python, spreadsheet and scheduler demonstrations are useful evidence of components and basic tasks. They do not establish every advanced workflow.

Treat historical reports as starting evidence, not independently audited source code. Before changing the running service, inspect the current working tree, deployed revision, runtime and existing tests. Reuse prior work. Do not repeat broad acceptance campaigns that already have sufficient evidence.

## 3. Owner-approved operating behavior

- Understand intent semantically with relevant conversation and project context. Handle ordinary conversation and lightweight tools directly. Choose the agent execution path for substantial work.
- Start routine work promptly. For a major task, provide a short plan and proceed independently within the owner's authorization. Ask only for material information, necessary decisions, credentials or approval for external effects. Incorporate follow-up instructions without forcing the owner to restart a project.
- Maintain responsiveness during long work. Allow the owner to obtain status, amend instructions, pause, resume or cancel. Give useful progress updates at meaningful milestones. An update failure must not falsely mark the task failed.
- Use existing tools and frameworks first. Integrate or extend them where needed. Build custom components only to close demonstrated gaps. Prefer genuine tool execution and validated outputs over capability claims.
- Prepare code, local artifacts, forms and research independently. Ask for approval before creating an external account, submitting a form, sending a communication, publishing a deployment, making external changes or spending money. Approval identifies the action and relevant destination/content; do not repeatedly request approval for the same already-authorized action. Reconfirm if the action materially changes.
- Provide truthful outcome status and sources. A partial result is useful if clearly labeled. A valid file is not proof that all requested work succeeded. Never manufacture citations, claim an unperformed action, or disguise ZCode's manual intervention as autonomous Sahayak execution.
- Restrict access to the owner. Preserve current permissions, contained tool execution, credential isolation and all existing safety controls. Support secure owner-assisted authentication when a site requires it. Do not bypass CAPTCHA, site access controls or anti-abuse restrictions.

## 4. Delivery roadmap

Work in stages in the order below. Within a stage, run independent workstreams in parallel. Prioritize substantial owner-visible functionality and the shortest reliable route to completion. Release validated improvements incrementally to avoid another all-or-nothing sprint. Move to the next stage when the main practical capabilities are usable and unresolved issues are documented; defer unrelated polish. Keep the production assistant available where possible.

### Stage A (Phase 7A) — Practical execution first (current priority)

Focus on task reliability, coding, browser automation and research. Apply the Stage A entries in Section 9 to the existing workstreams once the lead has reviewed the current ZCode milestone. Six specialists are the preferred maximum for this stage, using compatible subagent models and a quick launch probe. Each receives the current relevant interfaces, clear deliverables and non-overlapping file ownership. The lead coordinates shared contracts, integration and deployment. If a specialist cannot run, continue the assigned work with available capacity.

| Workstream | Deliverables and practical evidence |
| --- | --- |
| 1. Task Runtime and Recovery | Durable task records with status, progress, checkpoint/output references and retry/resume semantics. Preserve workspace and verified partial outputs across worker exit, restart and budget exhaustion. Support new instructions, pause/resume/cancel and responsive control messages even while work runs. Prevent duplicate external effects and duplicate delivery. Demonstrate interruption and restart of a useful task and correct resumption. |
| 2. Coding and Persistent Projects | Reuse Hermes coding, terminal and file tools with an owner-scoped persistent project workspace and isolated execution. Support HTML/CSS/JavaScript, React and other frameworks as requested, backend development and mobile project source. Build actual files, run and test code, validate artifacts and produce a viewable preview where supported. Preserve versions and support follow-up edits in the same project. Provide source/downloads; require approval for external deployment. Demonstrate a functional responsive site and a subsequent change to the same codebase. |
| 3. Browser Automation | Inspect and enable suitable existing Hermes browser/automation or MCP integrations. Provide real navigation, page inspection, structured extraction, authorized scraping and form filling in a contained browser. Preserve scoped authenticated sessions when appropriate and support user-assisted login/verification. Preview external effects and require approval before account creation, submission or external changes. Demonstrate gathering data from a real permitted public website and preparing a form without submitting; validate approval-controlled submission on an appropriate test surface. |
| 4. Research and Evidence | Use actual web search and retrieval, preferably authoritative/primary sources. Plan large tasks into independent source checks, persist source evidence with full URLs and access dates, verify subject and claim relevance, reject empty/wrong/blocked pages, report gaps and compile the requested artifact. Avoid repeatedly fetching failed pages. Resume using verified findings. Demonstrate an owner-relevant multi-source research task completed by Sahayak and deliver its source-backed output through Telegram. |
| 5. Hermes and Context Integration | Reuse native Hermes tools, skills, MCP and delegation where compatible. Close necessary wiring gaps so semantic task routing reliably discovers and invokes the appropriate existing tools and worker capabilities. Use owner/project context and truthful capability descriptions. Protect current memory integrity, tool policy and model/provider restrictions. Coordinate with the runtime and browser specialists; do not start Mobile Gateway work yet. |
| 6. Independent QA | Review the actual user flows and changed contracts, including failure/cancellation/restart, permission enforcement, budget enforcement, memory isolation and file validation. Use focused tests and small targeted real acceptance runs, preferably existing fixtures and owner tasks. Verify evidence and report defects with their impact. No manual report generation as a substitute for the autonomous research demonstration. |

Stage A practical completion evidence:
- Responsive normal chat and control messages while a long task is running.
- One real functional coding project, runnable/tested, previewed where supported, then updated in place by a follow-up instruction.
- One real browser data-extraction workflow and safe approval-controlled form workflow.
- One real multi-source research report generated and delivered by Sahayak, with relevant official URLs or other appropriate primary sources.
- Preserve/recover work after an interruption. Cancellation stops further work within the supported execution boundary and prevents unintended pending external actions.
- Existing production features, owner data and accounting remain intact.

Use actual outcomes to prioritize fixes. If a required capability is blocked by an external service, clearly report the specific limitation and continue other authorized work. Do not claim complete acceptance for an unproven capability.

### Stage B (Phase 7B) — Shared interfaces and durable intelligence

Begin after Stage A's practical workflows are usable. Carry forward the Stage B entries in Section 9 for memory, skills, diagrams and defensive security. Use five or six specialists only where independent tasks justify parallel work.

1. Inspect the pinned Hermes version and official supported Gateway/Mobile/Desktop/Webapp connection contracts. Evaluate the current isolated worker architecture and a compatible integration without undermining containment. The official app connects to a persistent Hermes Gateway, while Sahayak currently invokes sandbox workers through its core. Direct compatibility is not assumed. Prefer a supported connection and reuse the current runtime.
2. Integrate official Hermes Mobile, Desktop and Webapp where feasible. Authenticate the owner, keep remote access secure and map all supported messages to the same logical Sahayak tasks, memory, artifacts, permissions and provider budget. Do not expose a raw unrestricted model or terminal endpoint. Do not enable a second production Telegram poller. Preserve Telegram as the primary working path. Verify cross-client continuity with a small real task when a compatible device/client is available.
3. Extend durable project context and relevant personal memory where Stage A did not already provide it. Recall pertinent earlier research, files, decisions and preferences. Keep separate owner-level and project-level context, and avoid leaking unrelated context into model prompts.
4. Reuse Hermes native skills where available. Learn candidate procedures from actual completed work, validate their inputs, steps, outputs and allowed permissions before promotion, version promoted skills, support disable/rollback and evaluate genuine reuse. Record failures in a way that guides later work. Learning must not silently grant permissions, rewrite trusted code or train a new model.
5. Keep credential storage separate from conversational memory. Allow owner inspection, correction, scoped forgetting and deletion of remembered information. Preserve existing verified suppression/forgetting behavior. Keep scheduled work, files and backups durable and owner-scoped.
6. Evaluate WhatsApp only if a supported integration is feasible within the owner's approved costs and security model. It is optional and must not block Telegram or official-client improvements.

### Stage C (Phase 7C) — Personal and business workflows

Use the now-proven general agent capabilities for owner-selected real work. Develop these in parallel as useful.

- Personal assistant: goals, tasks, reminders, schedules, relevant context, concise progress and proactive updates at approved times.
- Research and education: Germany master's applications, source-backed research, documents and application preparation. Require owner approval before submissions.
- Amazon Wholesale business support: supplier and brand research, product analysis, profitability spreadsheets, inventory and related business tasks. Use verified sources and inputs, identify assumptions and missing data. External communications, purchases, account changes and submissions require owner approval.
- Coding and production workflows: progressively more complex websites, software and mobile projects, continuing existing workspaces, testing and approved deployment.
- Improve from genuine use: collect meaningful failure evidence and owner feedback, prioritize recurring high-impact defects, and add validated reusable skills. Do not hardcode one-off examples or create an independent assistant for every domain.

## 5. Memory, learning and storage contract

Retain relevant personal information, preferences, education, goals, instructions and decisions. Automatically capture useful facts with provenance; seek clarification for uncertain, conflicting or highly sensitive information. Support explicit remember, correct, forget and inspect. Store ongoing project history, workspaces, artifacts, verified research and progress independently per project and scope retrieval to the current task. Use the existing memory and storage mechanisms where possible. Ensure persistent workspaces do not expose credentials, system files or unrelated project content to a worker.

Keep passwords, API keys, session secrets and OAuth credentials in appropriate protected storage, never raw conversational memory or ordinary logs. Do not print or deliver credentials in generated artifacts. Separate test/synthetic data from real owner state. Preserve backups and restore documentation throughout.

## 6. Models, cost, cloud and access

Use a configurable Primary Provider, initially the existing Token Harbor configuration, and one or more explicitly owner-approved Backup Providers. Reuse the current provider interfaces. Preserve Ollama/Gemini or other supported routes where they already work, but avoid accidental fallback to unavailable laptop services or unapproved providers. A model can be selected by explicit configuration for a suitable workload. The assistant must not buy subscriptions or enable paid infrastructure automatically.

Keep the same authorized aggregate inference accounting across all callers and clients, including retries, subagents and tool loops. Existing rolling limits remain unchanged until the owner deliberately changes them. Provide an owner-controlled way to inspect and adjust the request, input-token, output-token and cost limits. Keep current accounting and authorization records, enforce limits before transmission, show usage, and never silently reset or raise a cap. Treat provider-side quotas and hosting expenses separately.

When a rolling limit is reached, preserve work, inform the owner, and automatically resume when authorized capacity returns, provided the task has not been cancelled and its approval remains valid. Do not bypass the limit by switching providers or restarting.

Keep current Railway hosting while it works within available resources and approved costs. Monitor actual CPU, RAM, storage, Sandbox usage, plan eligibility and trial/plan expiry. Prepare continuity before credit or plan expiration. Reuse optional Cloudflare/Beacon services when the benefit is demonstrated; do not require them to complete Stage A. Evaluate low-cost or free alternatives only when needed. No new paid service without approval. Maintain verified backups, portable persistent data and a practical rollback path. Do not create unnecessary projects or delete existing resources, owner data or unrelated credentials.

## 7. Working agreement for ZCode

- The lead owns the execution plan, shared contracts and production integration. Probe compatible subagents and delegate 5–6 independent workstreams for large stages. Set clear exclusive file ownership, dependencies and completion conditions. Subagents work against the same constraints and approved budget. Do not mistake concurrent progress reports for final evidence.
- Start with a concise current-state gap check against this plan. Reuse working components, tests, worker checkpoints and configured services. Focus on changes that enable real work. Avoid design-only sprints, speculative rewrites, repeated comprehensive tests without a relevant need and unrelated small fixes that block practical progress.
- Preserve and operate within the owner's existing permissions. Resolve routine implementation choices internally; ask only for necessary access, decisions or approval. Do not expand scope automatically.
- Verify changed paths with focused regression and realistic acceptance. Use full integration regression when the change warrants it, especially shared persistence, security or runtime contracts. Validate deliverables by actually opening/running/building them as appropriate. Report evidenced pass/fail/partial and any open defect. Do not treat a test count or a successful deploy status as proof of a user's workflow.
- Use versioned release checkpoints, safe production deployment, explicit Railway project/environment/service targeting and rollback. Maintain only one production poller. Do not publicly push personal source, data or secrets.
- Provide one consolidated report per meaningful milestone: working user-visible capabilities; evidence and example artifact; unresolved blockers and next targeted work; actual API/hosting usage and runtime health. Keep regular development updates concise. Keep the bot available during development and prioritize restoring it after regressions.

## 8. First execution instruction for ZCode

Read this plan and retain it as the authoritative owner-approved requirements in the private project documentation. Continue from the actual current production state.

Start Stage A only. Launch the six defined workstreams in parallel where independent. Establish the common Task Runtime, workspace, browser approval, research-evidence and provider-budget interfaces early, then implement and integrate the needed capabilities. Make small verified deployments as useful. Prioritize a real completed coding project, browser workflow, source-backed research result and durable task recovery. Preserve all existing capabilities, data and authorization limits. Do not begin Stage B merely to add another interface before Stage A's main workflows work.

Carry forward this plan to later stages, applying the owner's current decisions and measured evidence. Ask the owner about actual missing information or material permission changes. Do not invent a new roadmap on each report.

## 9. Approved open-source resource integrations

The owner wants to benefit from all seven resources below, using them to avoid duplicated engineering effort and improve real task outcomes. This adds resources to the existing roadmap. It does not replace the Stage A/B/C priorities, authorize new spending, or authorize a rewrite or public push. The original assistant, production data, existing tools and permissions remain in place. All seven remain tracked even when particular components are deferred.

| Repository | Stage and owning workstream | Intended use and integration boundary |
| --- | --- | --- |
| [browser-use/browser-use](https://github.com/browser-use/browser-use) | A — Browser Automation / Hermes | Real browser workflows, navigation, authorized extraction and form preparation. First exercise Hermes's native browser toolset in the existing worker. Reuse Browser Use's library, browser components or supported adapter where they close a real gap. Use contained execution and the existing owner approval gate. The source library is MIT-licensed; hosted browsers may cost extra. Browser-domain restrictions or secret redaction alone are not a sandbox. |
| [rohitg00/agentmemory](https://github.com/rohitg00/agentmemory) | B — Memory / Coding | Evaluate the documented Hermes integration for persistent, scoped project experience, recall and continuity. Confirm the pinned Hermes version and storage requirements. Apache-2.0. Keep the existing SQLite records authoritative during evaluation. |
| [K-Dense-AI/scientific-agent-skills](https://github.com/K-Dense-AI/scientific-agent-skills) | A — Research / Hermes | Adopt selected citation management, literature review, critical thinking and research procedures. Review each skill's license, dependencies and optional API usage before enabling it. The repository is MIT-licensed, but individual skill licenses can differ. For non-academic research, verify relevant primary sources through the approved search and browser tools. Use selected offline guidance where possible; no unapproved paid search APIs or extra models. |
| [cathrynlavery/diagram-design](https://github.com/cathrynlavery/diagram-design) | B — Skills / Coding | Adapt the portable diagram design skill and relevant templates for professional flowcharts, architecture visuals and research reports. Test HTML/SVG outputs and optional rendering dependencies. MIT. |
| [mukul975/Anthropic-Cybersecurity-Skills](https://github.com/mukul975/Anthropic-Cybersecurity-Skills) | B — Skills / QA | Select reviewed defensive security, secure coding, dependency and configuration review skills for the owner's authorized systems. This is a community project independent of Anthropic. Apache-2.0. Preserve existing safety and tool-access boundaries. |
| [walkinglabs/awesome-harness-engineering](https://github.com/walkinglabs/awesome-harness-engineering) | A — Task Runtime / Coding / QA | Use the curated engineering patterns to improve checkpoints, resumable jobs, bounded parallel agents, handoffs, output verification, and context efficiency. Select only the techniques that close measured gaps; the collection itself is CC0-1.0 and is not a standalone runtime. Check licenses separately for any linked implementation adopted. |
| [volcengine/OpenViking](https://github.com/volcengine/OpenViking) | B — Memory / Knowledge | Evaluate its Hermes integration and hierarchical context retrieval for project files, verified research and skills. The server is AGPL-3.0; component licenses vary, including Apache-2.0 SDKs. Review integration and distribution obligations. Self-hosting introduces service, embedding and vision-model requirements; measure resources and provider support before approval for deployment. |

### 9.1 Integration acceptance and continuity

- Treat a repository as a resource, not a requirement to install every package, tool or skill. Select compatible components from all seven, documenting what is adopted, deferred, or unnecessary and why. Do not discard a resource silently.
- Pin reviewed versions or commits and record provenance, license, installation/dependencies, resource and API usage, compatibility with the actual worker, targeted acceptance evidence, and rollback. Inspect third-party instructions and code before executing them; do not give imported skills unrestricted authority or disclose secrets.
- Compare AgentMemory and OpenViking using existing project-recall and forgetting workflows. Use complementary functions only where they improve results without duplicate truth stores, stale retrieval, broken deletion or avoidable overhead. Keep existing authoritative records and backups intact. Additional services or providers need the owner's existing authorization.
- Reuse one provider bridge and the aggregate owner-controlled limits across all new integrations. Any budget pause preserves work and resumes when authorized capacity returns. External effects still require the established approvals.
- Prove improvements with representative actual owner workflows from Stage A. A successful installation, test count, or synthetic demo alone does not establish the intended end-to-end capability.

### 9.2 Immediate coordination with ZCode

Allow the current development milestone to finish. Do not restart parallel agents merely to add this list, repeat their work, or start Stage B early. Review ZCode's next consolidated report against the existing acceptance criteria, using the latest local development tree and deployed revision. The previously inspected public GitHub main branch contained an older MVP README and lacked newer production routing and model bridge files.

At the next milestone, pass the updated master plan to ZCode and ask it to identify which Stage A capabilities are already implemented, which of the approved resources can close remaining gaps, and which work remains. Delegate independent workstreams as defined in Section 4, preserve existing progress, and proceed with the smallest useful compatible integrations. Report actual deliverables, run/preview/source evidence, failures and recovery, and any genuine compatibility or cost blocker. Carry all seven resource decisions into later milestone reviews.
