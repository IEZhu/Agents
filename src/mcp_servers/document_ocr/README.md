# Document OCR MCP Server

A local MCP server for extracting text from PDF documents and images, including handwritten text, using Claude Vision API.

## Features

- **PDF Processing**: Convert PDF pages to images and extract text
- **Image OCR**: Direct image text extraction
- **Handwriting Support**: Optimized mode for handwritten text recognition
- **Multiple Output Modes**: Standard (structured), Compact (text only), Handwriting (optimized)
- **Image Enhancement**: Automatic preprocessing for better OCR results

## System Requirements

### Poppler (Required for PDF processing)

**Linux (Debian/Ubuntu):**
```bash
sudo apt-get install poppler-utils
```

**Linux (Arch):**
```bash
sudo pacman -S poppler
```

**macOS:**
```bash
brew install poppler
```

**Windows:**
1. Download from: https://github.com/oschwartz10612/poppler-windows/releases
2. Extract to `C:\poppler`
3. Add `C:\poppler\bin` to PATH

## Python Dependencies

The Agents-Core `.venv` already includes them (`requirements.txt`). A separate
environment needs:

```bash
pip install 'mcp==1.30.0' python-dotenv pdf2image 'Pillow>=13.0.0' anthropic
```

## Configuration

Set `ANTHROPIC_API_KEY` in the Agents-Core `.env` at the repository root
(create it with `cp env.example .env` if needed), or pass it in the MCP entry's
`env`. The server's `load_dotenv()` searches upward from `server.py`, so it reads
the root `.env`.

```env
ANTHROPIC_API_KEY=sk-ant-...
```

## Model

OCR runs on a managed model, the role `anthropic.direct.ocr` of the installation's
[verified model roles](../../../docs/model-roles.md): before a thread first runs it, the
Managed models rule of the routing protocol says when a lead agent verifies that role against
Anthropic's documentation.

Its built-in model is `claude-sonnet-5-5`, Anthropic's replacement for the retired
`claude-sonnet-4-20250514`. One model reads an image, or every page of a PDF, even if the
role changes during the document. The server finds the installation's `models.json` before it
loads `.env` and only reads it; a retired model stops OCR with its reason rather than a
substitute.

`AGENTS_OCR_MODEL` names an explicit model instead. The server reads it with the installation
root, before it loads `.env`, so set it in the MCP entry's `env` (or the environment the server
starts in); a line in `.env` does not set it. Like any explicit choice it wins over the role and
is still checked against the confirmed retirements, and it is the route that keeps OCR working
while `models.json` is damaged: the error of a damaged file names it. Through a gateway
(`ANTHROPIC_BASE_URL`) it is sent as it is. Each page:

- is resized to at most 2,576 px on its long edge, whether or not it is enhanced, and sent as
  JPEG within the API's 10 MB of base64; a PDF page that cannot be prepared within that limit
  is an error for that page alone, and the other pages are still read;
- may take up to 16,000 output tokens, since the model thinks before it writes by default;
- returns every text block of the reply, after any thinking. A refusal, a reply without text,
  or a budget spent before any text is an error for that page; a reply cut off after some text
  ends with a `[Truncated: ...]` line.

## Usage

### Tools

#### `extract_text_from_image`
Extract text from an image file.

```
Arguments:
- image_path: Path to image (JPG, PNG, TIFF, etc.)
- mode: "standard" (default) | "compact" | "handwriting"
- enhance: true (default) / false - preprocess image
```

#### `extract_text_from_pdf`
Extract text from PDF document.

```
Arguments:
- pdf_path: Path to PDF file
- pages: a range "1-5", a list "1,3,5", a single page "3", or null for all;
  mixed forms such as "1-3,5" return an error
- mode: "standard" (default) | "compact" | "handwriting"
- dpi: Resolution (default: 200)
```

Every PDF page is enhanced before OCR; this tool has no `enhance` argument.

#### `get_pdf_info`
Get PDF metadata (page count, size).

#### `check_dependencies`
Verify all dependencies are installed.

## Integration with Cursor

The installers do not register this server. Add it to your client configuration
by hand, for example Cursor's `.cursor/mcp.json` (project) or
`~/.cursor/mcp.json` (global), using absolute paths:

```json
{
  "mcpServers": {
    "document-ocr": {
      "command": "/absolute/path/to/Agents/.venv/bin/python",
      "args": ["/absolute/path/to/Agents/src/mcp_servers/document_ocr/server.py"]
    }
  }
}
```

On Windows, point `command` at the absolute interpreter path, with forward
slashes or escaped backslashes in JSON, for example
`"C:/path/to/Agents/.venv/Scripts/python.exe"`.

## Examples

### Extract text from scanned document
```
Use tool: extract_text_from_image
image_path: "/path/to/scan.jpg"
mode: "standard"
```

### Process handwritten notes
```
Use tool: extract_text_from_image
image_path: "/path/to/notes.jpg"
mode: "handwriting"
```

### Batch process PDF
```
Use tool: extract_text_from_pdf
pdf_path: "/path/to/document.pdf"
pages: "1-10"
mode: "standard"
dpi: 300
```

## Troubleshooting

### "poppler not found"
- Ensure poppler-utils is installed
- Ensure `pdftoppm` is in PATH
- On Windows, add poppler/bin to PATH

### "API key not set"
- Check that the root `.env` exists or that the MCP entry's `env` sets the key
- Verify API key is correct
- Only Anthropic is supported: `server.py` fixes the provider, and the model
  comes from the role described under [Model](#model), or from `AGENTS_OCR_MODEL`,
  so set `ANTHROPIC_API_KEY`;
  `check_dependencies` reports only whether it is non-empty, so the `sk-ant-...`
  placeholder from `env.example` also shows as set until you replace it

### Poor OCR quality
- Increase DPI for PDF (try 300)
- For images, keep `enhance` at its default `true`; PDF pages are always enhanced
- Try "handwriting" mode for handwritten text
- Check source image quality
