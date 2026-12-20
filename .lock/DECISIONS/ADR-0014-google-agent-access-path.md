# ADR-0014: Google agent access path — decide before 1 February 2027

**Status:** Proposed (the owner has not decided) · **Date:** 2026-12-20 · **Deciders:** project owner

## Context

On 2026-11-25 Google published "Built for trust and control: Powering the next wave of AI agents across Google Workspace and Google Cloud" (https://cloud.google.com/blog/products/identity-security/deploying-agents-safely-in-your-enterprise). A research helper read it on 2026-12-13. The quotes below come from that read; re-check them against the page before relying on them [UNVERIFIED]. The post says:

- "AI agents must use Workspace MCP servers or the Workspace CLI rather than existing REST APIs. Technical enforcement begins on February 1, 2027."
- "Agents connecting to Workspace must use dedicated OAuth client IDs", with usage quotas; "billing begins on April 1, 2027".
- "traditional apps continue to run on existing REST APIs", and the MCP servers "reject non-agent OAuth clients".
- "MCP servers and the CLI enforce explicit user confirmation before agents send email, change Drive sharing permissions, or make bulk edits."

**What the post does not say.** It never defines "agent". It says only that admins and users "need to tell an AI agent apart from a traditional app or a person". It talks about Google Workspace; whether consumer `@gmail.com` accounts, Testing-mode projects and Personal-mode projects are covered was not checked. The AI tools addendum (https://workspace.google.com/terms/ai-tools), linked from the post, was not read and may define the term.

**How OneBox uses Google today** [BUILT], from the code on 2026-12-20:

- Every call is REST through `googleapiclient`. Ten modules import it: `agents.py`, `server/agent_tools.py`, `server/integrations/gmail.py`, `server/integrations/google.py`, `server/routes/agent_router.py`, `server/routes/google_mail.py`, `server/services/credentials.py`, `server/services/mailbox.py`, `server/services/setup_google.py` and `tools/llm_tools.py`.
- **Model-triggered calls.** The interactive Gemini agent runs `get_calendar_events` (read), `create_draft` and `mark_as_read` itself over REST. The last two are tier A ([ADR-0013](ADR-0013-approval-tiers.md)).
- **Ledger-executed calls.** Sends, replies, events and tasks are proposals. The ledger runs them over REST only after a person approves ([ADR-0001](ADR-0001-approve-first.md), [ADR-0010](ADR-0010-approval-and-execution-protocol.md)).
- **Background reader.** Application code fetches new mail over REST and hands the text to a model that has no tools ([ADR-0007](ADR-0007-zero-tool-reader.md)).
- **Direct mail routes.** The `/mail` routes call REST as the signed-in user with no model involved. They are a separate known gap, listed in [THREAT_MODEL.md](../THREAT_MODEL.md).
- **One consent.** A single sign-in asks for `gmail.modify`, `calendar`, `tasks` and `userinfo.email` (`server/services/credentials.py`).

So some OneBox calls are clearly made by a model, some are made by code after a person approved, and some are made by code alone. Google's wording does not say where the line falls. If the model-triggered calls make OneBox an "agent", the integration could stop working on 2027-02-01 with little warning.

## Decision

[PROPOSED] Do not change the Google access path yet. Do these four things instead.

1. **Get the answers, by 2027-01-15.** The owner reads the AI tools addendum and Google's Workspace MCP and CLI guide, then records the answers in this ADR:
   - a) Does an app whose model calls Google tools count as an agent?
   - b) Does an app whose model only proposes, with code executing after a person approves, count?
   - c) Are consumer Gmail accounts, Testing-mode projects and Personal-mode projects covered?
   - d) Is a dedicated OAuth client required, and can one project hold both an agent client and a traditional client?
2. **Put all Google access behind one module,** whatever the answers are. This is task 2.2 in [TASKS.md](../TASKS.md) (`GoogleConnector`). Then the access path is one module's decision, not ten modules' decision.
3. **Pick the path from the answers:**

   | Answer | Path |
   |---|---|
   | OneBox is a traditional app | Stay on REST. Record Google's wording here, and re-check on 2027-04-01 when billing starts. |
   | Only model-triggered calls count | Move the reads, drafts and mark-as-read to the Workspace MCP servers or CLI behind the connector, with a dedicated OAuth client. Keep ledger writes on whichever path Google allows. |
   | All Google access counts | Use MCP or CLI for everything behind the connector. Re-prove `reconcile()` through its read tools first ([ADR-0003](ADR-0003-native-connectors-mcp-generic.md)); if a unique-marker search is not possible, that path ends in "needs checking" and the docs must say so. |
   | Consumer accounts are out of scope | Record that, and plan for the rule to reach them later. |

4. **Keep one approval authority.** If Google's servers also ask for confirmation, OneBox's hash-bound ledger approval stays the authoritative one. Do not add a second prompt for the same action without deciding which one counts.

Until the owner decides, no document may claim that OneBox is outside Google's agent rule.

## Options considered

- **A. Stay on REST and argue "traditional app":** no work now. The argument rests on a term Google has not defined, and enforcement may arrive with little notice.
- **B. Move everything to MCP or CLI now:** safe against the rule. It is rework before the facts are known, adds Google's quotas and billing (price not found), and may weaken reconciliation.
- **C. Get the answers first, and consolidate Google calls either way (proposed):** costs one reading session plus task 2.2, which is planned anyway.

## Trade-offs

Solves: no surprise break on 2027-02-01, and a single place to change the path. Worsens: task 2.2 may need to move ahead of phase 1, which is a scheduling choice for the owner; this ADR does not change TASKS.md. Revisit when: Google defines "agent", moves the dates, or answers question c) in writing.

## Consequences

The connector contract in [ARCHITECTURE.md](../ARCHITECTURE.md) section 6 and step 5 of the playbook in [CONNECTORS.md](../CONNECTORS.md) become the way to change the path. [RESEARCH_EVIDENCE.md](../RESEARCH_EVIDENCE.md) section 5 (Google platform constraints) was written on 2026-11-03 to 2026-11-07, before the post, and does not mention it. Microsoft was not researched for an equivalent rule.

## Action items

1. [ ] Read the AI tools addendum and the Workspace MCP and CLI guide, and answer questions a) to d) above.
2. [ ] Re-check the quotes in the Context against Google's page.
3. [ ] Decide whether task 2.2 moves ahead of phase 1.
4. [ ] If wanted, add a threat-model row: "a provider policy change cuts off API access".
