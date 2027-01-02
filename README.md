<p align="center">
  <img src="assets/logo.png" alt="Genealogy Agent" width="200" />
</p>

<h1 align="center">khonliang-genealogy-example</h1>

<p align="center">
  LLM-backed genealogy research tool — example project demonstrating <a href="https://github.com/tolldog/ollama-khonliang">ollama-khonliang</a> as a dependency.
</p>

This is a **showcase application** that exercises most of khonliang's feature set: multi-tree management, cross-tree matching with a dedicated MatchAgent, consensus voting, debate orchestration, personality-driven routing, knowledge management, self-evaluation, research coordination, and MCP server exposure.

## Features

### Core

- **GEDCOM parser** — loads standard genealogy files (2,067 persons, 605 families tested)
- **Multi-tree forest** — manage multiple named GEDCOM trees with qualified xrefs, tree switching in the web UI
- **Cross-tree matching** — heuristic scoring (name/date/place/family) + LLM-backed MatchAgent evaluation
- **GEDCOM import/export** — import with agent-driven sanity checking, export back to GEDCOM 5.5.1
- **Merge engine** — merge matched persons across trees with configurable strategies (prefer_target, prefer_source, merge_all)
- **4 LLM roles** — researcher, fact checker, narrator, match agent with strict grounding rules
- **Intent classifier** — LLM-based skill detection with compound intent support
- **Query parser** — natural language to structured filters ("men from Ohio before 1920")
- **Model routing** — complexity-based model classification per query (model escalation to larger tiers can be enabled via per-role config)
- **Session context** — multi-turn coherence via `contextvars` (async-safe per WebSocket connection)
- **Config-driven** — YAML config for ports, models, themes; env var overrides

### Research

- **Web search** — DDG + Google + Bing in parallel with relevance filtering
- **API engines** — WikiTree and Geni.com searched alongside web engines
- **Research pool** — threaded researchers with background task queuing and priority
- **Research triggers** — `!` commands and implicit research on LLM uncertainty

### Knowledge

- **Three-tier knowledge** — axioms (immutable rules), imported (user documents), derived (agent-built)
- **Triple store** — semantic (subject, predicate, object) facts with confidence decay
- **Librarian** — auto-indexes responses, quality assessment, conflict detection

### Quality

- **Self-evaluation** — validates responses against tree data; flags date mismatches, wrong relationships, speculation, and uncertainty
- **Consensus voting** — when self-eval finds high-severity issues, all 3 roles vote on response quality (approve/reject/defer)
- **Debate orchestration** — structured challenge/response rounds between disagreeing agents before final consensus
- **Heuristic learning** — records evaluation outcomes, extracts rules, injects learned patterns into future system prompts

### Personalities

- **@mention routing** — `@skeptic check this birth record` routes to a personality-specific prompt
- **4 genealogy personas** — genealogist (primary sources), historian (historical context), detective (brick wall breaker), skeptic (source critic)
- **4 built-in personas** — resolver, analyst, advocate, skeptic (from khonliang defaults)
- **Weighted voting** — each personality carries a voting weight used in consensus

### Feedback

- **Interaction logging** — every LLM interaction logged with role, timing, and metadata
- **User ratings** — `/rate 1-5 [feedback]` rates the last response
- **Training export** — rated interactions can be exported as fine-tuning datasets (Alpaca, ShareGPT, completion formats)
- **RAG indexing** — high-rated feedback auto-indexed for retrieval

### Analysis

- **Tree analysis** — dead ends, date anomalies, missing data, gap detection
- **Reports** — person dossiers, knowledge summaries, gap analysis, session reports

### Integration

- **WebSocket chat server** — web UI + CLI client + tool interface
- **MCP server** — tree queries, knowledge tools, feedback stats, heuristics, and personalities exposed to external LLMs
- **CLI tool** — `genealogy` command for scripted access

## Human review queue

Run the genealogy Bus agent with `--id genealogy-primary`.
`review_publish_pending(tree?, kinds?, limit?)` sends open proposals to the
Store in batches of up to 100. The default tree is the configured primary
tree; omit `kinds` for all kinds. Rerunning this skill does not duplicate
unchanged items. Open the queue with `store.review_open()`.

Source hits need a date, place, or person evidence in the record and a match
confidence of at least `app.review.source_hit_min_confidence` (default `0.2`,
range `0`–`1`). A previously published hit that no longer qualifies is
withdrawn from the queue without rejecting it in the genealogy overlay. It
returns to the queue if it qualifies again.

