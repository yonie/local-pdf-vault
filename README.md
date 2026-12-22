# LocalPDFVault 🔒📄

[![License: MIT](https://img.shields.io/badge/License-MIT-blue.svg)](https://opensource.org/licenses/MIT)
[![Docker](https://img.shields.io/badge/Docker-Appliance-blue.svg)](https://www.docker.com/)
[![Ollama](https://img.shields.io/badge/Ollama-AI-orange.svg)](https://ollama.ai)

**Privacy-focused AI-powered local PDF search appliance.**

LocalPDFVault is a self-hosted "Vault" application that uses local AI vision models (via Ollama) to automatically index and search your PDF documents. It runs as a secure Docker container with read-only access to your archive, ensuring your documents are never modified or sent to the cloud.

![Screenshot](screenshot.png)

---

## ✨ Features

### 🌐 Web Interface
- **Modern Search UI** - Clean, responsive design for all devices
- **Instant Search** - Full-text search with the best matches first
- **PDF Preview** - Built-in viewer with zoom, pan, and page navigation
- **Automatic Updates** - New, changed, moved and deleted files are picked up on their own
- **Dark Mode** - Professional, eye-friendly interface

### 🤖 AI Intelligence
- **Reads Every Page** - A local vision model transcribes each page and describes logos, photos and promotional content
- **Useful Summaries** - One summary per document, based on all its pages, with the amounts, dates and deadlines that matter
- **Smart Metadata** - Subject, date, sender, recipient, type and tags
- **100% Private** - All processing happens locally on your hardware

### 🔒 Security & Safety
- **Docker Isolation** - Runs in a sealed environment
- **Read-Only Vault** - Mounts your archive as `ro`, making it physically impossible for the app to delete or modify your files
- **Zero Telemetry** - No tracking, no phone-home, no cloud dependencies

---

## 🚀 Quick Start (Docker)

### Prerequisites

1.  **Ollama** - [Install Ollama](https://ollama.ai) (must be running on your host machine)
2.  **Docker & Docker Compose** - [Install Docker](https://docs.docker.com/get-docker/)

### 1. Installation

```bash
# Clone the repository
git clone https://github.com/yonie/local-pdf-vault.git
cd local-pdf-vault

# Download the AI vision model
ollama pull qwen3.8:latest
```

### 2. Configure your Vault

Create a file named `.env` next to `docker-compose.yml` with the folder that holds your PDFs:

```
PDF_VAULT_PATH=/path/to/your/pdfs
```

On Windows: `PDF_VAULT_PATH=D:\Documents`. The folder is mounted read-only. The index is kept in `./data`.

### 3. Launch


```bash
docker-compose up -d
```

Open your browser to **http://localhost:4337**

### 4. Indexing

New files are indexed on their own. **Update Index** (under Manage Index) also retries documents that failed and
re-reads documents indexed by an older version. Every page is read by the model, so a large archive takes days;
indexing continues where it was after a restart, and new files go first.

---

## 📖 How It Works

1.  **📁 Vault**: Mounts your host directory to `/data/pdfs` inside the container.
2.  **🤖 Analyze**: Local Ollama vision model "sees" the document pages.
3.  **📝 Extract**: AI extracts rich metadata (subject, summary, dates, tags).
4.  **💾 Index**: Searchable metadata is stored in a local SQLite database.
5.  **🔍 Search**: You get instant, tiered search results across your entire collection.

---

## ⚙️ Configuration

### Supported Models

Popular choices for the `OLLAMA_MODEL` environment variable:

| Model | Size | Performance | Accuracy |
|-------|------|-------------|----------|
| `qwen3.8:latest` (27B) | ~17GB | Fast | Excellent ⭐ |
| `qwen3-vl:30b-a3b-instruct` | ~17GB | Fast | Excellent |
| `qwen3-vl:8b` | ~6GB | Very Fast | Good |
| `llava:13b` | ~8GB | Fast | Good |

### Environment Variables

Configure these in `docker-compose.yml`:
- `OLLAMA_HOST`: Set to `host.docker.internal` to reach your host's Ollama.
- `OLLAMA_MODEL`: Which vision model to use.
- `SCAN_DIRECTORY`: Internal path to scan (default: `/data/pdfs`).
- `OLLAMA_NUM_CTX`: Context size (default: `196608`). Match what your Ollama server uses.
- `OLLAMA_TIMEOUT`: Seconds without any response before a request counts as failed (default: `900`).
- `MAX_PAGES`: Longer documents are read from both ends up to this many pages (default: `100`, `0` = no limit).
- `WATCH_POLL_SECONDS`: How often the vault is checked for changes (default: `60`).
- `LOG_LEVEL`: `INFO` shows progress per document and page, `DEBUG` adds model timings (default: `INFO`).
- `DATABASE_PATH`: Location of the index.

---

## 🔧 Troubleshooting

### Connection to Ollama Failed
Ensure your host's Ollama is listening on all interfaces. On Windows/Linux, set the environment variable `OLLAMA_HOST=0.0.0.0` for the Ollama service.

### Vault Path Not Found
Verify that your host path in `docker-compose.yml` is absolute and correctly formatted. The app expects your PDFs to be mapped specifically to `/data/pdfs` inside the container.

---

## 📄 License
MIT License - Free for personal and commercial use.

**⭐ If you find this useful, please star the repository!**

---

## 🤖 MCP Integration (Model Context Protocol)

LocalPDFVault includes an **MCP server** (`mcp_server.py`) for AI assistants to search and read your documents. This allows any MCP-compatible AI tool to access your document vault.

### Available Tools

| Tool | Description |
|------|-------------|
| `search_documents` | Search PDFs by content, metadata, or full text |
| `get_document` | Retrieve document details with full extracted text |
| `list_document_types` | List all document types in database |
| `get_stats` | Get database statistics |
| `get_indexing_status` | Get current indexing progress |

### Configuring MCP Clients

The MCP server uses **stdio transport** and passes requests on to the running web app, so LocalPDFVault must be running.
It needs `pip install mcp requests`.

#### OpenCode / Claude Desktop / Other MCP Clients

Add to your MCP configuration (e.g., `~/.config/opencode/opencode.json`):

```json
{
  "mcp": {
    "local-pdf-vault": {
      "command": ["python", "/path/to/local-pdf-vault/mcp_server.py"],
      "type": "local",
      "enabled": true,
      "environment": {
        "PDFVAULT_URL": "http://localhost:4337"
      }
    }
  }
}
```

Replace `/path/to/local-pdf-vault` with the actual path to your LocalPDFVault installation.

### Using with AI Assistants

Once configured, you can ask your AI assistant:

- "Search my PDFs for invoices from last year"
- "Find all contracts mentioning 'termination'"
- "What documents does my vault contain about taxes?"
- "Read the full text of document [hash]"

The AI assistant will use the MCP tools to search your document vault and retrieve content.

---
