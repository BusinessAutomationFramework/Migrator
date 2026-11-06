"""
MCP-сервер Migrator: запуск бази 1С з BridgeTool.epf як агентом і
діагностика цієї бази лише на читання.

    python -m migrator mcp                      # stdio (для Claude Code / .mcp.json)
    python -m migrator mcp --http --port 8790   # HTTP, POST /mcp

Це НЕ паралельний канал до 1С: агентом є той самий BridgeTool.epf, що й
у переносі, а обмін - той самий bridge\\request.json / .result.json
(bridge_client.Bridge1C.call_expression). Читання ІНШОЇ (серверної) бази -
так само лише через com_query.ps1 і лише з доменною автентифікацією.

Протокол - мінімальний JSON-RPC 2.0 MCP (initialize, tools/list,
tools/call, ping) на стандартній бібліотеці, без пакета `mcp`: stdio -
рядок JSON на повідомлення; HTTP - один JSON-запит у тілі POST, JSON-
відповідь (режим streamable HTTP без SSE).
"""

from __future__ import annotations

import json
import re
import sys
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from threading import Lock

from migrator._version import __version__
from migrator.engine import bridge_client

PROTOCOL_VERSION = "2025-06-18"

# Слова, з якими вираз НЕ виконується: запис/видалення/проведення даних,
# транзакції, привілейований режим, динамічне виконання й примітиви запису
# самого BridgeTool. Перевірка текстова (без урахування регістру) - це
# запобіжник від випадкового запису, а не пісочниця.
_WRITE_WORDS = [
    "Записать", "Записати", "Удалить", "Видалити", "УстановитьПометкуУдаления",
    "Провести", "ОтменаПроведения", "НачатьТранзакцию", "ЗафиксироватьТранзакцию",
    "УстановитьПривилегированныйРежим", "Выполнить", "ВиконатиКод", "Вычислить",
    "ЗаписатиЕлементи", "ЗаписатиЗВикликомБізнесЛогіки", "ВидалитиЕлемент",
    "УстановитьЗначение", "Заблокировать", "ЗавершитьРаботуСистемы",
    "УдалитьФайлы", "ПереместитьФайл", "КопироватьФайл", "ЗапуститьПриложение",
    "Write", "Delete", "BeginTransaction", "CommitTransaction", "Execute", "Eval",
]
_WRITE_RE = re.compile(r"(?<![\wА-Яа-яЁёІіЇїЄєҐґ])(" + "|".join(_WRITE_WORDS) + r")(?![\wА-Яа-яЁёІіЇїЄєҐґ])",
                       re.IGNORECASE)
_QUERY_WRITE_RE = re.compile(r"\b(ПОМЕСТИТЬ|INTO|УНИЧТОЖИТЬ|DROP)\b", re.IGNORECASE)
_IDENT_RE = re.compile(r"^[A-Za-zА-Яа-яЁёІіЇїЄєҐґ_][\wА-Яа-яЁёІіЇїЄєҐґ]*$")


class _Session:
    """Одна запущена база з агентом (BridgeTool має один bootstrap-файл -
    тому одночасно лише одна сесія на сервер)."""

    def __init__(self) -> None:
        self.bridge: bridge_client.Bridge1C | None = None
        self.target: str | None = None
        self.lock = Lock()


SESSION = _Session()


def _require_bridge() -> bridge_client.Bridge1C:
    if SESSION.bridge is None or SESSION.bridge._proc is None or SESSION.bridge._proc.poll() is not None:
        raise RuntimeError("Агент не запущений: спершу викличте start_infobase")
    return SESSION.bridge


def _check_read_only(text: str) -> None:
    match = _WRITE_RE.search(text)
    if match:
        raise ValueError(f"Відхилено: '{match.group(1)}' - інструмент лише на читання")


def _check_query(text: str) -> None:
    _check_read_only(text)
    match = _QUERY_WRITE_RE.search(text)
    if match:
        raise ValueError(f"Відхилено: '{match.group(1)}' - лише один SELECT без тимчасових таблиць")


def _call(expression: str, timeout: int) -> object:
    result = _require_bridge().call_expression(expression, timeout=timeout)
    if not result.get("ok"):
        raise RuntimeError(result.get("error"))
    return result.get("value")


# --- інструменти -----------------------------------------------------------