`review_apply(verdict)` is the Store's delivery skill, not a second way to
submit a decision from the UI. Repeated delivery has no additional effect. If
the overlay changed after publication, publish again before deciding on the
new proposal. Each item carries the most restrictive privacy classification of
the people it concerns. Use a Store release that supports item sensitivity.

| Kind | Confirm | Reject | Edit |
| --- | --- | --- | --- |
| `source_hit` | Promote to overlay evidence | Mark rejected; do not offer again | — |
| `mention_match` | Mark the library match promoted | Mark the library match rejected | — |
| `record_cluster` | Record confirmed same-person links | Record refuted links to exclude the pair from clustering | — |
| `assertion` | Mark confirmed | Mark refuted | — |
| `correction` | Approve for manual application in Ancestry | Mark rejected | Replace the proposed value; approval remains open |
| `fit_judgment` | Confirm the judged match | Reject the judged match | — |

Defer records the decision without changing the proposal. Approving or editing
a correction never edits the GEDCOM or Ancestry. Corrections without a score
are published at medium confidence.

`review_reverse(item_id, verdict_id, reviewer, note?)` restores the proposal's
prior status (and prior proposed value for a correction edit) and logs the
reversal. It will not overwrite a later decision or proposal edit. Reversing a
source promotion leaves existing evidence in the overlay. Republish to reopen
a reversed proposal. The optional MCP `--bus` argument exposes these same
skills through the configured Bus.

## Quick Start

```bash
# Install (requires Ollama running locally)
pip install -e .

# Place your GEDCOM file in data/
mkdir -p data
cp /path/to/your/family.ged data/

# Load and explore
genealogy load data/family.ged
genealogy search data/family.ged "Smith"
genealogy chat data/family.ged

# Start the chat server — GEDCOM path comes from config.yaml or env var
# Option A: edit app.gedcom in config.yaml (see Configuration section below)
# Option B: override on the command line:
GEDCOM_FILE=data/family.ged python -m genealogy_agent.server

# Connect via CLI
python -m genealogy_agent.chat_client

# Or open http://localhost:8766 in a browser
```

## Chat Commands

### Research Commands

| Command | Description |
|---------|-------------|
| Regular text | Routes to researcher/narrator/fact_checker via intent classification |
| `!lookup: name` | Web search across DDG + Google + Bing for a specific person |
| `!search: query` | General web search |
| `!google: query` | Google search |
| `!fetch: url` | Fetch and extract page content |
| `!fetch ingest url` | Fetch and save to knowledge |

### Tree Commands

| Command | Description |
|---------|-------------|
| `!tree: name` | Structured tree data lookup |
| `!ancestors: name` | Ancestor chain |
| `!migration: name` | Migration timeline |
| `!gaps [name]` | Gap analysis (dead ends, anomalies) |
| `!dead-ends name [research]` | Find dead-end ancestors, auto-research |
| `!anomalies` | Find date errors in tree |
| `!researchwho criteria` | Filter tree + batch web research |

### Multi-Tree & Matching Commands

| Command | Description |
|---------|-------------|
| `!trees` | List all loaded trees with person/family counts |
| `!load name path.ged` | Import a GEDCOM file with sanity checking |
| `!import path.ged [name]` | Import with full sanity + scan pipeline |
| `!export tree_name [path]` | Export tree to GEDCOM format |
| `!scan [tree_a] [tree_b]` | Cross-tree heuristic matching + MatchAgent evaluation |
| `!matches [name]` | Show pending match candidates and confirmed links |
| `!link tree:@I1@ tree:@I2@` | Confirm a match (stores as same_as triple) |
| `!merge source into target [strategy]` | Merge matched person data |

### Knowledge Commands

| Command | Description |
|---------|-------------|
| `!ingest title \| content` | Add to knowledge (Tier 2) |
| `!ingest-file path` | Ingest a file |
| `!knowledge` | Show knowledge store status |
| `!axiom` | List/set axioms (Tier 1) |
| `!promote entry_id` | Promote knowledge entry from Tier 3 to Tier 2 |
| `!demote entry_id` | Demote knowledge entry from Tier 2 to Tier 3 |
| `!prune` | Clean up low-quality knowledge |
| `/search query` | Search knowledge base |

