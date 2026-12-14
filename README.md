# Autonomous Desktop Agent

A Windows-native autonomous desktop agent with full desktop access powered by a **hybrid 3-layer execution engine**:
1. **OS & Shell Layer:** PowerShell execution, file read/write/list, clipboard, app launching, and Win32 window management.
2. **Windows UI Automation (UIA) Layer:** Live accessibility-tree inspection with Set-of-Mark element IDs.
3. **Vision + Win32 Input Layer:** DPI-aware `mss` screen capture + Win32 `SendInput` mouse and Unicode keyboard control.

## Quick Start

1. **Activate the virtual environment:**
   ```powershell
   .\.venv\Scripts\Activate.ps1
   ```

2. **Configure an LLM provider (`.env` or `config.yaml`):**
   - **Free Local Mode ($0, via Ollama):**
     Install Ollama, pull a vision/tool model (e.g. `ollama pull qwen2.5vl:7b`), and run with `--provider ollama --model qwen2.5vl:7b`.
   - **Google Gemini (free tier or paid API):**
     Copy `.env.example` to `.env` and set `GEMINI_API_KEY=...`.
   - **OpenAI / Anthropic:**
     Set `OPENAI_API_KEY` or `ANTHROPIC_API_KEY` in `.env`.

3. **Run Diagnostics:**
   ```powershell
   .\.venv\Scripts\desktop-agent.exe doctor
   ```

4. **Run a Task (CLI + Floating HUD):**
   ```powershell
   .\.venv\Scripts\desktop-agent.exe run "Open Notepad, write a 3-item checklist, and save it on the Desktop as checklist.txt"
   ```

5. **Launch the Local Web Dashboard:**
   ```powershell
   .\.venv\Scripts\desktop-agent.exe ui
   ```
   Open `http://127.0.0.1:8765` to launch tasks, watch live screenshots, pause/stop execution, or replay past runs.

## Safety & Emergency Controls
- **Global Kill-Switch Hotkey:** Press `Ctrl+Alt+Shift+X` at any moment to halt execution immediately.
- **Corner Failsafe:** Move your mouse cursor to the top-left corner `(0, 0)` of the screen to abort.
- **Autonomy Modes:** `autonomous` (full permissions, default) or `supervised` (`--mode supervised`, prompts before destructive PowerShell patterns).