def tool_start_infobase(file_path: str | None = None, server: str | None = None,
                        platform_exe: str | None = None, user: str | None = None,
                        ready_timeout: int = 300) -> dict:
    if bool(file_path) == bool(server):
        raise ValueError("Задайте рівно одне: file_path або server ('Сервер\\База')")
    if SESSION.bridge is not None:
        tool_stop_infobase()
    connect_args = ["/F", file_path] if file_path else ["/S", server]
    bridge = bridge_client.Bridge1C(
        platform_exe=platform_exe or bridge_client.DEV.platform_exe,
        connect_args=connect_args,
        user=user,
        # Пароль свідомо не приймається: лише користувач без пароля або
        # автентифікація ОС.
        password=None,
    )
    bridge.session_log = bridge.exchange_dir / "mcp_session.log"
    # Власний лог BridgeTool (bridge_startup.log) - видно, чи дійшло до форми.
    bridge.bridge_log_dir = bridge.exchange_dir
    # Користувач може тримати власний клієнт 1С відкритим - агент лише читає.
    bridge.start(ready_timeout=ready_timeout, check_running_clients=False)
    SESSION.bridge = bridge
    SESSION.target = file_path or server
    version = bridge.call_expression("ВерсіяBridgeTool()", timeout=30).get("value")
    return {"started": SESSION.target, "pid": bridge._proc.pid, "bridge_version": version}


def tool_stop_infobase() -> dict:
    target = SESSION.target
    if SESSION.bridge is not None:
        SESSION.bridge.stop()
    SESSION.bridge = None
    SESSION.target = None
    return {"stopped": target}


def tool_status() -> dict:
    running = SESSION.bridge is not None and SESSION.bridge._proc is not None and SESSION.bridge._proc.poll() is None
    return {"migrator_version": __version__, "running": running, "target": SESSION.target}


def tool_query(text: str, timeout: int = 90) -> object:
    _check_query(text)
    return _call(bridge_client._bsl_call("ВыполнитьЗапрос", text), timeout)


def tool_eval(expression: str, timeout: int = 90) -> object:
    _check_read_only(expression)
    return _call(expression, timeout)


def tool_current_user() -> dict:
    info = {}
    probes = {
        "ib_user_name": "ПользователиИнформационнойБазы.ТекущийПользователь().Имя",
        "ib_user_full_name": "ПользователиИнформационнойБазы.ТекущийПользователь().ПолноеИмя",
        "ib_user_uuid": "Строка(ПользователиИнформационнойБазы.ТекущийПользователь().УникальныйИдентификатор)",
        "catalog_user": "Пользователи.ТекущийПользователь()",
        "catalog_user_presentation": "Строка(Пользователи.ТекущийПользователь())",
        "computer": "ИмяКомпьютера()",
    }
    for key, expression in probes.items():
        result = _require_bridge().call_expression(expression, timeout=30)
        info[key] = result.get("value") if result.get("ok") else {"error": result.get("error")}
    return info


def tool_register_records(register: str, kind: str = "РегистрСведений", where: str = "",
                          limit: int = 100) -> object:
    if not _IDENT_RE.match(register) or not _IDENT_RE.match(kind):
        raise ValueError("register і kind - імена метаданих, напр. РабочееМестоПользователя / РегистрСведений")
    text = f"ВЫБРАТЬ ПЕРВЫЕ {int(limit)} * ИЗ {kind}.{register} КАК Т"
    if where:
        text += f" ГДЕ {where}"
    return tool_query(text)


def tool_com_query(connection_string: str, text: str, timeout: int = 120) -> object:
    if re.search(r"\b(Usr|Pwd)\s*=", connection_string, re.IGNORECASE):
        raise ValueError("Usr/Pwd у рядку підключення заборонені - лише доменна автентифікація")
    _check_query(text)
    return bridge_client.query_via_com(connection_string, text, timeout=timeout)


_STR = {"type": "string"}
_INT = {"type": "integer"}