### Report Commands

| Command | Description |
|---------|-------------|
| `!report [name]` | Person report or knowledge summary |
| `!report gaps [name]` | Gap analysis report |
| `!session` | Session summary |

### Personality & Feedback

| Command | Description |
|---------|-------------|
| `@genealogist query` | Route to genealogy researcher persona |
| `@historian query` | Route to historical contextualizer |
| `@detective query` | Route to brick wall breaker |
| `@skeptic query` | Route to source critic |
| `/rate 1-5 [feedback]` | Rate last response (stored for training) |

## Khonliang Features Demonstrated

This project exercises the following khonliang modules, making it a comprehensive reference for building applications with the framework:

### Clients & Model Management

```python
from khonliang import ModelPool
from khonliang.client import OllamaClient
```

- `ModelPool` manages three models with different keep-alive policies (researcher stays hot at 30m, fact_checker and narrator unload after 5m)
- `OllamaClient` used directly for intent classification and complexity routing

### Roles & Routing

```python
from khonliang.roles.base import BaseRole
from khonliang.roles.router import BaseRouter
from khonliang.roles.session import SessionContext
from khonliang.routing import ComplexityStrategy, ModelRouter
```

- Three domain roles (`ResearcherRole`, `FactCheckerRole`, `NarratorRole`) extend `BaseRole`
- `GenealogyRouter` extends `BaseRouter` with keyword-based dispatch
- `SessionContext` provides async-safe multi-turn conversation memory via `contextvars`
- `ModelRouter` + `ComplexityStrategy` classify query complexity per role (model selection is single-tier by default; extend `role_models` config for multi-tier escalation)

### Knowledge Management

```python
from khonliang.knowledge import KnowledgeStore, Librarian
from khonliang.knowledge.store import Tier
from khonliang.knowledge.triples import TripleStore
```

- Three-tier knowledge hierarchy: axioms (grounding rules), imported (user research), derived (agent responses)
- `Librarian` handles ingestion, promotion/demotion, pruning, and context assembly
- `TripleStore` for semantic fact representation

### Research Coordination

```python
from khonliang.research import ResearchPool, ResearchTrigger
from khonliang.research.base import BaseResearcher
from khonliang.research.engine import BaseEngine, EngineResult
from khonliang.research.models import ResearchTask, ResearchResult
```

- `ResearchPool` queues and executes research tasks with priority ordering
- `ResearchTrigger` maps `!` command prefixes to task types and detects implicit research needs from LLM responses
- Custom `BaseResearcher` implementations for web search and tree lookup
- Custom `BaseEngine` implementations for WikiTree and Geni.com APIs

### Self-Evaluation

```python
from khonliang.roles.evaluator import BaseEvaluator, EvalRule, EvalIssue
```

- `BaseEvaluator` with composition-based rule system
- Custom `DateCheckRule` and `RelationshipCheckRule` verify LLM claims against GEDCOM data
- Built-in `SpeculationRule` and `UncertaintyRule` detect hedging language

### Consensus & Debate

```python
from khonliang.consensus import AgentTeam, AgentVote, ConsensusEngine, ConsensusResult
from khonliang.debate import DebateOrchestrator, DebateConfig
```

- `GenealogyVotingAgent` wraps existing roles as voting agents (implements `analyze()` and `reconsider()`)
- `ConsensusEngine` aggregates weighted votes with VETO support
- `AgentTeam` fans out evaluation to all agents in parallel
- `DebateOrchestrator` detects high-confidence disagreements and runs structured challenge/response rounds
- Consensus triggers automatically when self-evaluation finds high-severity issues

### Personalities

```python
from khonliang.personalities import PersonalityRegistry, PersonalityConfig
from khonliang.personalities import extract_mention, build_prompt, format_response
```

- `PersonalityRegistry` with 4 genealogy-specific + 4 built-in personas
- `extract_mention()` parses `@persona` from user messages
- `build_prompt()` constructs persona-appropriate system prompts
- `format_response()` wraps responses with persona headers and voting weight footers

### Training & Feedback

```python
from khonliang.training import FeedbackStore, HeuristicPool
```

- `FeedbackStore` logs every interaction with role, timing, session_id, and metadata
- User ratings stored via `add_feedback()` and surfaced through `get_stats()`
- `HeuristicPool` records evaluation outcomes (success/failure by role and query type)
- Learned heuristic rules injected into role system prompts via `build_prompt_context()`

