# ADR-0019: Entity Lifecycles as Metadata; Workflow Orchestration Stays in the Apps

## Status
Accepted (2026-12-06)

## Context

`docs/VISION.md` listed "Composable Agent Workflows" as a planned capability: workflow definitions as metadata that chain agents, user decisions and conditionals (the `Fund Task` YAML sketch). MF-012 was opened to design it.

Three things that build on MetaForge lean on some idea of workflow:

- **Engram.** Campaigns run for weeks. Slices move through open, in progress, finished, finished with exceptions and reopened. Finalization is gated by campaign-type policy. Delivery has its own status, and a failed delivery never reverses finalization. Every transition lands in an append-only activity log. Agents run interviews, and review and approval sit on top.
- **Org-Aware AI.** Processes are *described*, not executed: process nodes with an owning team, part-of and depends-on edges.
- **PMADS 4 (a possible rewrite).** The legacy product's Task Approval Templates show what real approval routing looks like:
  - Templates are organization-scoped **data** that admins maintain, not developer metadata. A mission default overrides the organization default.
  - Three strategies: single approver required (any one of several), all approvers required (parallel sign-off), and multi-step (sequential, each step with its own action and notification preference).
  - Approvers resolve dynamically (for example "the task's preparer"). Alternate approvers can act for the primary.
  - Steps are **copied onto the task** when it is created, so later template edits never change tasks already in flight.
  - Users change the route on one task: they append steps from any template, reset and re-initialize it, or edit and remove individual steps. A rejection can roll the route back to an earlier step.
  - The task's approval status is read-only in the UI because the route sets it.

Two different things are being called "workflow" here:

1. **A lifecycle on an entity.** Which states a record can be in, which transitions are allowed, who can fire them, what must be true first, and what happens after. This is a property of the entity, as much as its fields and validation rules are.
2. **Orchestration and routing.** Sequencing work across people and agents, routes that differ per record and change at runtime, timers, reminders and escalation, and agent invocation.

The second kind is where requirements diverge from one app to the next. PMADS's routing alone has three strategies, dynamic approver resolution, delegation, per-record route edits and rollback, and none of it lines up with how Engram assigns and finalizes slices. A single generic engine would either be too weak for both or become a BPMN-sized product of its own.

### Terminology

In this ADR, a **lifecycle** is a state machine declared on an entity. That is a different thing from the *save lifecycle* of ADR-0003 and ADR-0009 (defaults, validation, hooks, persist), which the code implements as `EntityLifecycle`. A transition runs through the save lifecycle when it persists. The implementation should name its classes so the two are not confused (for example `StateLifecycle` or `TransitionService`, not another `*Lifecycle` beside `EntityLifecycle`).

## Decision

### 1. MetaForge owns entity lifecycles, as metadata

An entity can declare one or more named lifecycles. A lifecycle names the status field it controls, its states, its initial state, and its transitions. A transition can declare:

- `from` (one or more states) and `to`
- `roles` allowed to fire it (ADR-0010), and which actor kinds may (user, system, agent)
- a `guard` written in the expression DSL (ADR-0002). Guards may read related records and configuration data, so an app can drive them from its own policy records instead of hard-coding state lists.
- a validation ruleset that must pass (ADR-0001)
- `effects` that run as hooks (ADR-0009)

Illustrative shape (the exact schema is left to the implementation design). `roles` uses the ADR-0010 hierarchy, and record-relative actors such as "the task's preparer" are expressed as guards over `context`; whether lifecycles need named record-relative actors is a question for the implementation design. The approval guard uses the server-only `count()` function from ADR-0002, which has no collection predicates such as `all()`:

```yaml
lifecycles:
  approval:
    field: status
    initial: draft
    states: [draft, submitted, approved, rejected]
    transitions:
      - name: submit
        from: draft
        to: submitted
        roles: [user]
        guard: "preparedBy == context.userId"
      - name: approve
        from: submitted
        to: approved
        roles: [manager]
        guard: "count('ApprovalStep', {'taskId': id, 'status': 'pending'}) == 0"
        effects: [notifyPreparer]
```

The framework then guarantees:

- **A lifecycle field changes only by a transition.** Generic create and update reject direct writes to it, and forms render it read-only.
- **Every transition is logged.** Entity, record, lifecycle, transition, from, to, actor and actor kind, timestamp and context, in an append-only log the framework owns.
- **Transitions are exposed** through the API and MCP, together with "which transitions can this actor fire on this record now", so a UI or an agent never guesses.
- **Several lifecycles per entity** are allowed and independent (for example collection status and delivery status).

### 2. Workflow orchestration and approval routing are out of scope

MetaForge does not provide a workflow engine, step definitions, approval templates, routing strategies, timers or agent orchestration. Apps build these as domain code and domain entities on top of lifecycles, hooks and the transition log. PMADS approval templates, for example, would be ordinary entities in the PMADS app: a template, its steps, and per-task approval records, each step with its own small lifecycle, and the task's status driven by a guard over its steps.

### 3. Revisit only on evidence

If two or more apps have been built this way and their orchestration code turns out to have the same shape, extract the common part then, from working code. Until then, no generic workflow abstraction.

## Consequences

### Positive
- Lifecycles fit the existing metadata model: AI can author and check them like fields and validation rules, and they reuse the DSL, roles and hooks.
- Every app gets an audit trail of state changes without writing one.
- Apps keep full control of their own workflow semantics. MetaForge doesn't have to predict them.
- Org-Aware AI can read declared lifecycles as process descriptions of the apps that declare them.

### Negative
- Each app writes its own orchestration and routing code, and some of that will look alike across apps.
- Behaviour that lives in app code is less visible to AI configuration than metadata would be.

### Risks
- Guards over child records (the parent is approved when all of its steps are) can get slow or awkward on large child sets. Keep guards to what the DSL can evaluate in one query.
- Long-running records whose lifecycle definition changes mid-flight need a rule. The default is that existing records keep their current state, and transitions use the current definition. An app that needs pinning (as PMADS pins routes by copying them) does it in its own data.

### Alternatives Considered
- **Workflow definitions as metadata (the VISION.md `Fund Task` sketch).** Rejected: real routing needs (PMADS) are per-record, data-driven and editable at runtime, and they differ too much between apps to fit one schema.
- **Adopting an engine (Camunda/Flowable, Temporal, AWS Step Functions).** Rejected for the framework: each would own the execution model and add heavy infrastructure, against monolith-first. An app may still use one.
- **Hierarchical statecharts.** Rejected: hard to read and hard for AI to author reliably. Guards over child state cover the composite cases seen so far.

### Dependencies
- ADR-0001 (validation), ADR-0002 (expression DSL), ADR-0009 (hooks), ADR-0010 (auth and roles)

### Supersedes
- The "Composable Agent Workflows" section of `docs/VISION.md` (rewritten alongside this ADR). Tracked as MF-012.
