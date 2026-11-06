**[English](mcp.md)** · [Українська](mcp.uk.md)

# MCP server: diagnosing an infobase through the BridgeTool agent

`python -m migrator mcp` starts an MCP server that launches a 1C infobase
together with `BridgeTool.epf` as its agent and runs read-only diagnostics in
it. There is no separate diagnostic processor: the agent is BridgeTool itself
and the channel is the same `bridge\request.json` / `request.json.result.json`
exchange ([architecture.md](architecture.md)). Reading another (server)
infobase goes, as in transfers, only through `com_query.ps1`.

## Running

    python -m migrator mcp                       # stdio
    python -m migrator mcp --http --port 8790    # HTTP: POST http://127.0.0.1:8790/mcp

Claude Code (`.mcp.json`):

```json
{
  "mcpServers": {
    "migrator": {
      "command": "python",
      "args": ["-m", "migrator", "mcp"],
      "cwd": "<path to Migrator>"
    }
  }
}
```

Implemented on the standard library (JSON-RPC 2.0: `initialize`,
`tools/list`, `tools/call`, `ping`); the `mcp` package is not required.

## Tools

| Tool | What it does |
|---|---|
| `start_infobase` | Runs `1cv8.exe ENTERPRISE` with `/Execute BridgeTool.epf`. Exactly one of `file_path` / `server` (`Server\Base`); optional `user` (`/N`), `platform_exe`. No password is accepted. Other open 1C clients do not block the launch. |
| `stop_infobase` | Graceful agent shutdown (`stop.txt`). |
| `status` | Whether the agent runs, which infobase, Migrator version. |
| `query` | 1C query in the agent's infobase (`ВыполнитьЗапрос`), rows as JSON. |
| `eval` | BSL expression (`Вычислить` in BridgeTool), e.g. `Константы.Х.Получить()`. |
| `current_user` | `ПользователиИнформационнойБазы.ТекущийПользователь()` (name, UUID) and `Пользователи.ТекущийПользователь()` in the agent's infobase. |
| `register_records` | First N records of a register (`kind`, default `РегистрСведений`) with an optional `where`. |
| `com_query` | Query another infobase via `com_query.ps1`. `Usr`/`Pwd` in the connection string are rejected - domain authentication only. |

## Read-only

- `query`, `eval`, `register_records`, `com_query` reject text containing
  write words (`Записать`, `Удалить`, `Провести`, `УстановитьПометкуУдаления`,
  transactions, `УстановитьПривилегированныйРежим`, `Выполнить`/`Вычислить`,
  BridgeTool write primitives) and, for queries, `ПОМЕСТИТЬ`/`УНИЧТОЖИТЬ`.
  This is a guard against accidental writes, not a sandbox.
- `eval` takes an expression only: a multi-statement fragment cannot return
  a value over the BridgeTool protocol (that needs a new `ObjectModule.bsl`
  function and an `.epf` rebuild).
- Every command runs on the server (`ОбробитиНаСервере` in the BridgeTool
  form), so server common modules are available, e.g.
  `Пользователи.ТекущийПользователь()`.

## Limitations

- One infobase per server at a time: BridgeTool has a single bootstrap file
  (`_launch_config.txt`).
- An infobase being updated (`update_database`, Designer) will not open:
  `start_infobase` returns `TimeoutError` (process exited on its own).
- A large infobase takes minutes to start (measured: ~130 s), so
  `ready_timeout` defaults to 300 s.
- Launch logs: `BridgeTool\bridge\mcp_session.log` (Python) and
  `BridgeTool\bridge\bridge_startup.log` (the processor itself).