### Integration

```python
from khonliang.integrations.websocket_chat import ChatServer
from khonliang.mcp import KhonliangMCPServer
from khonliang.gateway.blackboard import Blackboard
```

- `GenealogyChat` extends `ChatServer` with session management, evaluation, and consensus
- `GenealogyMCPServer` extends `KhonliangMCPServer` with tree-specific + training tools
- `Blackboard` for shared state across MCP context

## Tool Interface (for external LLMs)

The tool module reads the GEDCOM path from `GEDCOM_FILE` env var (or `app.gedcom` in `config.yaml`):

```bash
GEDCOM_FILE=data/family.ged python -m genealogy_agent.tool summary
python -m genealogy_agent.tool person "Timothy Toll"
python -m genealogy_agent.tool ancestors "Timothy Toll" --generations 4
python -m genealogy_agent.tool migration "Timothy Toll"
python -m genealogy_agent.tool websearch "Roger Tolle"
python -m genealogy_agent.tool query "Who were Timothy's grandparents?"
```

| Command | Description |
|---------|-------------|
| `genealogy avenues <gedcom> [name]` | Prioritize [research avenues](docs/research-avenues.md) for the tree or a person's ancestors |
| `python -m genealogy_agent.tool avenues [name]` | Run the same plan against `GEDCOM_FILE` |

## MCP Server (for Claude Code / external LLMs)

The genealogy MCP server exposes tree queries, knowledge tools, and training features so external LLMs can interact with the family tree directly.

```bash
# Run MCP server (stdio for Claude Code)
python -m genealogy_agent.mcp_server

# Or HTTP for remote access (bind on all interfaces)
python -m genealogy_agent.mcp_server --transport http --host 0.0.0.0 --port 8080
```

Add to `.mcp.json` for Claude Code:

```json
{
  "mcpServers": {
    "genealogy": {
      "command": "python",
      "args": ["-m", "genealogy_agent.mcp_server"]
    }
  }
}
```

### Tree Tools

| Tool | Description |
|------|-------------|
| `tree_summary` | Tree statistics (person count, families, date range) |
| `tree_search(query)` | Search persons by name |
| `tree_person(name)` | Detailed person info with family |
| `tree_ancestors(name, generations)` | Ancestor chain |
| `tree_descendants(name, generations)` | Descendant chain |
| `tree_migration(name)` | Migration timeline through ancestor line |
| `tree_context(name)` | Raw LLM context for a person |
| `tree_gaps(name)` | Gap analysis and research opportunities |
| `research_avenues(name, generations, kinds, limit, format)` | Prioritized record collections and search queries |

### Training Tools

| Tool | Description |
|------|-------------|
| `feedback_stats` | Interaction and feedback statistics |
| `heuristic_list` | Learned rules extracted from outcomes |
| `personality_list` | Available @mention personalities |

Plus all khonliang tools: `knowledge_search`, `knowledge_ingest`, `triple_add`, `blackboard_post`, `invoke_role`, etc.

## Khonliang Bus Agent

Register `genealogy-primary` on the khonliang bus to query GEDCOM trees and get prioritized
research avenues through the shared `khonliang` MCP server. See the
[bus agent guide](docs/bus-agent.md) for setup, skills, and deployment.

## Configuration

Edit `config.yaml`:

```yaml
server:
  host: "0.0.0.0"
  ws_port: 8765
  web_port: 8766

app:
  title: "Genealogy Agent"
  gedcom: "data/family.ged"
  knowledge_db: "data/knowledge.db"

ollama:
  url: "http://localhost:11434"
  models:
    researcher: "llama3.2:3b"      # Fast model for Q&A
    fact_checker: "qwen2.5:7b"     # Medium model for validation
    narrator: "llama3.1:8b"        # Larger model for narratives

personalities:
  enabled: true                    # Enable @mention personality routing

consensus:
  enabled: true                    # Enable consensus voting on eval failures
  timeout: 30                      # Seconds per voting agent
  debate_enabled: true             # Enable structured debate on disagreements
  debate_rounds: 2                 # Max debate rounds
  disagreement_threshold: 0.6     # Confidence threshold to trigger debate

training:
  feedback_enabled: true           # Log interactions to FeedbackStore
  heuristics_enabled: true         # Record outcomes and learn heuristic rules

theme:
  primary: "#e94560"
  background: "#1a1a2e"
```