TOOLS = {
    "start_infobase": (tool_start_infobase, "Запустити базу 1С (1cv8.exe ENTERPRISE) з BridgeTool.epf як агентом. "
                       "Рівно одне з file_path / server. Пароль не приймається.",
                       {"file_path": _STR, "server": {"type": "string", "description": "Сервер\\База"},
                        "platform_exe": _STR, "user": _STR, "ready_timeout": _INT}, []),
    "stop_infobase": (tool_stop_infobase, "Штатно завершити агента (stop.txt).", {}, []),
    "status": (tool_status, "Стан сесії агента і версія Migrator.", {}, []),
    "query": (tool_query, "Виконати запит 1С у запущеній базі (лише SELECT), повернути рядки JSON.",
              {"text": _STR, "timeout": _INT}, ["text"]),
    "eval": (tool_eval, "Обчислити вираз BSL у запущеній базі (Вычислить у BridgeTool). Вирази з записом, "
             "транзакціями, Выполнить/Вычислить відхиляються.", {"expression": _STR, "timeout": _INT}, ["expression"]),
    "current_user": (tool_current_user, "Поточний користувач ІБ і Пользователи.ТекущийПользователь() у базі агента.",
                     {}, []),
    "register_records": (tool_register_records, "Перші N записів регістра (за замовч. РегистрСведений) з умовою ГДЕ.",
                         {"register": _STR, "kind": _STR, "where": _STR, "limit": _INT}, ["register"]),
    "com_query": (tool_com_query, "Запит до ІНШОЇ бази через com_query.ps1 (COM, лише читання, без Usr/Pwd), "
                  "напр. Srvr=\"REN-SER-DB1\";Ref=\"TEST_SKI_HIRE\";",
                  {"connection_string": _STR, "text": _STR, "timeout": _INT}, ["connection_string", "text"]),
}


def _tools_list() -> list[dict]:
    return [
        {"name": name, "description": desc,
         "inputSchema": {"type": "object", "properties": props, "required": required}}
        for name, (_, desc, props, required) in TOOLS.items()
    ]


def handle(message: dict) -> dict | None:
    """Один JSON-RPC запит -> відповідь (None для нотифікацій)."""
    method = message.get("method")
    msg_id = message.get("id")
    if msg_id is None:
        return None
    try:
        if method == "initialize":
            result = {"protocolVersion": PROTOCOL_VERSION, "capabilities": {"tools": {}},
                      "serverInfo": {"name": "migrator", "version": __version__}}
        elif method == "ping":
            result = {}
        elif method == "tools/list":
            result = {"tools": _tools_list()}
        elif method == "tools/call":
            params = message.get("params") or {}
            name = params.get("name")
            if name not in TOOLS:
                raise KeyError(f"Невідомий інструмент: {name}")
            try:
                with SESSION.lock:
                    value = TOOLS[name][0](**(params.get("arguments") or {}))
                result = {"content": [{"type": "text", "text": json.dumps(value, ensure_ascii=False, indent=1)}]}
            except Exception as exc:  # помилка інструмента - це результат, не збій протоколу
                result = {"content": [{"type": "text", "text": f"{type(exc).__name__}: {exc}"}], "isError": True}
        else:
            return {"jsonrpc": "2.0", "id": msg_id, "error": {"code": -32601, "message": f"Method not found: {method}"}}
        return {"jsonrpc": "2.0", "id": msg_id, "result": result}
    except Exception as exc:
        return {"jsonrpc": "2.0", "id": msg_id, "error": {"code": -32603, "message": str(exc)}}


def serve_stdio() -> None:
    # stdout - канал протоколу; діагностичні print() bridge_client - у stderr.
    out = sys.stdout
    sys.stdout = sys.stderr
    try:
        for line in sys.stdin:
            if not line.strip():
                continue
            try:
                response = handle(json.loads(line))
            except json.JSONDecodeError as exc:
                response = {"jsonrpc": "2.0", "id": None, "error": {"code": -32700, "message": str(exc)}}
            if response is not None:
                out.write(json.dumps(response, ensure_ascii=False) + "\n")
                out.flush()
    finally:
        tool_stop_infobase()


class _HttpHandler(BaseHTTPRequestHandler):
    def do_POST(self) -> None:  # noqa: N802
        if self.path.rstrip("/") != "/mcp":
            self.send_error(404)
            return
        body = self.rfile.read(int(self.headers.get("Content-Length", 0)))
        try:
            response = handle(json.loads(body))
        except json.JSONDecodeError as exc:
            response = {"jsonrpc": "2.0", "id": None, "error": {"code": -32700, "message": str(exc)}}
        if response is None:
            self.send_response(202)
            self.end_headers()
            return
        data = json.dumps(response, ensure_ascii=False).encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def log_message(self, fmt: str, *args) -> None:
        sys.stderr.write(fmt % args + "\n")


def serve_http(host: str, port: int) -> None:
    server = ThreadingHTTPServer((host, port), _HttpHandler)
    print(f"Migrator MCP: http://{host}:{port}/mcp", file=sys.stderr)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        tool_stop_infobase()
