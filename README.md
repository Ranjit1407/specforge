# SpecForge

SpecForge generates a Functional Requirements Document (FRD) from any set of source documents (BRDs, meeting notes, emails, specs, RFPs) using a chain of ten LLM agents over a hybrid RAG index. It is built for business analysts, product owners and delivery teams who have to turn scattered project material into a reviewable FRD. It is domain-agnostic: modules, user roles, search queries and requirements all come from the documents you provide. It runs on free models through OpenRouter, with a local Ollama model as a fallback.

Current version: **2.1.0**.

## Contents

1. [Overview](#1-overview)
2. [Key Features](#2-key-features)
3. [Technology Stack](#3-technology-stack)
4. [System Architecture](#4-system-architecture)
5. [Project Structure](#5-project-structure)
6. [Prerequisites](#6-prerequisites)
7. [Installation and Setup](#7-installation-and-setup)
8. [Running the Project](#8-running-the-project)
9. [Usage](#9-usage)
10. [Configuration](#10-configuration)
11. [API Documentation](#11-api-documentation)
12. [Testing](#12-testing)
13. [Screenshots and Demo](#13-screenshots-and-demo)
14. [Security](#14-security)
15. [Known Limitations](#15-known-limitations)
16. [Future Enhancements](#16-future-enhancements)
17. [Contributing](#17-contributing)
18. [License](#18-license)
19. [Contact](#19-contact)

## 1. Overview

Writing an FRD usually means days of reading BRDs, workshop notes, emails and change requests and rewriting them as requirements. SpecForge produces the first draft in one run. It reads every file, identifies the modules and user roles, writes testable requirements with acceptance criteria, reviews and refines them, consolidates them into capability-level requirements, business rules and validations, and builds a concise nine-section FRD in Word, Markdown and JSON.

Three properties make the draft trustworthy enough to review:

- **Grounded:** every requirement cites the source passages it came from, and the FRD ends with a traceability matrix.
- **Nothing invented:** priorities are set only when the sources support them, missing information reads "Not specified in source material", and conflicts become open questions instead of being resolved silently.
- **Free to run:** it works on OpenRouter's free models, or entirely on your own computer with Ollama.

SpecForge has two front ends over the same pipeline: a command-line tool and a local web UI.

## 2. Key Features

- **Any input shape**: a single file, several files, folders and nested subfolders (`.pdf`, `.docx`, `.xlsx`, `.md`, `.txt`), from the web UI or the CLI, with validation, deduplication and a per-file status report.
- **Concise FRD**: nine sections (introduction, purpose and scope, system overview, functional requirements, business rules, validation and exception handling, input and output specifications, assumptions and dependencies, open questions), aiming at 5-15 pages. Each item is stated once. See [The FRD template](#the-frd-template).
- **Nine-agent pipeline**: reader, scope analyst, specification analyst, per-module requirements extractor, coverage sweep, reviewer, refiner, requirements consolidator and writer. Extraction works rule by rule so nothing is missed; the consolidator then turns those rules into capability-level requirements, business rules and validations.
- **Grounded and traceable**: every requirement, business rule and validation cites the source passages it came from.
- **Nothing invented**: priorities (Critical, High, Medium, Low) are set only when the sources support them, and otherwise marked "To be confirmed". Missing information reads "Not specified in source material", and conflicts become open questions instead of being resolved silently.
- **Exports**: Word (`FRD.docx`), Markdown (`FRD.md`) and JSON (`frd.json`).
- **Web UI**: drag-and-drop or folder upload, live progress, a Stop button, and an FRD preview with downloads.
- **Resilient on free models**: model fallback, exponential backoff and an on-disk cache, so interrupted runs resume.
- **Local fallback**: when every OpenRouter model fails, or the daily free quota is used up, requests go to a local [Ollama](https://ollama.com) model, so a run can still finish. Ollama can also be the only backend.
- **Managed prompts**: every prompt is a versioned file with documented history (see [Prompt management](#prompt-management)).

## 3. Technology Stack

| Component | Technology |
|---|---|
| Frontend | One static HTML file with vanilla JavaScript (no build step); Server-Sent Events for live progress |
| Backend | Python 3.11+, FastAPI and Uvicorn (web); argparse and Rich (CLI) |
| Database | PostgreSQL (or SQLite when `DATABASE_URL` is not set) through SQLAlchemy, with Alembic migrations: checkpoints of every run, stage and model request, and the web job list. Uploads and outputs are files under `runs/` and `output/` |
| AI / ML | OpenRouter free models through the OpenAI SDK; Ollama for local models; fastembed with `BAAI/bge-small-en-v1.5` embeddings; rank-bm25; Pydantic for validating every model reply |
| APIs / Integrations | OpenRouter API, Ollama HTTP API; pypdf, python-docx and openpyxl for reading inputs; python-docx for writing `FRD.docx` |
| Testing | pytest suite in `tests/` (recovery, idempotency, context management, web API) with a scripted stand-in for the model; `benchmarks/compare_frd.py` for model and version comparisons (see [Testing](#12-testing)) |
| Deployment | Runs locally on Windows, macOS or Linux; no hosted deployment |

## 4. System Architecture

```
documents ─► chunk ─► hybrid index (BM25 + bge-small embeddings, fused with RRF)
                              │
   ┌──────────────────────────┴────────────────────────────────────────────────┐
   │  1 Document Reader       small sets: whole text passed on as-is;          │
   │                          large sets: summarised part by part, with IDs    │
   │  2 Scope Analyst         title, purpose, scope, user roles, named people, │
   │                          modules + search queries                         │
   │  3 Specification Analyst assumptions, dependencies, interfaces and other  │
   │                          supporting detail                                │
   │  4 Req. Extractor        per module: retrieve → requirements with         │
   │                          priority, acceptance criteria + citations        │
   │  5 Coverage Sweep        excerpts no requirement cites → missed reqs      │
   │  6 Reviewer              duplicates, conflicts, ambiguity, open questions │
   │  7 Refiner               flagged reqs + their cited evidence → rewritten  │
   │  8 Req. Consolidator     per module: detailed reqs → capability-level     │
   │                          reqs, business rules, validations, questions     │
   │  9 Writer                objective, overview, purpose of the initiative   │
   └────────────────────────────────────────────────────────────────────────────┘
                              │
     code assigns IDs, derives citations, merges open questions, builds the 9 sections
                              │
                FRD.docx · FRD.md · frd.json · steps/*.json
```

How the parts interact:

- **Entry points.** The CLI (`python -m specforge`) and the web server (`python -m specforge.web`) both call the same pipeline, so the same inputs give the same results. The web server queues jobs and runs one at a time.
- **Ingest and retrieval.** Every input file is validated, deduplicated and split into passages with IDs such as `D2-001`. The passages are indexed for keyword (BM25) and embedding search.
- **Agents.** Each agent fills a versioned prompt from `prompts/`, sends it through the LLM client and gets back JSON that is validated with Pydantic.
- **LLM client.** It checks the on-disk cache first, then tries the OpenRouter models in order, then the local Ollama model. It sends up to `PARALLEL_CALLS` requests at once (3 by default): the per-module extraction, every batch of a stage, and scope with specification all run together, while results are merged in a fixed order so the document does not depend on timing. A rate-limited model is skipped for 60 seconds. It backs off when every model fails and asks the model to repair invalid JSON.
- **Renderer.** Code, not the model, builds the template: section order, numbering, IDs, tables and source references. The same content is written as Word, Markdown, JSON and the web preview.

Techniques used:

- **Understand first, then retrieve.** The Scope Analyst works from the whole document set (or digests of it, when it exceeds `full_context_words`), so the modules reflect the actual system rather than whatever a few searches returned.
- **Hybrid retrieval.** BM25 catches exact terms (IDs, numbers, jargon) and dense embeddings catch paraphrases; Reciprocal Rank Fusion merges the two rankings.
- **Agent-generated queries.** Each module's search queries are written by the Scope Analyst in the vocabulary of the documents.
- **Coverage check.** Any passage that no requirement cites is re-read, so requirements that retrieval missed are recovered.
- **Grounding and traceability.** Every excerpt carries an ID (such as `D2-001`). Requirements must cite IDs, and citations to unknown IDs are removed and flagged. The consolidator never writes citations: each consolidated requirement, rule and validation cites exactly the passages of the detailed requirements it covers.
- **Structured outputs.** Each agent returns JSON that is validated with Pydantic. Invalid replies are sent back to the model to repair.
- **Critique and refine.** The Reviewer flags problems and only the flagged requirements are rewritten. Conflicts between sources become open questions instead of being decided silently.
- **Deterministic rendering.** The LLM produces content, and code builds the template.
- **Merged open questions.** Questions raised by any agent are de-duplicated and merged, keeping every related requirement, source and owner.
- **Resilience on free tiers.** Primary/fallback models with exponential backoff on 429s, plus an on-disk cache of validated replies so an interrupted run resumes without spending requests again.

## 5. Project Structure

```text
SpecForge/
├── specforge/
│   ├── __init__.py          package version
│   ├── __main__.py          CLI: python -m specforge
│   ├── web.py               FastAPI server, job queue and downloads: python -m specforge.web
│   ├── static/index.html    web UI (one file, vanilla JavaScript, no build step)
│   ├── pipeline.py          runs the ten stages and writes the outputs
│   ├── ingest.py            input collection, validation, text extraction and chunking
│   ├── retriever.py         hybrid BM25 + embedding search fused with RRF
│   ├── agents.py            the ten agents, ID assignment and open-question merging
│   ├── prompts.py           prompt catalog loader and CLI: python -m specforge.prompts
│   ├── llm.py               model client: OpenRouter, local Ollama fallback, backoff, JSON repair, cache, cancellation
│   ├── store.py             checkpoint database: runs, stages, model requests and web jobs (SQLAlchemy)
│   ├── models.py            Pydantic schemas for the FRD and its parts
│   ├── render.py            the nine-section template: Word, Markdown and web preview
│   └── config.py            settings and .env loading
├── prompts/
│   ├── runtime/             prompts sent to the model, one folder per prompt, one file per version
│   └── development/         requests that built the project, versioned the same way
├── migrations/              Alembic migrations for the checkpoint database (applied automatically on start)
├── tests/                   pytest suite; runs without a model or a database server
├── benchmarks/              compare_frd.py: coverage, citations, duplicates and timings of FRDs from the same inputs
├── alembic.ini              Alembic configuration
├── requirements.txt         Python dependencies (requirements-dev.txt adds pytest)
├── .env.example             configuration template (copy to .env)
├── .gitignore               files excluded from Git
├── .gitattributes           line-ending and binary-file rules
└── README.md                project documentation
```

Created at run time and git-ignored: `.env`, `.venv/`, `.cache/` (embedding model, cached model replies and, without `DATABASE_URL`, the SQLite checkpoint database `specforge.db`), `runs/` (web jobs: uploads and results), `output/` (CLI results).

## 6. Prerequisites

- Python 3.11 or newer (the prompt catalog uses the standard-library `tomllib`).
- pip and `venv` (both included with Python).
- Git.
- An OpenRouter API key (free at [openrouter.ai](https://openrouter.ai)), or [Ollama](https://ollama.com/download) with a downloaded model, or both. See [Configuration](#10-configuration).
- Internet access on the first run to download the embedding model (about 67 MB), unless you use `--no-dense`.
- Optional: PostgreSQL 14 or newer for checkpoints and job history. Without it SpecForge uses a SQLite file, with the same behaviour.
- Read access to the public repository.

## 7. Installation and Setup

### Step 1: Clone the repository

```bash
git clone https://github.com/Ranjit1407/specforge.git SpecForge
cd SpecForge
```

### Step 2: Create and activate a virtual environment

Windows (PowerShell):

```powershell
python -m venv .venv
.\.venv\Scripts\Activate.ps1
```

If PowerShell blocks the activation script, run `Set-ExecutionPolicy -Scope CurrentUser RemoteSigned` once, or call the tools directly as `.\.venv\Scripts\python`.

macOS or Linux:

```bash
python3 -m venv .venv
source .venv/bin/activate
```

The remaining commands assume the virtual environment is active.

### Step 3: Install dependencies

```bash
pip install -r requirements.txt
python -m specforge --version
```

### Step 4: Configure environment variables

Copy the template and edit it:

```powershell
copy .env.example .env      # Windows
```

```bash
cp .env.example .env        # macOS or Linux
```

Then put your OpenRouter key in `.env` as `OPENROUTER_API_KEY`, or set `OLLAMA_MODEL` to run on a local model. At least one of the two is required; see [Configuration](#10-configuration). Never commit `.env` or paste real keys into code, prompts or issues.

### Step 5: Initialize the database

SpecForge stores checkpoints (the state of every run, stage and model request) and the web job list in a database. The schema is created and upgraded automatically on start, so there is no manual step after the database exists.

- **PostgreSQL (recommended):** create an empty database and point `DATABASE_URL` at it in `.env`:
  ```bash
  psql -U postgres -c "CREATE DATABASE specforge"
  ```
  ```ini
  DATABASE_URL=postgresql+psycopg://postgres:<password>@localhost:5432/specforge
  ```
  Percent-encode special characters in the password (for example `!` as `%21`).
- **SQLite:** leave `DATABASE_URL` unset; SpecForge uses `.cache/specforge.db`.

To apply migrations by hand (for example before a deployment): `python -m alembic upgrade head`. If the database cannot be reached, the run continues without checkpoints and logs a warning.

On the first run SpecForge also downloads the embedding model (about 67 MB) into `.cache/`. Use `--no-dense` to skip it and use keyword search only.

## 8. Running the Project

Web UI:

```bash
python -m specforge.web               # http://127.0.0.1:8000
python -m specforge.web --port 8080   # another port
```

**Local URL:** http://127.0.0.1:8000

The server listens on this computer only. `--host 0.0.0.0` makes it reachable from your network, but it has no login, so use that only on a trusted network.

Command line:

```bash
python -m specforge project-docs/ -o output/billing --title "Billing"
```

## 9. Usage

### Web UI

1. Drop in files or whole folders, or use **Select a folder**.
2. Optionally enter the project name and the author (**Prepared by**).
3. Click **Generate FRD** and watch each agent's progress live. **Stop** cancels the run; completed steps are kept.
4. Preview the FRD and download it as Word, Markdown or JSON.

### Command line

SpecForge accepts a single file, several files, a folder, nested subfolders, or any mix of these. The web UI and the CLI feed the same pipeline, so the same inputs give the same results.

```bash
python -m specforge brd.pdf                                   # one file
python -m specforge brd.pdf notes.txt minutes.docx            # several files
python -m specforge project-docs/ -o output/billing           # a folder, scanned recursively
python -m specforge project-docs/ extra.pdf --title "Billing" # a mix
python -m specforge project-docs/ --check                     # validate and list inputs only, no model calls
```

| Option | Meaning |
| --- | --- |
| `-o, --out DIR` | Output folder (default `output`) |
| `--title NAME` | Project name for the FRD title |
| `--prepared-by NAME` | Author shown in Document Information and the revision history (default: SpecForge automated draft) |
| `--check` | Validate and read every input, print a per-file table, and exit without calling the model |
| `--dedup content\|path` | `content` (default): files with identical content are processed once. `path`: only the same file reached twice is |
| `--chunk-words N`, `--chunk-overlap N` | Passage size and overlap in words (defaults 220 and 40) |
| `--top-k N` | Passages retrieved per search query (default 6) |
| `--no-dense` | Keyword (BM25) retrieval only; skips the embedding model download |
| `--no-cache` | Start from scratch: ignore cached model replies and the checkpoints of earlier runs of the same inputs |
| `--parallel N` | Model requests sent at the same time (default `PARALLEL_CALLS`, or 3); `1` sends them one by one |
| `--max-pages N` | Condense `FRD.docx` to about N pages, keeping every requirement; the uncondensed document goes to `FRD_full.docx` (default `100`; `0` for no limit). See [Outputs](#outputs) |
| `--llm normal\|ollama` | `normal`: OpenRouter models with the Ollama fallback. `ollama`: local Ollama model only. In a terminal the run asks which to use before generating; without a terminal it uses `normal` unless this option is given |

Run `python -m specforge --help` for the full option list.

### Inputs

Every file found gets a record with its relative path (for example `project-docs/specs/api.txt`), type, size and status:

- **processed**: read and indexed. It gets a reference such as `D3` that requirements cite.
- **skipped**: unsupported type (supported: `.pdf`, `.docx`, `.xlsx`, `.md`, `.txt`). It is ignored with a warning.
- **duplicate**: same content as another file, or the same file listed twice.
- **failed**: could not be used (empty, unreadable, corrupt, password-protected, or a PDF with no text layer). The rest of the files are still processed.

Hidden files and folders (`.git`, `.DS_Store`) and Office lock files (`~$name.docx`) are ignored. A path that does not exist stops the run before anything is processed. The per-file results appear in the CLI output, on the result page, in the FRD's introduction (files not used) and in `frd.json` under `files`. The run fails only when no file at all can be read.

### Outputs

Each run writes `FRD.docx`, `FRD.md`, `frd.json` and `preview.html`, plus `steps/*.json` with every stage's intermediate result, to the output folder (`output/` for the CLI, `runs/<job-id>/output/` for the web UI).

`FRD.docx` aims at 5-15 pages (`--max-pages`, default 15). The length comes mostly from consolidation (below): the extractor writes one requirement per behaviour or rule so nothing in the sources is missed, and the Requirements Consolidator turns each module's detailed requirements into a few capability-level requirements, with their rules and validations in compact tables. A document that is still longer is set more compactly, stopping as soon as it fits:

1. A compact layout: narrower margins and 9 pt tables.
2. Sources cited as ranges of excerpt IDs (`D1-004–012`) without page numbers.
3. 8 pt tables.

Nothing is left out at any step. A note under the title says what was condensed, and the uncondensed document is written next to it as `FRD_full.docx` (the web UI offers it as "Full Word"). Large specifications can still exceed 15 pages: a message format with hundreds of elements has hundreds of distinct values, and every one is kept. The page count is an estimate made without Word, and errs on the long side.

### The FRD template

Every FRD has the same nine sections; a section the sources say nothing about says so in one line.

| # | Section | Built from |
| --- | --- | --- |
| 1 | Introduction | Writer's objective; document title, `--prepared-by` / **Prepared by**, date, version 1.0 (Draft), the source documents (`D1`: file) and any input files not used |
| 2 | Purpose and Scope, with 2.1 In Scope and 2.2 Out of Scope | Writer and Scope Analyst |
| 3 | System Overview, with modules, user roles and external interfaces | Writer, Scope Analyst and Specification Analyst |
| 4 | Functional Requirements | Requirements Consolidator: `FR-001`... per module, with inputs and outputs, expected results, priority and sources |
| 5 | Business Rules | `BR-001`...: conditions, thresholds, decisions and exceptions with their exact values, and the requirements they apply to |
| 6 | Validation and Exception Handling | `VR-001`...: field and business validations with the failure handling the sources state |
| 7 | Input and Output Specifications | Every input and output the requirements name, with the requirements that use it |
| 8 | Assumptions (`AS-001`...) and Dependencies (`DEP-001`...) | Specification Analyst |
| 9 | Open Questions | `OQ-001`...: merged from every agent, plus requirements without sources or expected results |

How consolidation keeps the document accurate:

- **Citations are derived, not written.** The model refers to the detailed requirements by batch IDs (`R1`, `R2`...); each consolidated item cites exactly the source passages of the detailed requirements it covers. Items that cover nothing are discarded as untraceable.
- **Priorities are derived.** A consolidated requirement takes the highest priority its detailed requirements state, with that source wording; otherwise "To be confirmed".
- **Nothing is dropped silently.** A detailed requirement no capability covers is kept as written; business rules, notes and open questions the model did not carry over are kept word for word.
- **Each item once.** Requirements, rules and validations repeated across batches or modules are merged, and the web preview shows the same document as the Word file.

Earlier versions produced a 21-section document with role-based access rules, an access matrix and one use case per requirement. Those stages (Access Analyst, Use Case Writer) are retired: on a 986-row message specification they took 8.8 of 21 hours and produced 1,121 use cases and 639 access rules.

## 10. Configuration

Settings are read from `.env` in the project root. `.env` is git-ignored; `.env.example` is the committed template.

**Required:** a run needs `OPENROUTER_API_KEY`, `OLLAMA_MODEL`, or both. Without either, it stops with "OPENROUTER_API_KEY is not set" before any model call. Every other variable has a working default, and `--check` needs no configuration because it makes no model calls.

| Variable | Description | Required |
|---|---|---|
| `OPENROUTER_API_KEY` | Your OpenRouter API key | Yes, unless `OLLAMA_MODEL` is set |
| `OLLAMA_MODEL` | Comma-separated local Ollama models, used when every OpenRouter model fails, or as the only backend when there is no OpenRouter key (for example `qwen3.5:4b`) | Yes, unless `OPENROUTER_API_KEY` is set |
| `PRIMARY_MODEL` | OpenRouter model ID tried first (default `google/gemma-4-31b-it:free`) | No |
| `FALLBACK_MODEL` | Comma-separated OpenRouter model IDs tried in order when the primary fails or is rate-limited | No |
| `OLLAMA_URL` | Ollama server address (default `http://localhost:11434`) | No |
| `OLLAMA_NUM_CTX` | Context window of every local request, in tokens (default `16384`). One fixed value, because changing it between requests makes Ollama reload the model. Keep the model and its context inside GPU memory (see [Choosing a local model](#choosing-a-local-model)) | No |
| `OLLAMA_NUM_PREDICT` | Longest local reply, in tokens (default `4096`); reserved out of the context window. A JSON reply cut off at this limit is asked again once with all the context the prompt leaves free | No |
| `OLLAMA_TEMPERATURE` | Sampling temperature (default `0.2`; also used for OpenRouter) | No |
| `OLLAMA_THINK` | `true` lets reasoning models (Qwen3, Qwen3.5) think before answering. Default `false`: thinking costs thousands of tokens per request | No |
| `OLLAMA_KEEP_ALIVE` | How long Ollama keeps the model loaded between requests (default `30m`) | No |
| `OLLAMA_STRUCTURED_OUTPUT` | `true` (default) constrains local replies to the expected JSON schema, with every field required (so small models cannot skip citations or priorities), so no reply needs a repair request | No |
| `OLLAMA_PARALLEL` | Local requests sent at the same time (default `1`). Raise only with `OLLAMA_NUM_PARALLEL` set on the Ollama server and memory to spare | No |
| `OLLAMA_OPTIONS` | Extra Ollama options as JSON, passed through unchanged, e.g. `{"top_k": 20, "repeat_penalty": 1.05}` | No |
| `OLLAMA_TIMEOUT` | Seconds to wait for one local reply (default `1800`) | No |
| `KEEP_AWAKE` | `true` (default) asks Windows not to sleep while a run is in progress; closing the lid can still sleep the laptop | No |
| `EXTRACT_BATCH_EXCERPTS` | Excerpts per requirements-extraction request (default `8`). A module's excerpts are split into requests of this size so a module rich in rules never needs a longer reply than `OLLAMA_NUM_PREDICT` allows | No |
| `LLM_MAX_ATTEMPTS` | Attempts per request before the run fails (default `8`) | No |
| `LLM_RETRY_BASE_SECONDS` | First wait after every model fails a request; it doubles each time, up to 120 s (default `15`) | No |
| `DATABASE_URL` | Checkpoint database, e.g. `postgresql+psycopg://user:password@localhost:5432/specforge` (default: SQLite in `.cache/specforge.db`) | No |
| `PARALLEL_CALLS` | Model requests sent at the same time (default `3`). Free-tier rate limits make more than 3 or 4 slower, not faster | No |

Example (placeholder key):

```ini
OPENROUTER_API_KEY=sk-or-v1-...
PRIMARY_MODEL=nvidia/nemotron-3-super-120b-a12b:free
FALLBACK_MODEL=google/gemma-4-31b-it:free,nvidia/nemotron-3-ultra-550b-a55b:free
OLLAMA_MODEL=qwen3.5:4b
OLLAMA_NUM_CTX=20480
OLLAMA_NUM_PREDICT=6144
```

Pipeline defaults (passage size, retrieval depth, context budget, retries, cache) are in [specforge/config.py](specforge/config.py), and the most useful ones can be overridden per run with CLI options.

Free models come and go on OpenRouter. If a model starts failing with "unavailable for free" (HTTP 404), replace it in `.env`; https://openrouter.ai/models?max_price=0 lists the current free models.

### Local fallback with Ollama

SpecForge can fall back to a model running on your own computer through [Ollama](https://ollama.com):

1. Install Ollama and pull a model that is good at following instructions and writing JSON. `qwen3.5:4b` (about 3.4 GB) fits entirely in a 6 GB laptop GPU with a 20K context (see [Choosing a local model](#choosing-a-local-model)):
   ```bash
   ollama pull qwen3.5:4b
   ```
2. Add `OLLAMA_MODEL=qwen3.5:4b`, `OLLAMA_NUM_CTX=20480` and `OLLAMA_NUM_PREDICT=6144` to `.env`, and keep Ollama running (it starts with Windows by default).

How the fallback works:

- Every request tries the OpenRouter models first. If all of them fail in a round (rate-limited, unavailable or erroring), the same request goes straight to the local model instead of waiting through the back-off.
- When OpenRouter reports that the daily free-model limit or the credit balance is used up, or rejects the API key, the rest of the run uses the local model directly.
- With no `OPENROUTER_API_KEY` at all, every request goes to Ollama: the CLI and the web page skip the LLM choice and run in Ollama-only mode. To run on Ollama only, comment out `OPENROUTER_API_KEY` in `.env`.
- Local replies are constrained to the expected JSON schema (`OLLAMA_STRUCTURED_OUTPUT`), use one fixed context window (`OLLAMA_NUM_CTX`) so the model is never reloaded between requests, and have thinking turned off (`OLLAMA_THINK`).
- At the start of a run, Ollama tokenizes a sample of the documents to measure their characters per token (about 3 for prose, about 2.5 for spreadsheets of codes and XPaths), and batches are sized with that ratio, so prompts never crowd out the reply.
- Every agent sizes its batches to fit that window: large document sets are read in parts and summarised hierarchically (see [Context management](#context-management)). A prompt that still does not fit is not sent, because Ollama would silently cut off its beginning (the instructions); the log then suggests a larger `OLLAMA_NUM_CTX`.
- The Stop button also stops a local generation, so a stopped run does not keep the model busy.
- The local model gets one request at a time, even while OpenRouter requests run in parallel, and `--llm ollama` runs every step one by one.
- The log and the run summary name the model that answered each request, for example `ollama:qwen3.5:4b answered in 40s`.

A small local model is slower and less thorough than the large hosted models. Expect a full run to take longer, and review its output with that in mind.

### Choosing a local model

Measured on an RTX 4050 Laptop GPU (6 GB), 16 GB RAM and an i5-13420H, with the three sample documents in `runs/e01a3ac6bc12/inputs` (8 passages) and `benchmarks/compare_frd.py`. Only one model ran at a time; a second process using Ollama with another model makes it swap models on every request, and runs then take many times longer.

| | `qwen2.5:7b`, 32K context, earlier code | `qwen3.5:4b`, 20K context, current code |
|---|---|---|
| Wall time | 1,693 s | 487 s |
| Generation speed | partly on the CPU | 52 tokens/s, fully on the GPU |
| Model requests | 15 | 15 |
| Source statements covered by the FRD | 34/53 (64%) | 46-50/53 (87-94%) over two runs |
| Requirements citing a source / valid citations | 23/23, 100% | 21/21 and 24/24, 100% |
| Near-duplicate requirements left | 5 | 0-3 (the duplicate check now merges these) |
| JSON repair requests | 0 | 0 |

How the setting was chosen:

- **GPU fit.** `ollama ps` showed `qwen3.5:4b` 100% on the GPU at 16K and 20K context and 85% at 24K, where speed drops. `qwen2.5:7b` does not fit 6 GB with a 32K context. Pick the largest `OLLAMA_NUM_CTX` that stays at 100% for your model and card.
- **Reply length.** `OLLAMA_NUM_PREDICT=6144` keeps long JSON replies (specification, consolidation) whole; it is reserved out of the context, so prompts get about 14K tokens.
- **Thinking off.** Qwen3.5 otherwise writes thousands of reasoning tokens before every answer.
- **Variance.** A 4B model's output varies from run to run more than a large model's: the second run created an overlapping module and produced duplicates the reviewer missed. The automatic duplicate check, citation check and out-of-scope check catch most of this, but review the FRD before use.

To compare models on your own documents, run the same inputs with each model and compare the outputs:
```bash
python benchmarks/compare_frd.py <inputs> <output-a> <output-b> --log <log-a> <log-b>
```

### Where a local run spends its time

Profiled on a full run over one 986-passage spreadsheet (36 modules, 1,382 requirements) with `qwen3.5:4b` on the hardware above: 883 model requests took 21.1 hours of model time. Everything else (parsing, indexing, retrieval, duplicate checks, rendering) takes under 2 minutes.

| Stage | Requests | Model time |
|---|---|---|
| Access rules (stage 9) | 140 | 5.3 h |
| Coverage sweep (6) | 91 | 5.2 h |
| Use cases (9) | 289 | 3.5 h |
| Requirements extraction (5) | 72 | 2.1 h |
| Quality review (7) / reading (2) | 90 / 96 | 1.9 h each |
| Refining (8), scope and specifications (3) | 90 / 14 | 0.9 h / 0.2 h |

Generating the reply is 83% of a request; reading the prompt is 2-5 seconds. Generation runs at about 49 tokens/s, close to what the card's memory bandwidth allows for a 3.4 GB model, so the speed-ups come from writing fewer tokens:

- **Fields the pipeline overwrites are not generated.** Ollama's grammar makes the model write every field of the schema, including IDs that are renumbered later and a requirement's module and notes, which the extractor replaces or clears. These were 15% of a requirements reply. `llm.generation_schema` leaves them out of the local model's grammar; replies are still validated against the full models. On six real extraction prompts: 23,719 → 15,845 output tokens and 516 → 338 s, with cut-off (runaway) replies down from 3 of 9 to 0 of 9 over repeated samples.
- **Word export** sets the table cell style directly instead of through python-docx's style lookup: FRD.docx for this run 31.8 → 10.1 s, byte-identical output.

Ollama server settings, measured with `benchmarks/llm_bench.py` on four real use-case prompts:

| Setting | Output tokens/s (all requests) | Model memory | Result |
|---|---|---|---|
| Defaults (flash attention automatic, 1 slot) | 45 | 3.44 GB, all on the GPU | Use this |
| `OLLAMA_FLASH_ATTENTION=0` | 36 | 8.56 GB, spills out of VRAM | Do not turn it off |
| `OLLAMA_NUM_PARALLEL=2`, `OLLAMA_PARALLEL=2` | 22 | 4.88 GB, part on the CPU | Two 20K contexts do not fit 6 GB |
| The same with `OLLAMA_KV_CACHE_TYPE=q8_0` | 55 | 4.23 GB, part on the CPU | +22%, but a quantized context cache; not evaluated for quality, so not the default |

To measure on your own runs (prompts are rebuilt from the latest completed run's checkpoints):
```bash
python benchmarks/llm_bench.py runs/<job>/inputs --stage extract --n 6            # or consolidate; --parallel 2
python benchmarks/cpu_stages.py runs/<job>/inputs                                 # parsing, retrieval, rendering
```

### When Ollama is not found

If `OLLAMA_MODEL` is set but Ollama is not installed or not running, the log shows `Ollama is not reachable at http://localhost:11434 (...); is it running?` and the local fallback is skipped. If Ollama is running but the model has not been downloaded, the log shows an HTTP 404 with ``run `ollama pull <model>` ``. To install and set it up:

1. Download Ollama from [ollama.com/download](https://ollama.com/download):
   - **Windows:** run the installer from [ollama.com/download/windows](https://ollama.com/download/windows). Ollama then runs in the background and starts with Windows.
   - **macOS:** download the app from [ollama.com/download/mac](https://ollama.com/download/mac), move it to Applications and open it.
   - **Linux:** run `curl -fsSL https://ollama.com/install.sh | sh`.
2. Check the installation: `ollama --version`.
3. Download a model: `ollama pull qwen3.5:4b`. Other models are listed at [ollama.com/library](https://ollama.com/library).
4. Confirm the model is there: `ollama list`.
5. Confirm the server is running: open http://localhost:11434 in a browser, which should say "Ollama is running". If it does not, start it with `ollama serve` or open the Ollama app.
6. Add `OLLAMA_MODEL=qwen3.5:4b` to `.env`. Set `OLLAMA_URL` only if Ollama runs on another host or port.
7. Run SpecForge again. The log names the local model when it answers.

### Checkpoints and resume

Every run is checkpointed in the database, so a failure costs only the work that was in progress:

- **Run identity.** A run is identified by the SHA-256 of its input files' content (in processing order) plus every setting and prompt version that changes what the model is asked. Uploading the same documents again, from any folder or as a new web job, finds the same run.
- **Stages.** Each of the ten stages is stored with its status (`PENDING`, `IN_PROGRESS`, `COMPLETED`, `FAILED`, `RETRYING`), attempts, start and end time, duration and output. A completed stage is restored instead of rerun.
- **Model requests.** Each request is stored under a hash of its prompt with its status, attempts, model and reply. Inside a stage that is rerun, requests that already succeeded are not sent again; only failed or unfinished ones are.
- **Retries.** A failing request is retried with exponential backoff (`LLM_RETRY_BASE_SECONDS`, doubling to 120 s, `LLM_MAX_ATTEMPTS` attempts) and each failed attempt is recorded (`RETRYING`).
- **Transactions.** A stage's output is written in the same transaction that marks it `COMPLETED`, and rows are keyed by (run, stage) and (run, request), so retries update a row instead of adding duplicates.
- **Crashes and restarts.** A running run refreshes a heartbeat every 20 seconds. When the web server starts, runs whose heartbeat stopped (crash, kill, power loss) are marked `FAILED`, and their jobs show **Resume**. A run whose heartbeat is still fresh in another process is not taken over.
- **Resuming.** Use **Resume** in the web UI (`POST /api/jobs/{id}/resume`), upload the same documents again, or rerun the same CLI command. The log says which stages were restored, e.g. `Resuming run 3f9c1a2b: stages 1, 2, 3, 4, 5, 6, 7 already completed`. `--no-cache` starts a new run instead.

Inspect checkpoints with any SQL client, for example:

```sql
SELECT stage, name, status, attempts, duration_ms FROM stage_runs WHERE run_id = '<run id>' ORDER BY stage;
SELECT status, count(*) FROM task_runs WHERE run_id = '<run id>' GROUP BY status;
```

### Context management

The local model has a much smaller context window than the hosted models, so SpecForge never sends the whole document set at once and never cuts a prompt to fit:

- **Section-aware chunking.** Word headings (and Markdown `#` headings) split documents into sections. Passages never cross a section boundary, start with their heading path (`[Section: Billing > Refunds]`), and small neighbouring sections share a passage. Word tables stay where they appear in the document.
- **Hierarchical summarisation.** When the documents do not fit the analysts' context, the Document Reader writes notes on each part (whole documents or runs of sections, sized to the context window). If those notes are still too large, the Document Consolidator merges consecutive groups level by level until they fit. Every note keeps its excerpt IDs.
- **Persistent project context.** The project's purpose, scope, roles and modules from the scope analysis go into every prompt that works on retrieved passages (extraction, coverage sweep, review, refinement, consolidation), so a module's requirements are written with the whole project in view.
- **Retrieval for detail.** Later stages retrieve the original passages for each module or batch (BM25 plus embeddings), so the summary steers the analysis but never replaces the sources.
- **Budget-sized batches.** The coverage sweep, review, refinement and consolidation batches are sized to the context window; the list of existing requirements given to the coverage sweep shrinks to titles when it would crowd out the passages.
- **Duplicates.** Besides the Reviewer's merges, requirements whose wording is at least 80% identical are merged without a model request, unless their values or negations differ.

## 11. API Documentation

The web server's API is used by the web UI and can be called directly. It has no authentication, so keep the server on `127.0.0.1` or a trusted network. FastAPI also serves interactive documentation at http://127.0.0.1:8000/docs while the server runs.

| Method | Endpoint | Description |
|---|---|---|
| GET | `/api/config` | Accepted file types, upload limits and the ten stage names |
| POST | `/api/jobs` | Upload files and queue a job; returns `201 {"id": "<job id>"}` |
| GET | `/api/jobs/{job_id}` | Job status; when done, also the FRD JSON and the HTML preview |
| GET | `/api/jobs/{job_id}/events` | Server-Sent Events stream of status and log events |
| POST | `/api/jobs/{job_id}/cancel` | Stop a queued or running job |
| POST | `/api/jobs/{job_id}/resume` | Run a failed, stopped or interrupted job again from its saved inputs; completed stages and model requests are reused |
| GET | `/api/jobs/{job_id}/download/{fmt}` | Download the FRD as `docx`, `md` or `json` |

- **POST `/api/jobs`** takes `multipart/form-data`: `files` (one or more), `paths` (optional, one relative path per file in the same order, for folder uploads), and optional `title` and `prepared_by` (up to 120 characters). Limits: 200 files, 25 MB per file and 200 MB in total. Errors: `400` too many files, mismatched paths or no usable files; `413` a file or the upload is too large.
- **GET `/api/jobs/{job_id}`** returns `id`, `title`, `files`, `status` (`queued`, `running`, `done`, `error` or `cancelled`), `stage`, `error` and `created`, `resumable`, plus `frd`, `preview` and `full` when the job is done. Jobs are saved in the database, so they survive a server restart; a job that was running when the server stopped comes back as `error` with `resumable: true`.
- **POST `/api/jobs/{job_id}/resume`** returns `409` unless the job failed or was stopped, and `410` when its uploaded files are gone.
- **GET `/api/jobs/{job_id}/events`** sends events of type `status` or `log`, each with an `id`; a reconnect with `Last-Event-ID` resumes where it left off.
- **GET `/api/jobs/{job_id}/download/{fmt}`** returns `409` while the FRD is not ready.

Jobs run one at a time, because free-tier models are rate-limited per account and a local GPU serves one model. The job list is stored in the checkpoint database; uploaded files and results stay under `runs/<job-id>/`.

## 12. Testing

The automated tests use a scripted stand-in for the model and a throwaway SQLite database, so they need neither Ollama nor PostgreSQL and run in about 15 seconds:

```bash
pip install -r requirements-dev.txt
python -m pytest tests
```

| File | What it covers |
|---|---|
| `tests/test_recovery.py` | Every stage checkpointed; a failed run resumes from the last completed stage; a re-upload of finished documents makes no model requests; changed documents start a new run; retries never duplicate rows or requirements; a stopped run resumes; a crashed run is recovered and resumed; `--no-cache` starts fresh |
| `tests/test_context.py` | Section-aware chunking; every prompt fits a small context window with hierarchical summaries; project context in retrieval prompts; duplicate detection and its guards |
| `tests/test_web.py` | Upload and re-upload; a job interrupted by a server restart resumes; resume is refused for running or finished jobs |

Before committing, also run:

```bash
python -m specforge.prompts check                      # prompt files, versions, secrets and README sync
python -m specforge <folder-with-test-documents> --check   # input collection and text extraction, no model calls
python -m specforge <small-document-set> -o output/test    # full run through every agent
```

To compare models or versions on the same inputs (coverage of source statements, citation validity, duplicates, timings):

```bash
python benchmarks/compare_frd.py <inputs> <output-dir-1> <output-dir-2> --log <run-log-1> <run-log-2>
```

- The full run uses free-tier requests. Replies are cached, so rerunning the same input is fast and free.
- For web UI changes, run `python -m specforge.web` and try the whole flow in a browser: upload, progress, Stop, result and downloads, in light and dark mode and on a narrow window.

## 13. Screenshots and Demo

No screenshots or demo recording have been added yet. To see SpecForge working, run `python -m specforge.web` and open http://127.0.0.1:8000. The web UI has three views:

- **Upload**: drop zone and folder picker, the file list, project name and **Prepared by** fields.
- **Progress**: the ten stages, the current step, elapsed time and the **Stop** button.
- **Result**: counts of requirements, business rules, validations and open questions, the rendered FRD with a contents sidebar, and Word, Markdown and JSON downloads.

## 14. Security

- Never commit API keys, credentials, private certificates or `.env` files. `.gitignore` excludes `.env` and every `.env.*` except `.env.example`, plus key and credential files.
- Store secrets in `.env` (or your system's secrets manager), never in code, prompts or committed files. `python -m specforge.prompts check` fails if a prompt file contains something that looks like an API key.
- If a secret is ever committed, revoke and rotate it at the provider first. Removing it from history does not recall copies that were already pushed or cloned.
- The web server has no login. It listens on `127.0.0.1` by default; use `--host 0.0.0.0` only on a trusted network.
- With OpenRouter, document passages are sent to the provider of the model in use, and free-model providers may log prompts. For confidential documents, run on Ollama only (no `OPENROUTER_API_KEY`) so nothing leaves your computer.
- Uploads, outputs and cached replies are stored unencrypted under `runs/`, `output/` and `.cache/`. Delete them when a project ends.
- Report security vulnerabilities privately to the maintainer, [@Ranjit1407](https://github.com/Ranjit1407), rather than in a public post.
- Review third-party dependencies and their licenses before adding them to `requirements.txt`.

## 15. Known Limitations

- OpenRouter free models allow 50 requests per day (1,000 per day once the account has $10 of credit). A typical run makes roughly `modules + 8` calls, about 12 to 20. When every model is rate-limited, the client uses the local Ollama model if one is configured, and otherwise backs off before giving up; retrying resumes from cached steps.
- Free OpenRouter models are withdrawn without notice and then fail with HTTP 404; replace them in `.env`.
- The web UI has no authentication and runs one job at a time.
- Scanned PDFs without a text layer cannot be read; OCR them first.
- Only `.pdf`, `.docx`, `.xlsx`, `.md` and `.txt` inputs are supported. Older `.xls` workbooks must be saved as `.xlsx` first, and password-protected workbooks cannot be read. Excel formulas are read as the value Excel last calculated.
- The embedding model and stop-word list are English, so retrieval works best on English documents.
- Very large document sets are summarised hierarchically for the scope and specification analysis, so those two sections rest on notes rather than the full text; the requirements themselves are still extracted from the original passages.
- A 4B to 7B local model is slower and less thorough than the hosted models; review its output with that in mind.
- Checkpoints are reused only for identical inputs and settings. Editing one document starts a new run (cached model replies still make unchanged requests instant).
- The page limit cannot drop requirements, so an FRD with several hundred of them can still exceed it after every condensing step; the run then logs a warning with the estimated length.

## 16. Future Enhancements

Proposed, not yet scheduled:

- An automated test suite: unit tests for ingest, retrieval, ID assignment and open-question merging, and integration tests on recorded model replies.
- Authentication for the web UI, so it can be shared on a network.
- A persistent job store, so jobs survive a server restart.
- OCR for scanned PDFs.
- More input formats, such as `.xlsx`, `.pptx`, `.html` and `.eml`.
- Automatic clean-up of old `runs/` and `.cache/` data.
- Support for non-English source documents.

## 17. Contributing

### Reporting bugs and proposing features

Open an issue on the repository. For a bug, include the command or the web steps, the console log and the output of `python -m specforge --version`. For a feature, describe the problem it solves and an example input.

### Repository and branches

The code is hosted publicly at https://github.com/Ranjit1407/specforge. After cloning, `origin` already points at GitHub.

- `main` is always runnable. Releases are tagged on it (`v1.0.0` to `v2.1.0`).
- Do work on short-lived branches: `feature/<topic>`, `fix/<topic>`, `docs/<topic>`, or `prompt/<prompt-id>-v<version>` for prompt changes.
- Merge back with a pull request, or locally with `git merge --no-ff <branch>`, after the checks in [Testing](#12-testing) pass.

### Coding standards

- Python 3.11+ with type hints and the standard library first.
- Do not add a dependency without a clear need. When you do, add it to `requirements.txt` with a minimum version.
- Prompt text belongs only in `prompts/`. Code refers to prompts by id.
- Settings belong in `config.py` or `.env`. Credentials are never hardcoded.
- Messages shown to users are plain language, without stack traces, model names or raw API errors.
- The web UI stays a single static file with no build step. Keep dark mode and the narrow-screen layout working.

### Submitting a change

1. Set up the environment as in [Installation and Setup](#7-installation-and-setup) and create a branch.
2. Make the change and run the checks in [Testing](#12-testing).
3. Update the documentation in the same change: this README and `sync-readme` for prompt changes.
4. Commit following the rules below and open a pull request that describes the change, how you checked it, and any prompt versions it introduces.

### Commit messages

- Make one logical change per commit, so it can be reviewed and reverted on its own.
- Subject: an imperative summary of up to about 72 characters, for example `Accept files, folders and nested folders with per-file tracking`.
- Body: what changed and why, wrapped at about 72 characters.
- Prompt changes: start the subject with `prompt(<id>): v<version>`, for example `prompt(reviewer): v1.1.0 flag unmeasurable performance terms`, and commit the new prompt file together with the regenerated README.
- Releases: `Release X.Y.Z`.

### What is never committed

`.gitignore` excludes secrets (`.env` and every `.env.*` except `.env.example`, key and credential files), the virtual environment, Python caches, run-time data (`.cache/`, `runs/`, `output/`, logs) and editor or OS files. `.gitattributes` stores text with LF line endings and treats Word and PDF files as binary.

- Check that a file is ignored: `git check-ignore -v .env`
- Review what you are about to commit: `git status` and `git diff --staged`

### Versioning and releases

The application follows semantic versioning (MAJOR.MINOR.PATCH). The version lives in [specforge/__init__.py](specforge/__init__.py) and is shown by `python -m specforge --version`.

- **MAJOR**: incompatible changes to CLI options, web API endpoints, the `frd.json` structure or configuration variables.
- **MINOR**: new, backward-compatible functionality.
- **PATCH**: backward-compatible bug fixes.

Prompts have their own versions, described in [Changing a prompt](#changing-a-prompt).

To make a release:

```bash
# 1. update __version__ in specforge/__init__.py
git add specforge/__init__.py
git commit -m "Release 2.2.0"
git tag -a v2.2.0 -m "SpecForge 2.2.0: <one-line summary>"
git push origin main --tags
```

### Common Git commands

| Task | Command |
| --- | --- |
| See what changed | `git status`, `git diff`, `git diff --staged` |
| Stage and commit | `git add <files>`, then `git commit` |
| History | `git log --oneline --decorate --graph` |
| History of one prompt | `git log --oneline -- prompts/runtime/reviewer/` |
| Start a branch | `git switch -c feature/<topic>` |
| Switch branch | `git switch main` |
| Merge a branch | `git switch main`, then `git merge --no-ff feature/<topic>` |
| Update from the remote | `git pull --rebase` |
| Publish a branch | `git push -u origin feature/<topic>` |
| Publish main and tags | `git push`, then `git push origin --tags` |
| List and inspect releases | `git tag -n`, `git show v2.1.0` |
| Compare two releases | `git diff v2.0.0 v2.1.0 --stat` |
| Undo a commit safely | `git revert <commit>` (adds a new commit; history is kept) |
| Set work aside | `git stash -u`, later `git stash pop` |

### Prompt management

Every prompt SpecForge sends to a model is a versioned file under `prompts/`, not a string inside the code. The requests used to build the project are stored the same way, so the whole prompt history can be searched, reviewed, reused and tracked in Git.

```
prompts/
├── runtime/                    loaded by the application at run time
│   └── <prompt_id>/
│       ├── 1.0.0.toml          older versions stay as history
│       └── 1.1.0.toml          the highest version is the one in use
└── development/                requests used to build SpecForge (documentation only)
    └── <prompt_id>/<version>.toml
```

Each file holds one version of one prompt:

| Field | Meaning |
| --- | --- |
| `id`, `version` | Identifier (matches the folder) and semantic version (matches the file name) |
| `title`, `purpose` | What the prompt is for |
| `kind` | `template` (filled with `str.format`), `fragment` (shared text inserted into templates) or `development` |
| `date`, `changes` | When this version was made, and what changed and why |
| `used_by`, `variables`, `output` | Runtime prompts: the calling code, the `{placeholders}` it fills, and the expected reply |
| `status`, `outcome` | Development prompts: implemented, reverted and so on, and what the request produced |
| `template` | The prompt text, as a TOML literal string (`'''...'''`), so braces and backslashes need no escaping |

The code asks for prompts by id, for example `prompts.render("scope_analyst", ...)` or `prompts.text("grounding")`, and [specforge/prompts.py](specforge/prompts.py) loads the highest version. Shared instructions such as the grounding rule are fragments, so each instruction is stored once.

#### Prompt commands

```bash
python -m specforge.prompts list                      # current version of every prompt
python -m specforge.prompts list --category development
python -m specforge.prompts show scope_analyst         # text and metadata (--version X for an older one)
python -m specforge.prompts history scope_analyst      # every version with its change notes
python -m specforge.prompts search acceptance criteria # all versions containing these words
python -m specforge.prompts bump scope_analyst         # copy the current version to the next one
python -m specforge.prompts check                      # validate files, versions, secrets, README sync
python -m specforge.prompts sync-readme                # regenerate the catalog below
```

#### Changing a prompt

1. Create the next version: `python -m specforge.prompts bump <id> --part minor`. The current file is never edited; it stays as history.
2. Edit the new file's `template`, and replace the `changes` placeholder with what changed and why.
3. Run `python -m specforge.prompts check`, then `python -m specforge.prompts sync-readme`.
4. Test with a real run. Cached replies are keyed by the exact prompt text, so a changed prompt always calls the model again.
5. Commit the new file and README together, for example `git commit -m "prompt(scope_analyst): v1.1.0 ask for 3-12 modules"`.

Choose the version part like this:

- **MAJOR**: the placeholders or the required reply shape change. The calling code must change in the same commit.
- **MINOR**: instructions or wording change in a way meant to change results.
- **PATCH**: typos or formatting, with no intended change in behaviour.

To roll back, bump again and paste the older text, so history only moves forward. `check` rejects a new version whose text equals the previous one, a `changes` note left as the placeholder, placeholders that do not match `variables`, and anything that looks like an API key or token.

### Prompt catalog

The tables below are generated from `prompts/` by `sync-readme`, and `check` fails when they drift, so they always match what the application uses. They list every prompt and every version; the full text is shown for the runtime prompts in use, and every other version links to its file. Version 1.0.0 of each original runtime prompt is the text that was in the code when the catalog was created; later versions record each change and why.

<!-- BEGIN GENERATED: prompt catalog. Edit prompts/ and run `python -m specforge.prompts sync-readme`. -->

#### Runtime prompts

These are sent to the model by the application. Templates are filled with `str.format`; fragments are shared instructions inserted into templates. Expand a prompt to read the version in use.

| Prompt | Version | Kind | Purpose | Used by | Output |
| --- | --- | --- | --- | --- | --- |
| `document_reader` | [1.1.0](prompts/runtime/document_reader/1.1.0.toml) | template | For document sets larger than full_context_words, condenses each part into dense notes under fixed FRD headings, keeping excerpt IDs so later agents can still cite sources. Not called when the whole set fits the context budget. | specforge/agents.py: document_reader() | Plain-text notes (LLM.complete) |
| `scope_analyst` | [2.0.0](prompts/runtime/scope_analyst/2.0.0.toml) | template | Establishes the project context from the whole material (or the reader's notes): title, purpose, scope in and out, user roles with responsibilities and access, named people and sign-off authorities, open questions, and the functional modules with search queries in the documents' own vocabulary. | specforge/agents.py: scope_analyst() | JSON validated as models.ProjectContext |
| `specification_analyst` | [1.0.0](prompts/runtime/specification_analyst/1.0.0.toml) | template | Captures the FRD's supporting sections from the whole material: assumptions, dependencies, workflow statuses, non-functional requirements, integrations, UI guidelines and any existing UI standard, plus open questions in these areas. | specforge/agents.py: specification_analyst() | JSON validated as models.Specification |
| `requirements_extractor` | [2.2.0](prompts/runtime/requirements_extractor/2.2.0.toml) | template | Runs once per module on the passages retrieved for it and extracts every supported functional requirement, one behaviour each, with priority, acceptance criteria and citations. | specforge/agents.py: requirements_extractor() | JSON validated as models.RequirementList |
| `coverage_sweep` | [2.2.0](prompts/runtime/coverage_sweep/2.2.0.toml) | template | Re-reads passages that no requirement cites yet and extracts only the requirements the existing set misses, assigning each to a module. | specforge/agents.py: coverage_sweep() | JSON validated as models.RequirementList |
| `reviewer` | [2.1.0](prompts/runtime/reviewer/2.1.0.toml) | template | Reviews the numbered requirement set as a whole and reports duplicates to merge, requirements that are ambiguous, conflicting, incomplete or untestable, and open questions for stakeholders. | specforge/agents.py: reviewer() | JSON validated as models.Review |
| `refiner` | [2.2.0](prompts/runtime/refiner/2.2.0.toml) | template | Rewrites only the requirements the reviewer flagged, using their cited and related passages; issues the sources cannot resolve are explained in notes for stakeholders. | specforge/agents.py: refiner() | JSON validated as models.RequirementList |
| `requirements_consolidator` | [1.0.0](prompts/runtime/requirements_consolidator/1.0.0.toml) | template | Condenses one batch of a module's detailed requirements into the concise FRD's capability-level functional requirements, business rules, validations with their failure handling, and merged open questions, each listing the detailed requirements it covers. | specforge/agents.py: consolidate() | JSON validated as models.Consolidation |
| `writer` | [2.0.0](prompts/runtime/writer/2.0.0.toml) | template | Writes the Objective (initiative and document purpose, and how each audience uses the document), the Overview and the Purpose of the Initiative from the project context and final requirements, without adding features. | specforge/agents.py: writer() | JSON validated as models.Summary |
| `access_analyst` | [1.0.0](prompts/runtime/access_analyst/1.0.0.toml) | template | Defines role-based access: testable authorization requirements (RBAR) and a matrix of each role's scope, allowed actions and restrictions, consistent with the functional requirements and supported by the sources. | Retired in dev-18 (concise FRD): the 8-section FRD has no role-based access sections; replaced by requirements_consolidator | JSON validated as models.AccessModel |
| `use_case_writer` | [1.1.0](prompts/runtime/use_case_writer/1.1.0.toml) | template | Expands the final functional requirements into detailed use cases: user story, roles, preconditions, step-by-step actions, business rules, expected result, exception handling and source traceability. | Retired in dev-18 (concise FRD): the 8-section FRD has no use case section; replaced by requirements_consolidator | JSON validated as models.UseCaseList |
| `document_consolidator` | [1.1.0](prompts/runtime/document_consolidator/1.1.0.toml) | template | Hierarchical summarization: merges the Document Reader's notes on several parts into one set of notes when all the notes together are still too large for the analysts' context, without losing requirements, rules, values or excerpt IDs. | specforge/agents.py: _consolidate() | Plain-text notes (LLM.complete) |
| `json_repair` | [1.0.0](prompts/runtime/json_repair/1.0.0.toml) | template | Sent back to the model when a reply is not valid JSON or does not match the expected schema, asking it to fix the structure without dropping content. | specforge/llm.py: LLM.complete_json() | Corrected JSON in the originally requested shape |
| `grounding` | [1.1.0](prompts/runtime/grounding/1.1.0.toml) | fragment | Shared instruction that keeps every agent tied to the source material: no invented features, values, roles, people or rules; empty fields where the sources are silent; source terminology preserved; conflicts reported as open questions. | Inserted as {grounding} into every agent template except the writer and JSON repair | Text fragment |
| `priority_rules` | [1.0.0](prompts/runtime/priority_rules/1.0.0.toml) | fragment | Shared rule for assigning Critical, High, Medium or Low only when the sources support it, mapping MoSCoW-style and P1-P3 terms, and recording the source wording; otherwise To be confirmed. | Inserted as {priority_rules} into requirements_extractor, coverage_sweep, refiner and access_analyst | Text fragment |
| `requirement_fields` | [2.0.0](prompts/runtime/requirement_fields/2.0.0.toml) | fragment | Shared definition of the fields every extracted requirement must carry: a 3-8 word title, one testable 'The system shall' sentence, actor, priority with its source basis, inputs and outputs, business rules, 2-4 measurable acceptance criteria and at least one source citation. | Inserted as {fields} into requirements_extractor and coverage_sweep | Text fragment |

<details>
<summary><code>document_reader</code> v1.1.0: Agent 1: Document Reader</summary>

**Purpose:** For document sets larger than full_context_words, condenses each part into dense notes under fixed FRD headings, keeping excerpt IDs so later agents can still cite sources. Not called when the whole set fits the context budget.  
**Used by:** specforge/agents.py: document_reader()  
**Variables:** `{part}`, `{parts}`, `{grounding}`, `{excerpts}`  
**Output:** Plain-text notes (LLM.complete)  
**File:** [prompts/runtime/document_reader/1.1.0.toml](prompts/runtime/document_reader/1.1.0.toml)

```text
You are a business analyst reading part {part} of {parts} of a project's source documents.

Write dense notes on everything in this part that matters for a Functional Requirements Document, under these headings:
Purpose and goals; Users, roles and permissions; People, approvers and contacts; Features and behaviours; Business rules and exact values; Priorities; Workflow statuses; Data and records; Integrations and external systems; User interface; Non-functional needs and constraints; Assumptions and dependencies; Explicitly out of scope; Open issues or conflicts.

Put the excerpt IDs in brackets after each point, e.g. [D1-004]. Skip a heading when this part says nothing about it. {grounding}

EXCERPTS:
{excerpts}
```

</details>

<details>
<summary><code>scope_analyst</code> v2.0.0: Agent 2: Scope Analyst</summary>

**Purpose:** Establishes the project context from the whole material (or the reader's notes): title, purpose, scope in and out, user roles with responsibilities and access, named people and sign-off authorities, open questions, and the functional modules with search queries in the documents' own vocabulary.  
**Used by:** specforge/agents.py: scope_analyst()  
**Variables:** `{grounding}`, `{title_hint}`, `{material}`  
**Output:** JSON validated as models.ProjectContext  
**File:** [prompts/runtime/scope_analyst/2.0.0.toml](prompts/runtime/scope_analyst/2.0.0.toml)

```text
You are a senior business analyst preparing a Functional Requirements Document (FRD).
Read the source material below, whatever domain it is from, and establish the project context:

- title and purpose: the system or initiative name, and 2-3 sentences on the business problem, the goal and the expected outcome.
- scope_in and scope_out: the functionality, modules, integrations and workflows the sources include, and those they explicitly exclude.
- roles: every end-user role or external actor that uses the system, with a description, its responsibilities and any access level or restriction the sources state.
- people: named individuals in the sources (authors, approvers, sponsors, team members), with their title and contact details exactly as written. Set signoff_authority to true only when the sources say the person approves or signs off. Never invent names, titles or contact details.
- modules: the functional modules of the system, meaning distinct capability areas named after what the system does in this domain, not after document sections. Use as many as the material needs, usually 3 to 10; a small system may need only 2. Every feature in the material should belong to one module. For each module write 3 or 4 short search queries in the vocabulary of the sources; they will be used to retrieve the evidence for that module's requirements.
- open_questions: conflicting statements, unclear scope or missing information about the above that stakeholders must resolve.

Cite the supporting excerpt IDs in every "sources" list. {grounding}

Return only a JSON object of this shape:
{{
  "title": "system or project name",
  "purpose": "2-3 sentences",
  "scope_in": ["capability in scope"],
  "scope_out": ["item explicitly out of scope"],
  "roles": [{{"role": "role name", "description": "", "responsibilities": [""], "access": "", "sources": ["D1-001"]}}],
  "people": [{{"name": "", "title": "", "email": "", "phone": "", "signoff_authority": false, "sources": ["D1-001"]}}],
  "modules": [{{"name": "module name", "description": "what this module does", "search_queries": ["query"]}}],
  "open_questions": [{{"question": "", "sources": ["D1-001"], "owner": ""}}]
}}
{title_hint}
{material}
```

</details>

<details>
<summary><code>specification_analyst</code> v1.0.0: Agent 3: Specification Analyst</summary>

**Purpose:** Captures the FRD's supporting sections from the whole material: assumptions, dependencies, workflow statuses, non-functional requirements, integrations, UI guidelines and any existing UI standard, plus open questions in these areas.  
**Used by:** specforge/agents.py: specification_analyst()  
**Variables:** `{title}`, `{grounding}`, `{material}`  
**Output:** JSON validated as models.Specification  
**File:** [prompts/runtime/specification_analyst/1.0.0.toml](prompts/runtime/specification_analyst/1.0.0.toml)

```text
You are a senior business analyst completing the supporting sections of the Functional Requirements Document for {title}.
Read the source material below and capture everything it says in these areas. Leave a list empty when the sources say nothing about it.

- assumptions: statements the sources treat as given or assume to be true.
- dependencies: systems, teams, data, decisions, approvals, timelines or budgets the initiative depends on, each with a short description.
- statuses: workflow or record statuses (for example of an order, request or appointment), with a description and the transition or condition that leads to each, where stated.
- non_functional: non-functional requirements, each with a category (Performance, Security, Availability, Scalability, Reliability, Usability, Accessibility, Maintainability, Auditability, Data protection, or another fitting name). Regulatory and compliance obligations belong here. Keep exact targets and never add targets the sources do not give.
- integrations: external systems the solution exchanges data with, with the purpose, data exchanged, direction, authentication, trigger or frequency, error handling and dependency, where the sources say.
- ui_guidelines: user-interface requirements by area (Navigation, Screens, Forms, Tables, Filters, Search, Pagination, Buttons and actions, Role-based visibility, Validation messages, Common behaviour).
- ui_standards: if the sources say to follow an existing application's UI standards or design system, state that in one sentence that names it; otherwise leave it empty.
- open_questions: conflicting statements or missing information in these areas that stakeholders must resolve.

Cite the supporting excerpt IDs in every "sources" list. {grounding}

Return only a JSON object of this shape:
{{
  "assumptions": [{{"assumption": "", "sources": ["D1-001"]}}],
  "dependencies": [{{"dependency": "", "description": "", "sources": []}}],
  "statuses": [{{"status": "", "description": "", "transition": "", "sources": []}}],
  "non_functional": [{{"category": "", "requirement": "", "sources": []}}],
  "integrations": [{{"system": "", "purpose": "", "data_exchanged": "", "direction": "", "authentication": "", "trigger": "", "error_handling": "", "dependency": "", "sources": []}}],
  "ui_guidelines": [{{"area": "", "guideline": "", "sources": []}}],
  "ui_standards": "",
  "open_questions": [{{"question": "", "sources": [], "owner": ""}}]
}}

{material}
```

</details>

<details>
<summary><code>requirements_extractor</code> v2.2.0: Agent 4: Requirements Extractor</summary>

**Purpose:** Runs once per module on the passages retrieved for it and extracts every supported functional requirement, one behaviour each, with priority, acceptance criteria and citations.  
**Used by:** specforge/agents.py: requirements_extractor()  
**Variables:** `{module}`, `{title}`, `{description}`, `{others}`, `{fields}`, `{priority_rules}`, `{grounding}`, `{excerpts}`, `{project_context}`  
**Output:** JSON validated as models.RequirementList  
**File:** [prompts/runtime/requirements_extractor/2.2.0.toml](prompts/runtime/requirements_extractor/2.2.0.toml)

```text
You are a business analyst writing the functional requirements for the "{module}" module of {title}.

{project_context}

Module scope: {description}
Other modules (leave their requirements to them): {others}

Extract every functional requirement for this module that the source excerpts support. A functional requirement is a behaviour the system must perform. Split compound statements so each requirement covers one behaviour. When several excerpts state the same requirement, or a later comment, email or change request clarifies it, write it once in its clarified form and cite every supporting excerpt. Put authorization conditions (who may view, create, change or approve something) in business_rules. Anything the project context lists as out of scope (for example a future roadmap item) is not a requirement of this document: do not write a requirement for it.

{fields}

{priority_rules}

{grounding} If the excerpts hold nothing for this module, return an empty list.

Return only a JSON object of this shape:
{{"requirements": [{{"title": "", "description": "The system shall ...", "actor": "", "priority": "To be confirmed", "priority_basis": "", "inputs": [], "outputs": [], "business_rules": [], "acceptance_criteria": [], "sources": ["D1-001"]}}]}}

SOURCE EXCERPTS:
{excerpts}
```

</details>

<details>
<summary><code>coverage_sweep</code> v2.2.0: Agent 5: Coverage Sweep</summary>

**Purpose:** Re-reads passages that no requirement cites yet and extracts only the requirements the existing set misses, assigning each to a module.  
**Used by:** specforge/agents.py: coverage_sweep()  
**Variables:** `{title}`, `{modules}`, `{fields}`, `{priority_rules}`, `{grounding}`, `{existing}`, `{excerpts}`, `{project_context}`  
**Output:** JSON validated as models.RequirementList  
**File:** [prompts/runtime/coverage_sweep/2.2.0.toml](prompts/runtime/coverage_sweep/2.2.0.toml)

```text
You are a business analyst checking that the FRD for {title} misses nothing.

{project_context}

No requirement cites the excerpts below yet. Many may be background with no requirements in them. Extract only the functional requirements they contain that the existing requirements do not already cover, and assign each to the best-fitting module: {modules}.

{fields}
- module: one of the module names above, spelled exactly.

{priority_rules}

Anything the project context lists as out of scope (for example a future roadmap item) is not a requirement of this document: do not write a requirement for it.
{grounding} Returning an empty list is fine when there is nothing new.

Return only a JSON object of this shape:
{{"requirements": [{{"module": "", "title": "", "description": "The system shall ...", "actor": "", "priority": "To be confirmed", "priority_basis": "", "inputs": [], "outputs": [], "business_rules": [], "acceptance_criteria": [], "sources": ["D1-001"]}}]}}

EXISTING REQUIREMENTS:
{existing}

UNCITED EXCERPTS:
{excerpts}
```

</details>

<details>
<summary><code>reviewer</code> v2.1.0: Agent 6: Reviewer</summary>

**Purpose:** Reviews the numbered requirement set as a whole and reports duplicates to merge, requirements that are ambiguous, conflicting, incomplete or untestable, and open questions for stakeholders.  
**Used by:** specforge/agents.py: reviewer()  
**Variables:** `{title}`, `{requirements}`, `{project_context}`  
**Output:** JSON validated as models.Review  
**File:** [prompts/runtime/reviewer/2.1.0.toml](prompts/runtime/reviewer/2.1.0.toml)

```text
You are a requirements quality reviewer for the FRD of {title}.

{project_context}

Review the requirements below as a set and report:
1. merges: requirements that describe the same behaviour or rule, even when worded differently or placed in different modules. Name the one to keep and the ones to drop.
2. issues: requirements that are ambiguous (vague words such as "fast", "easy", "appropriate"), conflicting with another requirement, incomplete (missing a rule, limit or outcome), untestable, or whose acceptance criteria are not measurable. Give a concrete note saying what is wrong.
3. open_questions: decisions the stakeholders must make before build, such as conflicting statements the sources do not resolve, missing values and unclear scope. For each give the related requirement IDs, the excerpt IDs it comes from (taken from those requirements' sources), and the owner if the sources name who should decide.

Report only real problems; an empty list is fine.

Return only a JSON object of this shape:
{{"merges": [{{"keep": "FR-001", "drop": ["FR-007"], "reason": ""}}],
 "issues": [{{"req_id": "FR-002", "type": "ambiguous|conflict|incomplete|untestable", "note": ""}}],
 "open_questions": [{{"question": "", "related_requirements": ["FR-001"], "sources": ["D1-004"], "owner": ""}}]}}

REQUIREMENTS:
{requirements}
```

</details>

<details>
<summary><code>refiner</code> v2.2.0: Agent 7: Refiner</summary>

**Purpose:** Rewrites only the requirements the reviewer flagged, using their cited and related passages; issues the sources cannot resolve are explained in notes for stakeholders.  
**Used by:** specforge/agents.py: refiner()  
**Variables:** `{priority_rules}`, `{grounding}`, `{flagged}`, `{excerpts}`, `{project_context}`  
**Output:** JSON validated as models.RequirementList  
**File:** [prompts/runtime/refiner/2.2.0.toml](prompts/runtime/refiner/2.2.0.toml)

```text
You are a business analyst fixing requirements that a reviewer flagged.

{project_context}

For each requirement below, rewrite it to resolve the reviewer's note using the source excerpts: make it specific, testable and unambiguous, add the missing rule or value, and make its acceptance criteria measurable. Keep its id.
If the sources cannot resolve the issue (for example two sources conflict), keep the best supported wording and put a one-sentence explanation in "notes" so a stakeholder can decide. Do not resolve the conflict yourself.
Leave "notes" empty when the issue is resolved. Every note becomes an open question for stakeholders, so never use it to describe what you changed or to quote the sources.

{priority_rules}

{grounding}

Return only a JSON object of this shape, with one entry per flagged requirement:
{{"requirements": [{{"id": "FR-001", "title": "", "description": "The system shall ...", "actor": "", "priority": "To be confirmed", "priority_basis": "", "inputs": [], "outputs": [], "business_rules": [], "acceptance_criteria": [], "sources": ["D1-001"], "notes": []}}]}}

FLAGGED REQUIREMENTS (with reviewer notes):
{flagged}

SOURCE EXCERPTS:
{excerpts}
```

</details>

<details>
<summary><code>requirements_consolidator</code> v1.0.0: Agent 8: Requirements Consolidator</summary>

**Purpose:** Condenses one batch of a module's detailed requirements into the concise FRD's capability-level functional requirements, business rules, validations with their failure handling, and merged open questions, each listing the detailed requirements it covers.  
**Used by:** specforge/agents.py: consolidate()  
**Variables:** `{title}`, `{project_context}`, `{module}`, `{description}`, `{max_requirements}`, `{grounding}`, `{requirements}`  
**Output:** JSON validated as models.Consolidation  
**File:** [prompts/runtime/requirements_consolidator/1.0.0.toml](prompts/runtime/requirements_consolidator/1.0.0.toml)

```text
You are a senior business analyst condensing detailed requirements into a concise Functional Requirements Document for {title}.

{project_context}

Below are detailed requirements already extracted from the sources for the module "{module}" ({description}). Each has an id (R1, R2, ...). Their notes and open_questions are issues raised earlier that are not resolved. Rewrite them as the content of a concise FRD:

1. requirements: at most {max_requirements} functional requirements, each describing one business capability: what the system does, including its processing, in one or two "The system shall ..." sentences (description); the data it takes and produces (inputs, outputs); and 1-3 expected results a tester can check. Merge detailed requirements that are steps, fields or checks of the same capability, and write fewer requirements when they all belong to one capability. Never merge behaviours with different purposes.
2. business_rules: the conditions, thresholds, decision logic, calculations and exceptions that govern those capabilities. Keep every value, limit, code and condition exactly as written. When several detailed requirements apply the same kind of rule to different elements, write one rule that lists each element with its own value, for example "Maximum lengths: Name 140, Street Name 70, Town Name 35 characters."
3. validations: field and business validations (mandatory elements, formats, lengths, code lists, multiplicity, cross-field checks). In on_failure, give the rejection, error code or exception handling the requirements state; leave it empty when they do not state one. Group checks of the same kind as for business rules, keeping every element and value.
4. open_questions: the notes and open questions given with the requirements, with duplicates merged into one question, and any conflict, gap or ambiguity among these requirements that a stakeholder must decide. Do not answer them yourself.

In every item, "covers" lists the ids of all the detailed requirements it is based on. Every detailed requirement must be covered by a functional requirement, and every rule, value and validation they contain must appear in business_rules or validations. Do not put the same rule in both. Do not add a rule, value, validation, error handling or behaviour the detailed requirements do not state.

{grounding}

Return only a JSON object of this shape:
{{"requirements": [{{"title": "", "description": "The system shall ...", "inputs": [], "outputs": [], "expected_results": [], "covers": ["R1", "R2"]}}],
 "business_rules": [{{"rule": "", "covers": ["R1"]}}],
 "validations": [{{"check": "", "on_failure": "", "covers": ["R2"]}}],
 "open_questions": [{{"question": "", "covers": ["R3"]}}]}}

DETAILED REQUIREMENTS:
{requirements}
```

</details>

<details>
<summary><code>writer</code> v2.0.0: Agent 10: Writer</summary>

**Purpose:** Writes the Objective (initiative and document purpose, and how each audience uses the document), the Overview and the Purpose of the Initiative from the project context and final requirements, without adding features.  
**Used by:** specforge/agents.py: writer()  
**Variables:** `{title}`, `{purpose}`, `{scope}`, `{requirements}`  
**Output:** JSON validated as models.Summary  
**File:** [prompts/runtime/writer/2.0.0.toml](prompts/runtime/writer/2.0.0.toml)

```text
You are a technical writer finishing the Functional Requirements Document for {title}.

Project purpose: {purpose}
In scope: {scope}

REQUIREMENTS BY MODULE:
{requirements}

Based only on the information above, and adding no new features, write for business readers:
- objective: a paragraph stating the objective of the initiative and the purpose of this document, then a paragraph on how stakeholders, developers, testers, reviewers and approvers will use it. Separate the paragraphs with a blank line.
- overview: a concise overview of the proposed system or initiative and its main capabilities.
- initiative_purpose: the business purpose of the initiative and its expected outcome.

Return only a JSON object of this shape:
{{"objective": "", "overview": "", "initiative_purpose": ""}}
```

</details>

<details>
<summary><code>access_analyst</code> v1.0.0: Agent 8: Access Analyst</summary>

**Purpose:** Defines role-based access: testable authorization requirements (RBAR) and a matrix of each role's scope, allowed actions and restrictions, consistent with the functional requirements and supported by the sources.  
**Used by:** Retired in dev-18 (concise FRD): the 8-section FRD has no role-based access sections; replaced by requirements_consolidator  
**Variables:** `{title}`, `{roles}`, `{requirements}`, `{priority_rules}`, `{grounding}`, `{excerpts}`  
**Output:** JSON validated as models.AccessModel  
**File:** [prompts/runtime/access_analyst/1.0.0.toml](prompts/runtime/access_analyst/1.0.0.toml)

```text
You are a business analyst defining role-based access for the Functional Requirements Document of {title}.

USER ROLES:
{roles}

FUNCTIONAL REQUIREMENTS:
{requirements}

Using the requirements and the source excerpts below, define:
- access_requirements: authorization requirements only, each a testable "The system shall ..." statement about which role may or may not access, view, create, modify, delete, assign or approve something. Do not restate functional behaviour that has no access condition; that is already in the functional requirements. Give its module, priority, priority_basis, 2-3 measurable acceptance criteria and the supporting excerpt IDs.
- matrix: one row per role with its access scope, the actions it is allowed and its restrictions. It must agree with the access requirements and the functional requirements.
- open_questions: access rules the sources leave unclear or contradictory, with the related requirement IDs.

{priority_rules}

Base every entry on what the requirements and excerpts say about roles and permissions; never grant or deny access the sources do not support. {grounding}

Return only a JSON object of this shape:
{{"access_requirements": [{{"requirement": "The system shall ...", "module": "", "priority": "To be confirmed", "priority_basis": "", "acceptance_criteria": [""], "sources": ["D1-001"]}}],
 "matrix": [{{"role": "", "scope": "", "allowed_actions": [""], "restrictions": [""], "sources": ["D1-001"]}}],
 "open_questions": [{{"question": "", "related_requirements": ["FR-001"], "sources": [], "owner": ""}}]}}

SOURCE EXCERPTS:
{excerpts}
```

</details>

<details>
<summary><code>use_case_writer</code> v1.1.0: Agent 9: Use Case Writer</summary>

**Purpose:** Expands the final functional requirements into detailed use cases: user story, roles, preconditions, step-by-step actions, business rules, expected result, exception handling and source traceability.  
**Used by:** Retired in dev-18 (concise FRD): the 8-section FRD has no use case section; replaced by requirements_consolidator  
**Variables:** `{title}`, `{roles}`, `{statuses}`, `{grounding}`, `{requirements}`, `{excerpts}`, `{project_context}`  
**Output:** JSON validated as models.UseCaseList  
**File:** [prompts/runtime/use_case_writer/1.1.0.toml](prompts/runtime/use_case_writer/1.1.0.toml)

```text
You are a business analyst writing the detailed use cases of the Functional Requirements Document for {title}.

{project_context}

User roles: {roles}
Workflow statuses: {statuses}

Group the functional requirements below into use cases: one use case per distinct user goal, each covering one or more related requirements. Every requirement must belong to at least one use case. For each use case give:
- name: a short verb phrase, e.g. "Book an appointment".
- module: the module of its requirements.
- user_story: "As a [user role], I want to [action] so that [business outcome]."
- roles: the user roles involved.
- preconditions: what must be true before it can start.
- actions: the user and system interactions, one step per item, in order.
- business_rules: the rules, validations and authorization conditions that apply.
- expected_result: the outcome after successful execution.
- exceptions: how the system behaves when validation fails, access is denied, required information is missing or the operation cannot complete.
- requirements: the IDs of the requirements it covers.
- sources: the excerpt IDs that support it.

Take everything from the requirements and the source excerpts. Where they do not describe a precondition, result or exception, leave it empty instead of inventing one. {grounding}

Return only a JSON object of this shape:
{{"use_cases": [{{"name": "", "module": "", "user_story": "As a ..., I want to ... so that ...", "roles": [""], "preconditions": [""], "actions": ["The user ...", "The system ..."], "business_rules": [""], "expected_result": "", "exceptions": [""], "requirements": ["FR-001"], "sources": ["D1-001"]}}]}}

REQUIREMENTS:
{requirements}

SOURCE EXCERPTS:
{excerpts}
```

</details>

<details>
<summary><code>document_consolidator</code> v1.1.0: Agent 1b: Document Consolidator</summary>

**Purpose:** Hierarchical summarization: merges the Document Reader's notes on several parts into one set of notes when all the notes together are still too large for the analysts' context, without losing requirements, rules, values or excerpt IDs.  
**Used by:** specforge/agents.py: _consolidate()  
**Variables:** `{groups}`, `{grounding}`, `{notes}`, `{max_words}`  
**Output:** Plain-text notes (LLM.complete)  
**File:** [prompts/runtime/document_consolidator/1.1.0.toml](prompts/runtime/document_consolidator/1.1.0.toml)

```text
You are a business analyst merging notes that colleagues wrote on {groups} consecutive parts of one project's source documents.

Rewrite them as one set of notes under the same headings: Purpose and goals; Users, roles and permissions; People, approvers and contacts; Features and behaviours; Business rules and exact values; Priorities; Workflow statuses; Data and records; Integrations and external systems; User interface; Non-functional needs and constraints; Assumptions and dependencies; Explicitly out of scope; Open issues or conflicts.

- Keep every distinct requirement, business rule, exact value, limit, role, workflow step, dependency, constraint and domain term, in the documents' own words.
- Merge points that say the same thing into one, keeping all of their excerpt IDs, e.g. [D1-004, D2-017].
- When parts contradict each other, keep both statements and list the conflict under "Open issues or conflicts" with both IDs.
- Shorten wording, never facts: drop repetition and filler, not content. Every point keeps its excerpt IDs in brackets.
- Keep the merged notes under about {max_words} words. To fit, combine points that share a rule (for example many fields or codes with the same constraint) into one point listing them all with all their excerpt IDs, instead of leaving any rule out.

{grounding}

NOTES:
{notes}
```

</details>

<details>
<summary><code>json_repair</code> v1.0.0: JSON repair</summary>

**Purpose:** Sent back to the model when a reply is not valid JSON or does not match the expected schema, asking it to fix the structure without dropping content.  
**Used by:** specforge/llm.py: LLM.complete_json()  
**Variables:** `{error}`, `{raw}`  
**Output:** Corrected JSON in the originally requested shape  
**File:** [prompts/runtime/json_repair/1.0.0.toml](prompts/runtime/json_repair/1.0.0.toml)

```text
Your previous reply could not be parsed or did not match the required JSON shape.

Error:
{error}

Previous reply:
{raw}

Return the corrected JSON only, with no commentary and no code fences. Keep all the content; fix only the structure.
```

</details>

<details>
<summary><code>grounding</code> v1.1.0: Grounding rule</summary>

**Purpose:** Shared instruction that keeps every agent tied to the source material: no invented features, values, roles, people or rules; empty fields where the sources are silent; source terminology preserved; conflicts reported as open questions.  
**Used by:** Inserted as {grounding} into every agent template except the writer and JSON repair  
**Output:** Text fragment  
**File:** [prompts/runtime/grounding/1.1.0.toml](prompts/runtime/grounding/1.1.0.toml)

```text
Use only the source material. Do not invent features, values, roles, people or rules it does not support. When the sources are silent on something, leave that field empty. Keep the sources' own terminology, and never silently resolve statements that conflict: report them as open questions.
```

</details>

<details>
<summary><code>priority_rules</code> v1.0.0: Priority rules</summary>

**Purpose:** Shared rule for assigning Critical, High, Medium or Low only when the sources support it, mapping MoSCoW-style and P1-P3 terms, and recording the source wording; otherwise To be confirmed.  
**Used by:** Inserted as {priority_rules} into requirements_extractor, coverage_sweep, refiner and access_analyst  
**Output:** Text fragment  
**File:** [prompts/runtime/priority_rules/1.0.0.toml](prompts/runtime/priority_rules/1.0.0.toml)

```text
Priority rules: use "Critical", "High", "Medium" or "Low" only when the sources state or clearly imply the priority, mapping the sources' own scale: critical, blocker or legally required -> Critical; must have, mandatory or P1 -> High; should have or P2 -> Medium; could have, nice to have or P3 -> Low. Otherwise use "To be confirmed". Put the source wording the priority comes from in priority_basis, for example "Must have (BRD 4.2)"; leave it empty for "To be confirmed".
```

</details>

<details>
<summary><code>requirement_fields</code> v2.0.0: Requirement field guide</summary>

**Purpose:** Shared definition of the fields every extracted requirement must carry: a 3-8 word title, one testable 'The system shall' sentence, actor, priority with its source basis, inputs and outputs, business rules, 2-4 measurable acceptance criteria and at least one source citation.  
**Used by:** Inserted as {fields} into requirements_extractor and coverage_sweep  
**Output:** Text fragment  
**File:** [prompts/runtime/requirement_fields/2.0.0.toml](prompts/runtime/requirement_fields/2.0.0.toml)

```text
For each requirement:
- title: 3-8 words.
- description: one "The system shall ..." sentence that is specific, testable, unambiguous and written from a business perspective. Keep exact values from the sources (limits, time windows, amounts, formats) and their terminology. Rewrite informal wording professionally without changing its meaning.
- actor: the user role or external system that triggers or uses it.
- priority and priority_basis: follow the priority rules.
- inputs / outputs: data the behaviour consumes and produces, if the sources say.
- business_rules: rules, validations and authorization conditions that constrain it, if the sources say.
- acceptance_criteria: 2-4 measurable criteria that describe observable system behaviour, in Given/When/Then form where it fits. Each must check this requirement.
- sources: IDs of the excerpts that support it, e.g. ["D1-004"]. At least one.
```

</details>

#### Development prompts

Requests that shaped the current codebase, in order; requests that were later reverted are left out. Version 1.0.0 is the request as originally written (credentials redacted). Later versions are a professional rewrite with the same intent, or the same request restated later. Follow the links, or run `python -m specforge.prompts show <id>`, to read them.

| Prompt | Versions | Status | Date | Request | Outcome |
| --- | --- | --- | --- | --- | --- |
| `dev-01-rag-agent-chain-design` | [1.0.0](prompts/development/dev-01-rag-agent-chain-design/1.0.0.toml), [1.1.0](prompts/development/dev-01-rag-agent-chain-design/1.1.0.toml), [1.2.0](prompts/development/dev-01-rag-agent-chain-design/1.2.0.toml) | answered | 2026-10-01 | Design a RAG agent chain that generates an FRD | Recommended a hybrid-retrieval, multi-agent design with grounding, citations, schema-validated outputs and a review step; this became SpecForge's architecture. |
| `dev-02-build-on-free-models` | [1.0.0](prompts/development/dev-02-build-on-free-models/1.0.0.toml), [1.1.0](prompts/development/dev-02-build-on-free-models/1.1.0.toml), [1.2.0](prompts/development/dev-02-build-on-free-models/1.2.0.toml) | implemented | 2026-10-01 | Build the project on free OpenRouter models | The SpecForge package: ingestion, hybrid retriever, seven-agent pipeline, OpenRouter client with fallback, backoff and caching, CLI, and Word/Markdown/JSON export. |
| `dev-03-upload-frontend` | [1.0.0](prompts/development/dev-03-upload-frontend/1.0.0.toml), [1.1.0](prompts/development/dev-03-upload-frontend/1.1.0.toml), [1.2.0](prompts/development/dev-03-upload-frontend/1.2.0.toml) | implemented | 2026-10-01 | Add a web frontend for uploading documents | Upload page served by FastAPI, with live progress and FRD preview and download. |
| `dev-04-domain-agnostic` | [1.0.0](prompts/development/dev-04-domain-agnostic/1.0.0.toml), [1.1.0](prompts/development/dev-04-domain-agnostic/1.1.0.toml), [1.2.0](prompts/development/dev-04-domain-agnostic/1.2.0.toml) | implemented | 2026-10-01 | Make generation domain-agnostic | Modules, roles and search queries are derived from the documents by the Scope Analyst; domain-specific assumptions were removed and the Document Reader and Coverage Sweep agents were added. |
| `dev-05-web-hosting` | [1.0.0](prompts/development/dev-05-web-hosting/1.0.0.toml), [1.1.0](prompts/development/dev-05-web-hosting/1.1.0.toml), [1.2.0](prompts/development/dev-05-web-hosting/1.2.0.toml) | implemented | 2026-10-01 | Host the application as a local web server | `python -m specforge.web` serves the UI and API at http://127.0.0.1:8000 with a background job queue and progress streaming. |
| `dev-06-bug-fixes-corporate-ui` | [1.0.0](prompts/development/dev-06-bug-fixes-corporate-ui/1.0.0.toml), [1.1.0](prompts/development/dev-06-bug-fixes-corporate-ui/1.1.0.toml) | implemented | 2026-10-01 | Fix bugs and restyle the frontend in a corporate style | Fixes to logging, error messages, cache paths, module de-duplication and exports; a navy and slate UI with a three-step flow, stage descriptions, summary figures and dark mode. |
| `dev-07-repository-cleanup` | [1.0.0](prompts/development/dev-07-repository-cleanup/1.0.0.toml), [1.1.0](prompts/development/dev-07-repository-cleanup/1.1.0.toml), [1.2.0](prompts/development/dev-07-repository-cleanup/1.2.0.toml) | implemented | 2026-10-01 | Remove unused code and files | Two cleanup passes: the first removed dead code, caches, test runs and stale outputs; the second removed an unused prompt field, an unused CSS variable, redundant .gitattributes rules, duplicated README text, local reply and embedding caches and test output. |
| `dev-08-model-and-key-update` | [1.0.0](prompts/development/dev-08-model-and-key-update/1.0.0.toml), [1.1.0](prompts/development/dev-08-model-and-key-update/1.1.0.toml) | implemented | 2026-10-01 | Switch the API key and use Qwen as the primary model | Key stored in .env; Qwen primary with Gemma 4 31B and NVIDIA Nemotron fallbacks; FALLBACK_MODEL accepts a comma-separated list. |
| `dev-09-stop-button` | [1.0.0](prompts/development/dev-09-stop-button/1.0.0.toml), [1.1.0](prompts/development/dev-09-stop-button/1.1.0.toml), [1.2.0](prompts/development/dev-09-stop-button/1.2.0.toml) | implemented | 2026-10-01 | Add a Stop button for long-running jobs | A Stop button appears after 30 seconds, with confirmation; cancelling interrupts in-flight requests and retry waits, and completed steps stay cached for the next run. |
| `dev-10-remove-samples` | [1.0.0](prompts/development/dev-10-remove-samples/1.0.0.toml), [1.1.0](prompts/development/dev-10-remove-samples/1.1.0.toml) | implemented | 2026-10-07 | Remove the bundled sample documents | The samples/ folder was deleted and the README line that referred to it was removed. |
| `dev-11-input-sources` | [1.0.0](prompts/development/dev-11-input-sources/1.0.0.toml), [1.1.0](prompts/development/dev-11-input-sources/1.1.0.toml) | implemented | 2026-10-08 | Support file, folder and CLI inputs with per-file tracking | Release 1.1.0: a shared input collection, validation before processing, content or path deduplication, per-file status reporting, folder upload and the --check option. |
| `dev-12-git-and-prompt-management` | [1.0.0](prompts/development/dev-12-git-and-prompt-management/1.0.0.toml) | implemented | 2026-10-08 | Add Git version control and prompt management | Release 1.2.0: tagged Git history, a hardened .gitignore, the versioned prompt catalog with its CLI, this development prompt history, the README overhaul and release documentation. |
| `dev-13-publish-to-github` | [1.0.0](prompts/development/dev-13-publish-to-github/1.0.0.toml), [1.1.0](prompts/development/dev-13-publish-to-github/1.1.0.toml) | implemented | 2026-10-08 | Publish the project to GitHub | Public repository github.com/Ranjit1407/specforge created; main and tags v1.0.0 to v1.2.0 pushed, and later commits pushed the same way. |
| `dev-14-prompt-history-update` | [1.0.0](prompts/development/dev-14-prompt-history-update/1.0.0.toml), [1.1.0](prompts/development/dev-14-prompt-history-update/1.1.0.toml) | implemented | 2026-10-08 | Update the development prompt history | The reverted Hugging Face (Kimi-K3) request and the request that reverted it were removed and the history renumbered; the GitHub publishing request and the second cleanup request were added. |
| `dev-15-frd-template` | [1.0.0](prompts/development/dev-15-frd-template/1.0.0.toml), [1.1.0](prompts/development/dev-15-frd-template/1.1.0.toml) | implemented | 2026-10-08 | Generate FRDs in the 21-section enterprise template | Release 2.0.0: the 21-section template, Specification Analyst, Access Analyst and Use Case Writer agents, template-scale priorities, FR/RBAR/UC/AS/DEP/NFR/OQ identifiers, merged open questions, traceability status and a server-rendered preview. |
| `dev-16-ollama-fallback` | [1.0.0](prompts/development/dev-16-ollama-fallback/1.0.0.toml), [1.1.0](prompts/development/dev-16-ollama-fallback/1.1.0.toml), [1.2.0](prompts/development/dev-16-ollama-fallback/1.2.0.toml) | implemented | 2026-10-08 | Add a local Ollama fallback | Release 2.1.0: Ollama fallback after a failed round of OpenRouter models, a permanent switch when the quota is exhausted, Ollama-only mode, JSON mode, per-prompt context sizing and cancellable streaming. |
| `dev-17-local-speed-context-resume` | [1.0.0](prompts/development/dev-17-local-speed-context-resume/1.0.0.toml) | implemented | 2026-11-02 | Faster local inference, context preservation and resumable runs | Checkpoint store (SQLAlchemy + Alembic, PostgreSQL or SQLite) for runs, stages, model requests and web jobs with Resume; fixed-context, no-thinking, schema-constrained Ollama requests; budget-sized hierarchical reading, section-aware chunking, project context in retrieval prompts and automatic duplicate merging; pytest suite and benchmarks/compare_frd.py. Fixes from the qwen3.5:4b benchmark: every schema field required (the model had skipped all citations and priorities), a cut-off JSON reply asked again with the free context, extractor notes and Refiner change logs no longer reported as open questions, same-title and rephrased copies merged, requirements that restate an out-of-scope item set aside as open questions, and Windows kept awake during a run. |
| `dev-18-concise-frd` | [1.0.0](prompts/development/dev-18-concise-frd/1.0.0.toml) | implemented | 2026-11-14 | Concise FRD: nine sections, 5-15 pages, consolidated requirements | Nine sections (Introduction, Purpose and Scope, System Overview, Functional Requirements, Business Rules, Validation and Exception Handling, Input and Output Specifications, Assumptions and Dependencies, Open Questions). New Requirements Consolidator stage: per module, detailed requirements become capability-level FRs, business rules (BR) and validations (VR), with citations and priorities derived in code and nothing dropped silently. Access Analyst and Use Case Writer retired; default page limit 15. Decisions taken with the user: 8-section FRD only, consolidation over cutting detail, stop generating use cases and access rules, open questions as a short section 9. |

#### Prompt version history

Every version of every prompt, newest first. Each version links to its file.

| Prompt | Version | Date | Changes |
| --- | --- | --- | --- |
| `document_reader` | [1.1.0](prompts/runtime/document_reader/1.1.0.toml) | 2026-10-08 | Adds headings for permissions, people and approvers, priorities, statuses, UI, and assumptions and dependencies, so large document sets keep everything the template needs (FRD template (dev-15)). |
| `document_reader` | [1.0.0](prompts/runtime/document_reader/1.0.0.toml) | 2026-10-01 | Initial version, moved unchanged from the source code into the prompt catalog. |
| `scope_analyst` | [2.0.0](prompts/runtime/scope_analyst/2.0.0.toml) | 2026-10-08 | MAJOR: also returns user roles with responsibilities and access, named people with sign-off authority and contact details, and open questions; assumptions and constraints move to the specification analyst (FRD template (dev-15)). |
| `scope_analyst` | [1.0.0](prompts/runtime/scope_analyst/1.0.0.toml) | 2026-10-01 | Initial version, moved unchanged from the source code into the prompt catalog. |
| `specification_analyst` | [1.0.0](prompts/runtime/specification_analyst/1.0.0.toml) | 2026-10-08 | Initial version: captures the template's supporting sections from the whole material (FRD template (dev-15)). |
| `requirements_extractor` | [2.2.0](prompts/runtime/requirements_extractor/2.2.0.toml) | 2026-11-03 | Out-of-scope items in the project context are excluded explicitly: small local models extracted roadmap features as requirements although the scope analysis listed them as out of scope, contradicting the scope section. agents.set_aside_out_of_scope() also guards this in code. |
| `requirements_extractor` | [2.1.0](prompts/runtime/requirements_extractor/2.1.0.toml) | 2026-11-02 | Adds {project_context}: the project's purpose, scope, roles and modules from the scope analysis, so a prompt that sees only retrieved passages keeps the whole project in view (context preservation, dev-17). |
| `requirements_extractor` | [2.0.0](prompts/runtime/requirements_extractor/2.0.0.toml) | 2026-10-08 | MAJOR: replies use the template priority scale with priority_basis (new {priority_rules} placeholder); duplicate statements and later clarifications are merged into one requirement citing every source; authorization conditions go into business rules (FRD template (dev-15)). |
| `requirements_extractor` | [1.0.0](prompts/runtime/requirements_extractor/1.0.0.toml) | 2026-10-01 | Initial version, moved unchanged from the source code into the prompt catalog. |
| `coverage_sweep` | [2.2.0](prompts/runtime/coverage_sweep/2.2.0.toml) | 2026-11-03 | Out-of-scope items in the project context are excluded explicitly: small local models extracted roadmap features as requirements although the scope analysis listed them as out of scope, contradicting the scope section. agents.set_aside_out_of_scope() also guards this in code. |
| `coverage_sweep` | [2.1.0](prompts/runtime/coverage_sweep/2.1.0.toml) | 2026-11-02 | Adds {project_context}: the project's purpose, scope, roles and modules from the scope analysis, so a prompt that sees only retrieved passages keeps the whole project in view (context preservation, dev-17). |
| `coverage_sweep` | [2.0.0](prompts/runtime/coverage_sweep/2.0.0.toml) | 2026-10-08 | MAJOR: replies use the template priority scale with priority_basis (new {priority_rules} placeholder) (FRD template (dev-15)). |
| `coverage_sweep` | [1.0.0](prompts/runtime/coverage_sweep/1.0.0.toml) | 2026-10-01 | Initial version, moved unchanged from the source code into the prompt catalog. |
| `reviewer` | [2.1.0](prompts/runtime/reviewer/2.1.0.toml) | 2026-11-02 | Adds {project_context}: the project's purpose, scope, roles and modules from the scope analysis, so a prompt that sees only retrieved passages keeps the whole project in view (context preservation, dev-17). |
| `reviewer` | [2.0.0](prompts/runtime/reviewer/2.0.0.toml) | 2026-10-08 | MAJOR: open questions become objects with related requirement IDs, sources and owner, for the open-questions table; differently worded duplicates must be merged; unmeasurable acceptance criteria are flagged as issues (FRD template (dev-15)). |
| `reviewer` | [1.0.0](prompts/runtime/reviewer/1.0.0.toml) | 2026-10-01 | Initial version, moved unchanged from the source code into the prompt catalog. |
| `refiner` | [2.2.0](prompts/runtime/refiner/2.2.0.toml) | 2026-11-03 | notes are only for issues the sources cannot resolve, never a log of what was changed: small local models wrote change logs and source quotes there, and every note becomes an open question in the FRD. The example now shows notes empty. |
| `refiner` | [2.1.0](prompts/runtime/refiner/2.1.0.toml) | 2026-11-02 | Adds {project_context}: the project's purpose, scope, roles and modules from the scope analysis, so a prompt that sees only retrieved passages keeps the whole project in view (context preservation, dev-17). |
| `refiner` | [2.0.0](prompts/runtime/refiner/2.0.0.toml) | 2026-10-08 | MAJOR: replies use the template priority scale with priority_basis (new {priority_rules} placeholder) and FR-001 style IDs; conflicts must be explained, never resolved (FRD template (dev-15)). |
| `refiner` | [1.0.0](prompts/runtime/refiner/1.0.0.toml) | 2026-10-01 | Initial version, moved unchanged from the source code into the prompt catalog. |
| `requirements_consolidator` | [1.0.0](prompts/runtime/requirements_consolidator/1.0.0.toml) | 2026-11-14 | New in dev-18 (concise FRD): replaces the Access Analyst and Use Case Writer. Citations and priorities are derived in code from the covered requirements, so the model only refers to them by batch ID. |
| `writer` | [2.0.0](prompts/runtime/writer/2.0.0.toml) | 2026-10-08 | MAJOR: writes the template's Objective, Overview and Purpose of the Initiative instead of an executive summary and module overviews (FRD template (dev-15)). |
| `writer` | [1.0.0](prompts/runtime/writer/1.0.0.toml) | 2026-10-01 | Initial version, moved unchanged from the source code into the prompt catalog. |
| `access_analyst` | [1.0.0](prompts/runtime/access_analyst/1.0.0.toml) | 2026-10-08 | Initial version: produces the role-based access requirements (authorization rules only) and the role-based access matrix (FRD template (dev-15)). |
| `use_case_writer` | [1.1.0](prompts/runtime/use_case_writer/1.1.0.toml) | 2026-11-02 | Adds {project_context}: the project's purpose, scope, roles and modules from the scope analysis, so a prompt that sees only retrieved passages keeps the whole project in view (context preservation, dev-17). |
| `use_case_writer` | [1.0.0](prompts/runtime/use_case_writer/1.0.0.toml) | 2026-10-08 | Initial version: expands the functional requirements into detailed use cases in the template's structure (FRD template (dev-15)). |
| `document_consolidator` | [1.1.0](prompts/runtime/document_consolidator/1.1.0.toml) | 2026-11-03 | Adds {max_words}: each merged set of notes has a length target, an equal share of the analysts' context. Without it a small local model rewrote notes at full length, so the levels never shrank (18 sets became 17, then 17) and a large workbook could not be summarised. Similar points are now combined rather than dropped when the target is tight. |
| `document_consolidator` | [1.0.0](prompts/runtime/document_consolidator/1.0.0.toml) | 2026-11-02 | New prompt: second level of the hierarchical reading of large document sets (context preservation, dev-17). |
| `json_repair` | [1.0.0](prompts/runtime/json_repair/1.0.0.toml) | 2026-10-01 | Initial version, moved unchanged from the source code into the prompt catalog. |
| `grounding` | [1.1.0](prompts/runtime/grounding/1.1.0.toml) | 2026-10-08 | Adds people to what must not be invented, asks to keep the sources' terminology, and requires conflicts to be reported as open questions instead of resolved silently (FRD template (dev-15)). |
| `grounding` | [1.0.0](prompts/runtime/grounding/1.0.0.toml) | 2026-10-01 | Initial version, moved unchanged from the source code into the prompt catalog. |
| `priority_rules` | [1.0.0](prompts/runtime/priority_rules/1.0.0.toml) | 2026-10-08 | Initial version: the template's priority scale, stored once and shared by every agent that assigns priorities (FRD template (dev-15)). |
| `requirement_fields` | [2.0.0](prompts/runtime/requirement_fields/2.0.0.toml) | 2026-10-08 | MAJOR: priority moves to the template scale with a priority_basis field (rules in the priority_rules fragment); descriptions must be unambiguous and business-focused; acceptance criteria must be measurable and observable (FRD template (dev-15)). |
| `requirement_fields` | [1.0.0](prompts/runtime/requirement_fields/1.0.0.toml) | 2026-10-01 | Initial version, moved unchanged from the source code into the prompt catalog. |
| `dev-01-rag-agent-chain-design` | [1.2.0](prompts/development/dev-01-rag-agent-chain-design/1.2.0.toml) | 2026-10-09 | Tightened the 1.1.0 rewrite: labelled the four deliverables (architecture, retrieval, accuracy techniques, tooling) and made the FRD contents an explicit requirement. |
| `dev-01-rag-agent-chain-design` | [1.1.0](prompts/development/dev-01-rag-agent-chain-design/1.1.0.toml) | 2026-10-08 | Rewritten as a professional prompt with the same intent: names the deliverables (architecture, retrieval approach, accuracy techniques, tool choices) and what the FRD must contain. |
| `dev-01-rag-agent-chain-design` | [1.0.0](prompts/development/dev-01-rag-agent-chain-design/1.0.0.toml) | 2026-10-01 | Original request as written. |
| `dev-02-build-on-free-models` | [1.2.0](prompts/development/dev-02-build-on-free-models/1.2.0.toml) | 2026-10-09 | Made the prompt self-contained (no reference to dev-01) and listed the deliverables separately, adding schema validation of every model reply. |
| `dev-02-build-on-free-models` | [1.1.0](prompts/development/dev-02-build-on-free-models/1.1.0.toml) | 2026-10-08 | Rewritten professionally with the same intent: names the models by ID, keeps the key in .env instead of the prompt, and lists the deliverables and the handling of free-tier rate limits. |
| `dev-02-build-on-free-models` | [1.0.0](prompts/development/dev-02-build-on-free-models/1.0.0.toml) | 2026-10-01 | Original request as written; the API key it contained is redacted. |
| `dev-03-upload-frontend` | [1.2.0](prompts/development/dev-03-upload-frontend/1.2.0.toml) | 2026-10-09 | Light edit of the 1.1.0 rewrite: says the progress is live and tightens the wording. |
| `dev-03-upload-frontend` | [1.1.0](prompts/development/dev-03-upload-frontend/1.1.0.toml) | 2026-10-08 | Rewritten professionally with the same intent: specifies validation, progress, results, downloads and error handling, and reuse of the existing pipeline. |
| `dev-03-upload-frontend` | [1.0.0](prompts/development/dev-03-upload-frontend/1.0.0.toml) | 2026-10-01 | Original request as written. |
| `dev-04-domain-agnostic` | [1.2.0](prompts/development/dev-04-domain-agnostic/1.2.0.toml) | 2026-10-09 | Tightened the wording and turned the closing check into an explicit acceptance criterion: a coherent FRD for two unrelated domains without code changes. |
| `dev-04-domain-agnostic` | [1.1.0](prompts/development/dev-04-domain-agnostic/1.1.0.toml) | 2026-10-08 | Rewritten professionally with the same intent: states what must be derived from the documents, what must be removed, and how to verify it. |
| `dev-04-domain-agnostic` | [1.0.0](prompts/development/dev-04-domain-agnostic/1.0.0.toml) | 2026-10-01 | Original request as written. |
| `dev-05-web-hosting` | [1.2.0](prompts/development/dev-05-web-hosting/1.2.0.toml) | 2026-10-09 | Light edit of the 1.1.0 rewrite: tightened the wording and asks for the local URL to be documented. |
| `dev-05-web-hosting` | [1.1.0](prompts/development/dev-05-web-hosting/1.1.0.toml) | 2026-10-08 | Rewritten professionally with the same intent: defines the single start command, background jobs, progress streaming, per-job storage and documentation. |
| `dev-05-web-hosting` | [1.0.0](prompts/development/dev-05-web-hosting/1.0.0.toml) | 2026-10-01 | Original request as written. |
| `dev-06-bug-fixes-corporate-ui` | [1.1.0](prompts/development/dev-06-bug-fixes-corporate-ui/1.1.0.toml) | 2026-10-08 | Rewritten professionally with the same intent: lists what the bug review covers and the concrete goals of the redesign. |
| `dev-06-bug-fixes-corporate-ui` | [1.0.0](prompts/development/dev-06-bug-fixes-corporate-ui/1.0.0.toml) | 2026-10-01 | Original request as written. |
| `dev-07-repository-cleanup` | [1.2.0](prompts/development/dev-07-repository-cleanup/1.2.0.toml) | 2026-10-08 | Restated on 2026-10-08 as a full specification that also covers duplicate and generated files, unused dependencies, configurations and assets, and outdated prompts and documentation. Recorded as written, since it is already implementation-ready. |
| `dev-07-repository-cleanup` | [1.1.0](prompts/development/dev-07-repository-cleanup/1.1.0.toml) | 2026-10-08 | Rewritten professionally with the same intent: separates unused code from generated files, says what must be kept, and requires verification. |
| `dev-07-repository-cleanup` | [1.0.0](prompts/development/dev-07-repository-cleanup/1.0.0.toml) | 2026-10-01 | Original request as written. It was repeated on 2026-10-07 as "remove unwanted files and unused files"; stored once to avoid a duplicate. |
| `dev-08-model-and-key-update` | [1.1.0](prompts/development/dev-08-model-and-key-update/1.1.0.toml) | 2026-10-08 | Rewritten professionally with the same intent: keeps the key out of the prompt and code, and asks for a cross-provider fallback chain and a live test. |
| `dev-08-model-and-key-update` | [1.0.0](prompts/development/dev-08-model-and-key-update/1.0.0.toml) | 2026-10-01 | Original request as written; the API key it contained is redacted. |
| `dev-09-stop-button` | [1.2.0](prompts/development/dev-09-stop-button/1.2.0.toml) | 2026-10-09 | Light edit of the 1.1.0 rewrite: tightened the wording; a cancelled queued job must never start. |
| `dev-09-stop-button` | [1.1.0](prompts/development/dev-09-stop-button/1.1.0.toml) | 2026-10-08 | Rewritten professionally with the same intent: defines when the button appears, confirmation, how quickly it must stop, and what happens to completed work and queued jobs. |
| `dev-09-stop-button` | [1.0.0](prompts/development/dev-09-stop-button/1.0.0.toml) | 2026-10-01 | Original request as written. |
| `dev-10-remove-samples` | [1.1.0](prompts/development/dev-10-remove-samples/1.1.0.toml) | 2026-10-08 | Rewritten professionally with the same intent: includes updating documentation that refers to the samples. |
| `dev-10-remove-samples` | [1.0.0](prompts/development/dev-10-remove-samples/1.0.0.toml) | 2026-10-07 | Original request as written. |
| `dev-11-input-sources` | [1.1.0](prompts/development/dev-11-input-sources/1.1.0.toml) | 2026-10-09 | Professional rewrite with the same intent: one list of testable requirements in place of separate requirement and input-method lists, naming the per-file statuses, the failure rule and where the per-file report appears. |
| `dev-11-input-sources` | [1.0.0](prompts/development/dev-11-input-sources/1.0.0.toml) | 2026-10-08 | Recorded as written: it was already a complete, implementation-ready specification. |
| `dev-12-git-and-prompt-management` | [1.0.0](prompts/development/dev-12-git-and-prompt-management/1.0.0.toml) | 2026-10-08 | Recorded as written: it was already a complete, implementation-ready specification. |
| `dev-13-publish-to-github` | [1.1.0](prompts/development/dev-13-publish-to-github/1.1.0.toml) | 2026-10-08 | Rewritten professionally with the same intent: adds the pre-push secret check, the public visibility default, pushing tags, upstream tracking for later pushes, and what to report. |
| `dev-13-publish-to-github` | [1.0.0](prompts/development/dev-13-publish-to-github/1.0.0.toml) | 2026-10-08 | Original request as written. The later request "push it to github" (2026-10-08) asked to publish new commits to the same repository; it is recorded here instead of as a duplicate prompt. |
| `dev-14-prompt-history-update` | [1.1.0](prompts/development/dev-14-prompt-history-update/1.1.0.toml) | 2026-10-08 | Rewritten professionally with the same intent: defines which prompts count as reverted, how to number and de-duplicate new entries, and the validation to run. |
| `dev-14-prompt-history-update` | [1.0.0](prompts/development/dev-14-prompt-history-update/1.0.0.toml) | 2026-10-08 | Original request as written. |
| `dev-15-frd-template` | [1.1.0](prompts/development/dev-15-frd-template/1.1.0.toml) | 2026-10-09 | Professional condensed rewrite with the same intent: states it as a change to the generator, gives each of the 21 sections on one line with its fields and identifiers, groups the generation rules, and records that code, not the model, builds the structure. |
| `dev-15-frd-template` | [1.0.0](prompts/development/dev-15-frd-template/1.0.0.toml) | 2026-10-08 | Recorded as written: it was already a complete, implementation-ready specification. |
| `dev-16-ollama-fallback` | [1.2.0](prompts/development/dev-16-ollama-fallback/1.2.0.toml) | 2026-10-09 | Light edit of the 1.1.0 rewrite: adds a rejected API key as a trigger for switching to the local model, as implemented, and tightens the wording. |
| `dev-16-ollama-fallback` | [1.1.0](prompts/development/dev-16-ollama-fallback/1.1.0.toml) | 2026-10-08 | Rewritten professionally with the same intent: defines when the fallback applies, the configuration, and how context limits, JSON output and cancellation must behave. |
| `dev-16-ollama-fallback` | [1.0.0](prompts/development/dev-16-ollama-fallback/1.0.0.toml) | 2026-10-08 | Original request as written. |
| `dev-17-local-speed-context-resume` | [1.0.0](prompts/development/dev-17-local-speed-context-resume/1.0.0.toml) | 2026-11-02 | Original request as written. |
| `dev-18-concise-frd` | [1.0.0](prompts/development/dev-18-concise-frd/1.0.0.toml) | 2026-11-14 | Original request as written; it followed the question "do we need 21 frd?" about the 21-section template. |

<!-- END GENERATED: prompt catalog -->

## 18. License

No license has been chosen yet, and the repository has no `LICENSE` file. Although the code is publicly accessible, it may not be copied, modified or redistributed without the maintainer's permission until a license is added.

## 19. Contact

**Maintainer:** [Ranjit1407](https://github.com/Ranjit1407)  
**Repository:** https://github.com/Ranjit1407/specforge (public)

**Issues:** https://github.com/Ranjit1407/specforge/issues
