# Space Keeper Mac (공간지키미)

A safe, deterministic macOS storage guard, emptied-space watchdog, serverless AI-agent CLI/JSON tool, MCP server, and native SwiftUI dashboard.

## Key Capabilities

1. **Serverless AI-Agent Data & CLI (No Server Required)**
   - Any AI agent or script can read `~/Library/Application Support/SpaceSteward/agent-summary.json` or invoke `./spacekeeper` directly:
     ```bash
     ./spacekeeper status --json
     ./spacekeeper watchdog --json
     ./spacekeeper maintain --json          # fast single-lsof headroom cleanup + log backup
     ./spacekeeper cleanup preview --json
     ./spacekeeper paths --json
     ./spacekeeper recovery scan --json
     ```
2. **Emptied-Space & Abnormal Surge Watchdog (`space_watchdog.py`)**
   - Records baselines of previously emptied paths (`reclaimed-space-watchdog.json`) and flags abnormal regrowth (`+150 MiB` warning, `+500 MiB` critical) or sudden surges (`+300 MiB` / `+1 GiB` / `+200 MiB/h`).
3. **Fast, Zero-Bloat Auto Maintenance (`space_auto_maintain.py`)**
   - Uses a single `lsof -n -P -Fn` snapshot to safely skip open files in milliseconds.
   - Automatically compacts Space Keeper's own `.jsonl` logs (`<= 200` lines) so the tool itself never bloats over time.
   - Rotates and `tar -tzf`-verifies closed diagnostic logs to Google Drive (or local backup) and evicts synced Drive File Provider caches.
4. **MCP Server for AI Agents (`mcp_server.py`)**
   - Zero-dependency Python 3 stdio JSON-RPC 2.0 MCP server exposing:
     `space_status`, `space_watchdog`, `space_cleanup_preview`, `space_cleanup_apply`, `space_large_paths`, `space_drill`, `space_recovery_scan`, `space_drive_evict`.
   - Register in Codex (`~/.codex/config.toml`) or Claude (`~/.claude.json`):
     ```toml
     [mcp_servers.space-steward]
     command = "/usr/bin/python3"
     args = ["/path/to/space-keeper-mac/mcp_server.py"]
     ```
5. **Native macOS SwiftUI App (`SpaceSteward.swift`)**
   - Build locally with `bash build.sh`.

## Running Tests

```bash
python3 -B -m unittest test_space_watchdog.py test_recovery_strategy.py
```

## License

MIT