Environment variable overrides: `OLLAMA_URL`, `GEDCOM_FILE`, `WS_PORT`, `WEB_PORT`, `APP_TITLE`.

API credentials (set in environment or `.env`): `GENI_API_KEY`, `GENI_API_SECRET`, `GENI_APP_ID`.

## Architecture

> 🟣 **Purple** = khonliang framework &nbsp;&nbsp; 🟢 **Green** = genealogy-specific &nbsp;&nbsp; 🔮 **Indigo** = extends khonliang base class

### System Overview

```mermaid
flowchart TB
    User["User\n(browser / CLI / MCP)"]

    Routing["Routing &\nCommand Dispatch"]:::green
    Agents["Agent Layer\n(4 roles extending BaseRole)"]:::mixed
    Quality["Quality Pipeline\n(eval + consensus + debate)"]:::mixed
    Matching["Cross-Tree Matching\n(heuristic + LLM)"]:::green
    Research["Research Pool\n(web + API engines)"]:::purple
    Knowledge["Knowledge &\nStorage"]:::purple
    Data["Data Layer\n(GEDCOM + TreeForest)"]:::green
    Infra["Infrastructure\n(ModelPool + Ollama)"]:::purple

    User --> Routing
    Routing --> Agents
    Routing --> Research
    Routing --> Matching
    Agents --> Quality
    Quality --> Knowledge
    Matching --> Knowledge
    Research --> Knowledge
    Agents --> Data
    Data --> Infra

    classDef purple fill:#5b4a9e,stroke:#7c6bbf,color:#fff
    classDef green fill:#1e6e3e,stroke:#27ae60,color:#fff
    classDef mixed fill:#3d3563,stroke:#6C5CE7,color:#fff
```

### Routing & Command Dispatch

```mermaid
flowchart LR
    Msg["User Message"]

    Msg -->|"/rate N"| Rate["FeedbackStore"]:::blue
    Msg -->|"@persona"| PR["PersonalityRegistry"]:::blue
    Msg -->|"! command"| CH["ResearchChatHandler"]:::green
    Msg -->|"natural language"| IC["IntentClassifier"]:::green

    IC --> SC["SessionContext"]:::blue
    SC --> MR["ModelRouter"]:::blue
    MR --> GR["GenealogyRouter"]:::green

    classDef blue fill:#5b4a9e,stroke:#7c6bbf,color:#fff
    classDef green fill:#1e6e3e,stroke:#27ae60,color:#fff
```

### Agent Layer

```mermaid
flowchart TB
    GR["GenealogyRouter"]:::green

    GR --> R["ResearcherRole"]:::green
    GR --> FC["FactCheckerRole"]:::green
    GR --> N["NarratorRole"]:::green

    MA["MatchAgentRole"]:::green

    subgraph Personas["Personalities"]
        direction LR
        G["@genealogist"]:::green
        H["@historian"]:::green
        D["@detective"]:::green
        S["@skeptic"]:::green
    end

    BR["BaseRole"]:::blue -.->|extends| R & FC & N & MA
    PReg["PersonalityRegistry"]:::blue -.->|resolves| Personas

    classDef blue fill:#5b4a9e,stroke:#7c6bbf,color:#fff
    classDef green fill:#1e6e3e,stroke:#27ae60,color:#fff
```

### Quality Pipeline

```mermaid
flowchart TB
    Response["LLM Response"]

    Response --> Eval["Self-Evaluator"]:::green
    Eval -->|"passed"| Caveat["Append caveat\n(if any)"]
    Eval -->|"high severity"| Team["AgentTeam.evaluate()"]:::blue
    Team -->|"disagreement"| Debate["DebateOrchestrator"]:::blue
    Team --> CE["ConsensusEngine"]:::blue
    Debate --> CE
    Eval -->|"uncertainty"| AR["Auto-queue research"]:::green

    CE --> HP["HeuristicPool\n(record outcome)"]:::blue
    Caveat --> FS["FeedbackStore\n(log interaction)"]:::blue

    DR["DateCheckRule"]:::green -.-> Eval
    RR["RelationshipCheckRule"]:::green -.-> Eval
    SR["SpeculationRule"]:::blue -.-> Eval
    UR["UncertaintyRule"]:::blue -.-> Eval

    classDef blue fill:#5b4a9e,stroke:#7c6bbf,color:#fff
    classDef green fill:#1e6e3e,stroke:#27ae60,color:#fff
```

