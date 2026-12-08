# Parts Search MCP Server (Digi-Key + JLCPCB)

An [MCP](https://modelcontextprotocol.io) server that lets an AI assistant (Claude, ChatGPT, …) search
electronic components that meet your requirements and find substitutes, from two sources:

- **Digi-Key**: the official Product Information API v4. It provides parametric search, full specs,
  price breaks, Digi-Key's own substitute list, and pricing at your order quantity.
- **JLCPCB assembly library**: data from the [jlcparts](https://github.com/yaqwsx/jlcparts) project.
  It provides parametric search with numeric ranges, Basic/Preferred/Extended library type, stock,
  and Basic-part swaps.
- **Datasheets**: downloads a part's datasheet PDF from either source, saves it locally and
  extracts its text, so the assistant can answer from the datasheet itself.

Example requests once it's installed:

> Find a 3.3 V LDO in SOT-23 with at least 500 mA, in stock, cheapest at quantity 50.

> Is GRM21BR61E106KA73L available at JLCPCB? If it's an Extended part, find a Basic substitute.

> I need a 100 nF ≥ 50 V X7R 0402 capacitor. Compare Digi-Key and JLCPCB prices at 1000 pcs.

> What are the absolute maximum ratings in the AMS1117-3.3 datasheet (C6186)?

---

## Contents

1. [Requirements](#requirements)
2. [Setup](#setup)
3. [Install in Claude Code](#install-in-claude-code)
4. [Install in Claude Desktop](#install-in-claude-desktop)
5. [Install in ChatGPT (remote / HTTP mode)](#install-in-chatgpt-remote--http-mode)
6. [Tools reference](#tools-reference)
7. [Configuration reference](#configuration-reference)
8. [How the JLCPCB data works](#how-the-jlcpcb-data-works)
9. [Testing](#testing)
10. [Troubleshooting](#troubleshooting)
11. [Project layout](#project-layout)

---

## Requirements

- Windows, macOS or Linux
- [uv](https://docs.astral.sh/uv/) (it installs the right Python and all dependencies automatically)
- A Digi-Key API app with **Client ID** and **Client Secret**, needed only for the Digi-Key tools.
  The JLCPCB tools need no account.

### Getting Digi-Key credentials

1. Sign in at <https://developer.digikey.com> and create an organisation, then a **Production** app.
   Sandbox apps return limited or fake data.
2. Subscribe the app to the **Product Information** API.
3. **OAuth Callback URL**: this server uses 2-legged OAuth (client credentials), so the callback is
   never used. Enter `https://localhost`.
4. Copy the Client ID and Client Secret.

## Setup

Install [uv](https://docs.astral.sh/uv/getting-started/installation/) if you don't have it:

```powershell
# Windows
powershell -ExecutionPolicy ByPass -c "irm https://astral.sh/uv/install.ps1 | iex"
```

```bash
# macOS / Linux
curl -LsSf https://astral.sh/uv/install.sh | sh
```

Then clone the repository and install the dependencies:

```powershell
git clone https://github.com/RonaldyK/parts-mcp.git
cd parts-mcp
uv sync
Copy-Item .env.example .env   # macOS/Linux: cp .env.example .env
```

In the rest of this guide, **`<repo>`** means the full path of this folder, e.g.
`C:/Users/you/parts-mcp` or `/home/you/parts-mcp`. Print it with `pwd` while you're inside it.

Open `.env` and fill in at least:

```ini
DIGIKEY_CLIENT_ID=your-client-id
DIGIKEY_CLIENT_SECRET=your-client-secret
```

Check that everything works:

```powershell
uv run python smoke_test.py       # Digi-Key tools
uv run python jlc_smoke_test.py   # JLCPCB tools
```

> `.env` holds your secret. It is in `.gitignore`. Never commit it or paste it into a chat.

---

## Install in Claude Code

This works for the Claude Code CLI and for the Code tab of the Claude desktop app, which share the
same configuration.

**Option A: available in every project (user scope, recommended).**

```powershell
claude mcp add parts --scope user -- uv run --directory <repo> python digikey_mcp.py
```

Start a new Claude Code session and run `/mcp`, or `claude mcp list`, to check that `parts` is
connected. If you move the folder, remove the server (`claude mcp remove parts -s user`) and add it
again with the new path.

> The desktop app ships its own copy of Claude Code, so `claude` may not be on your `PATH`. On
> Windows, find it with `Get-Process claude | Where-Object Path -like '*claude-code*' | Select-Object Path`,
> or install the CLI from <https://docs.claude.com/en/docs/claude-code>.

**Option B: only inside this folder (project scope).** Create `.mcp.json` in the repo folder. It's
git-ignored because the path is specific to your machine:

```json
{
  "mcpServers": {
    "parts": {
      "command": "uv",
      "args": ["run", "--directory", "<repo>", "python", "digikey_mcp.py"]
    }
  }
}
```

Start Claude Code in this folder and approve the `parts` server when prompted.

## Install in Claude Desktop

Claude Desktop starts the server itself over stdio, so nothing needs to be running beforehand.

1. Find the full path to `uv`. Claude Desktop may not see your shell `PATH`, so use the full path:

   ```powershell
   (Get-Command uv).Source
   ```

2. In Claude Desktop open **Settings → Developer → Edit Config**. This opens
   `claude_desktop_config.json`, which is usually at `%APPDATA%\Claude\claude_desktop_config.json`
   on Windows and `~/Library/Application Support/Claude/claude_desktop_config.json` on macOS.
   The Microsoft Store version of Claude for Windows keeps it under
   `%LOCALAPPDATA%\Claude-Data\claude_<id>\claude_desktop_config.json` instead, with logs in the
   `logs` folder next to it.

3. Add the server. Merge it into any existing `mcpServers` block, and in JSON paths use `\\` or `/`:

   ```json
   {
     "mcpServers": {
       "parts": {
         "command": "C:\\Users\\<you>\\.local\\bin\\uv.exe",
         "args": [
           "run",
           "--directory",
           "<repo>",
           "python",
           "digikey_mcp.py"
         ]
       }
     }
   }
   ```

4. **Fully quit** Claude Desktop (including from the system tray) and reopen it. The tools appear under
   the tools/connectors icon in the chat box.

If it doesn't show up, see [Troubleshooting](#troubleshooting). Logs are in `%APPDATA%\Claude\logs\mcp-server-parts.log`.

> **Claude on the web or mobile:** these can only use *remote* servers. Use the HTTP mode below and
> add the URL as a custom connector in Claude's settings.

---

## Install in ChatGPT (remote / HTTP mode)

ChatGPT can't start local programs. It only connects to **remote MCP servers over HTTPS**.
So you run this server in HTTP mode on your computer and expose it with a tunnel. The server
(and tunnel) must be running whenever ChatGPT uses it.

```
ChatGPT ──HTTPS──▶ tunnel (cloudflared / ngrok) ──▶ http://127.0.0.1:8000/<secret-path> ──▶ this server
```

### 1. Choose a secret path

ChatGPT connectors can't send a custom auth header. Anyone who learns the URL could use your
Digi-Key quota, so make the URL path a long random secret:

```powershell
uv run python -c "import secrets; print('/mcp-' + secrets.token_hex(16))"
```

Put it in `.env`:

```ini
MCP_HTTP_PATH=/mcp-3f9c2a7e5b1d4c8a9e6f0b2d7a4c1e8f   # use your own value
```

### 2. Start a tunnel

**Cloudflare quick tunnel** (free, no account; the hostname changes every run):

```powershell
winget install --id Cloudflare.cloudflared
cloudflared tunnel --url http://localhost:8000
```

It prints a URL like `https://random-words.trycloudflare.com`.

**ngrok** (free account; a free static domain that stays the same):

```powershell
ngrok http 8000
```

### 3. Allow the tunnel's hostname and start the server

The server rejects requests whose `Host` header isn't on its allowed list, which protects against
DNS-rebinding attacks. Add your tunnel's hostname to `.env`:

```ini
MCP_ALLOWED_HOSTS=random-words.trycloudflare.com
# or, for quick tunnels whose name changes each run:
# MCP_ALLOWED_HOSTS=*
```

Then, in a second terminal:

```powershell
cd <repo>
uv run python digikey_mcp.py --http --port 8000
```

### 4. Add the connector in ChatGPT

OpenAI moves these menus around and limits custom connectors to certain plans, so check
[OpenAI's help center](https://help.openai.com) if the names below don't match. The flow is:

1. In ChatGPT, open **Settings → Apps & Connectors → Advanced settings** and turn on
   **Developer mode**.
2. **Create** a connector (in newer versions: **+ → Add custom MCP server**):
   - **Name:** Parts Search
   - **MCP server URL:** `https://<your-tunnel-host><MCP_HTTP_PATH>`, e.g.
     `https://random-words.trycloudflare.com/mcp-3f9c2a7e5b1d4c8a9e6f0b2d7a4c1e8f`
   - **Authentication:** No authentication. The secret path does the protecting.
3. In a new chat, open **+ → Developer mode** (or the tools menu) and enable the connector.

All tools are read-only, so ChatGPT won't ask for write confirmations.

**Security notes**
- Treat the full URL like a password. To revoke access, change `MCP_HTTP_PATH`, restart the server,
  and update the connector.
- Stop the server and tunnel when you're not using them.
- For clients that *can* send headers (e.g. Claude Code with `--header`), also set `MCP_AUTH_TOKEN`
  in `.env`. The server will then require `Authorization: Bearer <token>`. **Don't** set it for
  ChatGPT, because ChatGPT can't send the header and every request would get 401.

```powershell
# Claude Code against the HTTP server, with a bearer token:
claude mcp add --transport http parts-remote https://<host>/<path> --header "Authorization: Bearer <token>"
```

---

## Tools reference

All tools are read-only.

### Digi-Key

| Tool | Purpose |
|---|---|
| `search_parts` | Keyword search with filters: in stock, RoHS, minimum stock, category, manufacturer, parametric (`parameter_filters`), sorting. Up to 50 results. |
| `get_search_filters` | Without `category_id`: which leaf categories the keywords fall into. With a leaf `category_id`: parametric filters (ParameterId + ValueIds), manufacturers, packaging. Narrow with `parameters` / `value_contains`. |
| `get_part_details` | Full specs, every packaging option with all price breaks, RoHS/REACH/MSL, lead time, datasheet. |
| `find_substitutes` | Digi-Key's own substitute list (Direct / Similar / …), merged per part. Optionally includes "recommended products". |
| `find_similar_parts` | Parts in the same category whose chosen parameters match exactly. Call once without `match_parameters` to see the options. |
| `get_price_for_quantity` | Pricing options for a quantity across packaging types (cut tape, reel, Digi-Reel), cheapest first. |

Digi-Key quirk: parametric filters only work on a **leaf** category (e.g. 60 = Ceramic
Capacitors), not a parent (3 = Capacitors). The tools return the leaf id for you.

### JLCPCB (jlcparts data)

| Tool | Purpose |
|---|---|
| `jlc_search_parts` | Keywords and/or category, with `attribute_filters` such as `{name: "Rated Voltage", min: "25V"}`, `{name: "Capacitance", equals: "10uF"}` or `{name: "Package", equals: "0805"}`. Filter by `library_type` (`basic`, `basic_or_preferred`) and `min_stock`. Prices at `quantity`. |
| `jlc_list_categories` | Browse categories and ids. With no search text it lists the top-level groups. |
| `jlc_get_category_attributes` | Exact attribute names, common values and numeric ranges for a category. Use it to write filters. |
| `jlc_get_part` | Full details for an LCSC number (e.g. `C1523`). |
| `jlc_find_similar_parts` | Same-category alternatives with matching attributes, e.g. an Extended → Basic swap. |

Notes:
- **Basic** parts have no extended-part setup fee at JLCPCB, and **Preferred** parts usually avoid it
  too. Results are sorted Basic first, then by price, unless you choose another `sort_by`.
- Attribute values support SI prefixes: `10uF`, `4.7k`, `100mΩ`, `25V`, `0.1`. Note that `m` means
  milli and `M` means mega.
- Keyword search is a plain substring match on LCSC number, part number and description, like on
  the jlcparts site. For precise requirements use a category plus `attribute_filters`.

### Datasheets

| Tool | Purpose |
|---|---|
| `get_datasheet` | Downloads a datasheet PDF by `part_number` (LCSC `C…` numbers go to JLCPCB, anything else to Digi-Key) or by `url`, and saves it to `datasheets/`. `search='Absolute Maximum'` returns matching snippets with page numbers. `pages='4-6'` returns those pages as **Markdown** (`format='markdown'`, the default) or plain text (`format='text'`). By default it returns the first 3 pages, capped at `max_chars`. |

How the text is extracted (hybrid):

| Step | Engine | Why |
|---|---|---|
| `search` over the whole PDF | plain text (pypdf) | Fast (about 1 s for an 84-page catalogue) and good enough to find the right page |
| Pages you read | Markdown (pymupdf4llm) | Keeps **tables** and **text inside images**. On the Samsung CL05B104KP5VPNC sheet, plain text drops the "Rated Voltage: 10V" cell and the dimensions table; Markdown keeps both |

- Only the pages you ask for are converted to Markdown. The first time takes about 5 s (mostly the
  converter starting up), and each page is then cached in `<name>.md.json`, so repeats are instant.
  Converting a whole 84-page catalogue would take about 50 s, which is why it isn't done up front.
- The conversion runs in a separate process. The converter can print to stdout, which would break
  the MCP stdio connection, and a slow conversion shouldn't stall other tool calls.
- Use `format='text'` if a page's Markdown looks wrong. Converted tables are good but not perfect:
  some cells get split mid-word.
- Neither the Digi-Key API nor jlcparts sends files. They provide a link, which this tool follows.
- Downloads and extracted text are cached next to each PDF, so repeat calls are instant.
- Many "datasheets" are whole series catalogues (e.g. 84 pages for a single Samsung MLCC). Use `search`
  rather than reading the whole document.
- Scanned PDFs have no text layer. The tool warns you, and you can open the saved file instead.
- Some manufacturer sites return a web page or bot check instead of the PDF. The tool reports this
  and gives you the link to open in a browser.

### Prices

- Digi-Key prices use `DIGIKEY_LOCALE_CURRENCY` (default **USD**) for site `DIGIKEY_LOCALE_SITE` (default **US**).
  Set your own country's site (e.g. `AU`, `UK`, `DE`) to see local stock and product links.
- JLCPCB prices are always **USD**.

---

## Configuration reference

All settings go in `.env`. Environment variables of the same name override it.

| Variable | Default | Meaning |
|---|---|---|
| `DIGIKEY_CLIENT_ID` | (required) | Digi-Key app Client ID |
| `DIGIKEY_CLIENT_SECRET` | (required) | Digi-Key app Client Secret |
| `DIGIKEY_SANDBOX` | `false` | `true` uses `sandbox-api.digikey.com` (only with a Sandbox app) |
| `DIGIKEY_LOCALE_SITE` | `US` | Digi-Key site: `US`, `AU`, `UK`, `CA`, `DE`, … |
| `DIGIKEY_LOCALE_LANGUAGE` | `en` | Response language |
| `DIGIKEY_LOCALE_CURRENCY` | `USD` | Price currency: `USD`, `AUD`, `EUR`, … |
| `DIGIKEY_ACCOUNT_ID` | (empty) | Optional account number, to get your own (MyPricing) prices |
| `JLC_CACHE_DIR` | `./.jlc_cache` | Where jlcparts data files are cached |
| `JLC_DATA_URL` | `https://yaqwsx.github.io/jlcparts/data` | jlcparts data location |
| `DATASHEET_DIR` | `./datasheets` | Where downloaded datasheets (and their extracted text) are saved |
| `DATASHEET_MAX_MB` | `60` | Largest datasheet the tool will download |
| `DATASHEET_MARKDOWN_TIMEOUT_S` | `240` | Longest a Markdown conversion may run before it gives up (then use `format='text'`) |
| `MCP_HTTP_PATH` | `/mcp` | HTTP mode: endpoint path (make it secret when tunnelling) |
| `MCP_ALLOWED_HOSTS` | (empty) | HTTP mode: extra allowed `Host` names, comma separated; `*` disables the check |
| `MCP_AUTH_TOKEN` | (empty) | HTTP mode: require `Authorization: Bearer <token>` |
| `MCP_HOST` / `MCP_PORT` | `127.0.0.1` / `8000` | HTTP mode bind address (also `--host` / `--port`) |

---

## How the JLCPCB data works

jlcparts has **no search API**. Its GitHub workflow rebuilds the JLCPCB catalogue (~486k parts) three
times a day and publishes static files to <https://yaqwsx.github.io/jlcparts/data/>:

| File | Contents |
|---|---|
| `manifest.json` | Categories, shard lists, sha256 of every file, search-index layout |
| `attributes-lut.json.gz` | Attribute table: name, display format, values in SI units |
| `components-*.jsonl.gz` | 1000 parts per shard (LCSC, MPN, description, price tiers, stock, attribute ids) |
| `lookup-NNNNN.json.gz` | LCSC number → shard |
| `search-trigrams-*.tsv.gz` | Trigram buckets for full-text search |

The server downloads only the files a query needs. They are cached in `.jlc_cache/` and named by
sha256, so a new data build is picked up automatically and old files are deleted. The manifest is
re-checked every 6 hours. Expect 1–3 s for the first search in a category and well under a second
after that. The cache is typically tens of MB.

Each result carries `data_as_of`, the time of the jlcparts build. Stock and prices can lag
JLCPCB's live site by a few hours.

---

## Testing

```powershell
uv run python smoke_test.py            # every Digi-Key tool, live
uv run python jlc_smoke_test.py        # every JLCPCB tool, live
uv run python datasheet_smoke_test.py  # datasheet download, search and page reading
```

To check HTTP mode locally:

```powershell
uv run python digikey_mcp.py --http --port 8000
uv run mcp dev digikey_mcp.py     # MCP Inspector (needs Node.js), optional
```

---

## Troubleshooting

| Symptom | Fix |
|---|---|
| `Digi-Key credentials are missing` | Fill in `DIGIKEY_CLIENT_ID` / `DIGIKEY_CLIENT_SECRET` in `.env`. |
| `token request failed (401)` | Wrong ID/secret, or a Sandbox app used without `DIGIKEY_SANDBOX=true` (or the reverse). |
| `Duplicate Products found` | The part number matches several Digi-Key listings. Use `search_parts` and pass the Digi-Key part number. |
| Parametric search returns nothing / 400 "Parent Category" | Use the **leaf** category id from `get_search_filters`. |
| Claude Desktop doesn't show the tools | Use the full path to `uv.exe`, check that the JSON is valid, fully quit and restart, and read `%APPDATA%\Claude\logs\mcp-server-parts.log`. |
| HTTP mode returns **421** | The tunnel hostname isn't in `MCP_ALLOWED_HOSTS` (or use `*`). Restart the server after editing `.env`. |
| HTTP mode returns **401** | `MCP_AUTH_TOKEN` is set but the client doesn't send the header. Remove it for ChatGPT. |
| HTTP mode returns **404** | The URL path doesn't match `MCP_HTTP_PATH`. |
| JLC tools: `Could not reach the jlcparts data site` | No internet, or GitHub Pages is down. Cached files are still used where available. |
| `get_datasheet`: "not a PDF" or HTTP 403 | The manufacturer site serves a web page or blocks automated downloads. Open the `datasheet_url` in a browser. |
| `get_datasheet`: "little or no text" | The PDF is scanned images. Open the saved file listed under `file`. |
| `get_datasheet`: Markdown conversion failed or timed out | Ask for fewer pages, or use `format='text'`. |
| JLC keyword search finds nothing | It's a substring match, so try other words (e.g. "Type-C" instead of "USB-C"), or use a category with `attribute_filters`. |

---

## Project layout

```
digikey_mcp.py      MCP server: Digi-Key client + tools, JLC tools, stdio/HTTP entry point
jlc.py              jlcparts data loader, cache, search, unit parsing/formatting
datasheets.py       datasheet download, cache, plain-text search and per-page Markdown conversion
smoke_test.py       live test of the Digi-Key tools
jlc_smoke_test.py   live test of the JLCPCB tools
datasheet_smoke_test.py  live test of get_datasheet
datasheets/         downloaded datasheets (created on first use, git-ignored)
.env.example        configuration template (copy to .env)
pyproject.toml      dependencies (managed by uv)
uv.lock             exact dependency versions
LICENSE             MIT
```

Data sources: [Digi-Key API](https://developer.digikey.com) (subject to Digi-Key's API terms) and
[jlcparts](https://github.com/yaqwsx/jlcparts) by Jan Mrázek (consider supporting the project).

PDF to Markdown uses [PyMuPDF / pymupdf4llm](https://github.com/pymupdf/pymupdf4llm), licensed AGPL-3.0
(or commercially from Artifex). That's fine for personal use. If you distribute this server as part of
a closed-source product, check the licence or switch to `format='text'` and remove the dependency.
