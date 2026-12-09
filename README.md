![](./icon/icon.png)

# Mapsuke

Mapsuke lets you work with your QGIS project through a chat with Claude Code or Codex.

![Mapsuke in QGIS after adding a point in Sapporo through chat](docs/images/screenshot.png)

Mapsuke running in QGIS. Map data © [OpenStreetMap contributors](https://www.openstreetmap.org/copyright) (ODbL). Contains modified Copernicus Sentinel data 2026.

## Key ideas

- **No MCP setup:** Connect your agent to QGIS directly.
- **Your own agent:** Use your Claude Code or Codex CLI login, or an API key.
- **Python in QGIS:** The agent runs Python with QGIS and Processing tools. This code has the same file and network permissions as QGIS; review it before running it.
- **Processing tools as skills:** The agent discovers the Processing tools available in QGIS and uses them like skills.
- **Built-in skills:** Map design and export know-how ships as `mapsuke:skill_*` Processing tools the agent reads when a task calls for it. Nothing is copied into your CLI's skills folder.
- **Reusable workflows:** Save routine operations as Processing scripts.

## Usage

1. Install QGIS 3.44 or later and [Claude Code](https://code.claude.com/docs/en/overview) or the [Codex CLI](https://developers.openai.com/codex/cli).
2. Install and enable the Mapsuke plugin, then open it from the Plugins menu or toolbar.
3. Select **New session**, choose Claude or Codex, and log in if prompted.
4. Enter a request such as “Add a point in Sapporo.” In **Ask** mode, approve the generated Python before it runs.

If QGIS cannot find the CLI, set its path in Mapsuke's settings.

## How the agent loop works

Mapsuke sends the conversation to your CLI and gets back a JSON reply with exactly one action: `run` Python, `ask` the user, or `finish`. Results of each run go back to the agent until it finishes.

```mermaid
flowchart LR
    U([You]) -->|request| M[Mapsuke]
    M -->|"conversation + approval mode<br/>(first turn: versions, Python packages,<br/>Processing catalog)"| A["Claude Code / Codex"]
    A -->|JSON reply| D{action}
    D -->|run| P{"approval<br/>Ask / Auto / Full auto"}
    P -->|approved| Q["Python in QGIS<br/>(Processing runs, map previews)"]
    Q -->|"output, errors,<br/>results, images"| A
    D -->|ask| U
    D -->|finish| U
```

**Understanding the project.** The request carries no project state, so the agent asks QGIS for it whenever it needs facts.

```mermaid
flowchart LR
    A[Agent] -->|"mapsuke:project_state"| S["layers, IDs, fields,<br/>CRS, extent, selection"]
    A -->|"preview_in_background()"| I["image of the map<br/>or print layout"]
    S --> A
    I --> A
```

**Using Processing tools.** The first request lists every algorithm in QGIS. The agent reads a tool's help, then runs it; long runs go to the background and report back when done. Built-in skills are Processing tools too.

```mermaid
flowchart LR
    C["Processing catalog<br/>(native, GDAL, plugins, your scripts,<br/>mapsuke:skill_*)"] --> H[read help]
    H --> R["processing.run /<br/>run_processing_in_background"]
    R -->|status, outputs, log| A[Agent]
```

**Saving Processing scripts.** After verified work that would be useful again, the agent offers to save it as a tool. If you accept, it writes a Processing algorithm, registers it with `mapsuke:add_tool`, and test-runs it. The tool stays in the Toolbox and appears in the catalog of later sessions.

```mermaid
flowchart LR
    W[verified workflow] -->|"finish + suggestion"| U{You accept?}
    U -->|yes| S["write QgsProcessingAlgorithm"]
    S --> T["mapsuke:add_tool<br/>validate and register script:NAME"]
    T --> V[test run and fix]
    V --> K[(Processing Toolbox)]
    K -.->|next session's catalog| C[Agent]
```