### Cross-Tree Matching

```mermaid
flowchart LR
    subgraph Scan["Heuristic Scan"]
        CM["CrossMatcher"]:::green
        CM -->|"surname filter\n+ weighted scoring"| MC["MatchCandidates"]:::green
    end

    subgraph Evaluate["LLM Evaluation"]
        MA["MatchAgentRole"]:::green
        MA -->|"side-by-side\ncomparison"| Assess["MatchAssessment\n(verdict / confidence)"]:::green
    end

    subgraph Merge["Merge & Link"]
        Link["!link → same_as\ntriple"]:::green
        ME["MergeEngine\n(3 strategies)"]:::green
    end

    MC -->|"top candidates"| MA
    Assess --> TS["TripleStore"]:::blue
    Link --> TS
    ME --> TS

    IMP["GedcomImporter\n(sanity checks)"]:::green --> Forest["TreeForest"]:::green

    classDef blue fill:#5b4a9e,stroke:#7c6bbf,color:#fff
    classDef green fill:#1e6e3e,stroke:#27ae60,color:#fff
```

### Knowledge & Storage

```mermaid
flowchart TB
    DB[("knowledge.db")]

    KS["KnowledgeStore\n(axiom / imported / derived)"]:::blue --> DB
    TS["TripleStore\n(semantic facts +\ncross-tree links)"]:::blue --> DB
    FS["FeedbackStore\n(interactions + ratings)"]:::blue --> DB
    HP["HeuristicPool\n(outcomes + learned rules)"]:::blue --> DB

    Lib["Librarian"]:::blue --> KS
    RP["ResearchPool"]:::blue --> Lib

    classDef blue fill:#1a5276,stroke:#2980b9,color:#fff
```

### Message Flow

1. **Routing** — user input checked for `/rate`, `@mention`, `!` commands, then classified by intent
2. **Context** — session history (last 5 exchanges) and tree data injected into prompt
3. **Generation** — role generates response with complexity-appropriate model; learned heuristic rules included in system prompt
4. **Evaluation** — response checked against GEDCOM data for factual accuracy
5. **Consensus** (conditional) — if high-severity issues found, all roles vote; debate runs on disagreements
6. **Learning** — outcome recorded for heuristic extraction; interaction logged for feedback

## Project Structure

```text
genealogy_agent/
  __init__.py
  server.py           # Chat server: wires all components, handles message flow
  config.py            # YAML config loader with env var overrides
  gedcom_parser.py     # GEDCOM file parser (persons, families, relationships)
  forest.py            # TreeForest: multi-tree management with qualified xrefs
  cross_matcher.py     # Heuristic cross-tree person matching (name/date/place/family)
  match_agent.py       # MatchAgentRole: LLM-backed match evaluation + consensus voting
  importer.py          # GEDCOM import with sanity checking + export
  merge.py             # MergeEngine: merge matched persons across trees
  router.py            # GenealogyRouter: keyword-based role dispatch
  roles.py             # ResearcherRole, FactCheckerRole, NarratorRole
  intent.py            # LLM-based intent classifier
  query_parser.py      # Natural language to structured query filters
  self_eval.py         # DateCheckRule, RelationshipCheckRule + evaluator factory
  consensus.py         # GenealogyVotingAgent, consensus team + debate factories
  personalities.py     # Genealogy-specific personality definitions
  chat_handler.py      # ResearchChatHandler: ! command dispatch
  researchers.py       # WebSearchResearcher, TreeResearcher
  web_search.py        # DDG + Google + Bing parallel search
  tree_analysis.py     # Dead ends, anomalies, gap detection
  reports.py           # Person/knowledge/gap/session report builder
  skills.py            # Skill definitions for intent classifier
  tool.py              # CLI tool interface for external LLMs
  mcp_server.py        # MCP server: tree + forest + training tools
  web_server.py        # Static web UI server
  chat_client.py       # CLI WebSocket chat client
  web/
    index.html         # Web UI with tree selector, import/export buttons
  engines/
    wikitree.py        # WikiTree search helpers
    wikitree_engine.py # WikiTree BaseEngine implementation
    geni.py            # Geni.com search helpers
    geni_engine.py     # Geni.com BaseEngine implementation
```

## License

MIT
