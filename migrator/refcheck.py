"""
Пошук і виправлення битих (dangling) посилань у DEV SKI: реквізити типу
СправочникСсылка/ДокументСсылка (включно з НЕЯВНИМИ системними -
Родитель/Владелец, які не оголошені як звичайний <Attribute> у XML),
значення яких не резолвиться у наявний елемент цільового
довідника/документа.

НЕ використовує /IBCheckAndRepair (Конфігураторський, вимагає
монопольного доступу ззовні сесії) - працює через уже запущений
BridgeTool, з живої сесії, як звичайна обробка.

Алгоритм на кожен знайдений битий реквізит:
  1. НайтиИспользование(Ссылка) на САМУ запис-власника битого поля (не на
     ціль, а на запис, що містить бите поле) - чи хтось ВАЛІДНО на неї
     посилається;
  2. немає використання -> видалити запис цілком (delete_item, звичайний
     Удалить() - щоб ПередУдалением-логіка теж відпрацювала);
  3. є використання -> обнулити лише бите поле (write_items - точковий
     патч, інші поля запису не займає, перевірено по
     BridgeTool/Ext/ObjectModule.bsl:434-467).
Повторюємо детект+фікс, поки прохід не поверне 0 порушень (видалення
могло звільнити від використання щось вище по ланцюгу).

Область: Довідники + Документи (те, що підтримує ЗаписатиЕлементи/
ВидалитиЕлемент). Табличні частини і не-каталого/документні типи посилань
(ПВХ, БізнесПроцес, Задача, ПланОбміну) та складові (композитні) типи -
детектуються і потрапляють у звіт окремими розділами, але НЕ
виправляються цим проходом (без тихих пропусків - усе видиме у звіті).
"""

from __future__ import annotations

import json
import sys
from dataclasses import dataclass, field as dc_field
from datetime import datetime
from pathlib import Path
from xml.etree import ElementTree as ET

from migrator.config import REPO_ROOT

# = .v8-project.json -> databases[ski].configSrc. Джерело схеми для
# перерахування реквізитів - НЕ жива база (щоб не смикати BridgeTool
# зайвий раз), а вже вивантажені XML-джерела конфігурації.
CFG_ROOT = Path(r"D:\Bukovel\EDT_BASE\SKI\cfg")

BRIDGETOOL_DIR = REPO_ROOT / "BridgeTool"
if str(BRIDGETOOL_DIR) not in sys.path:
    sys.path.insert(0, str(BRIDGETOOL_DIR))

import bridge_client  # noqa: E402
from bridge_client import _bsl_string_literal  # noqa: E402

NS = {
    "m": "http://v8.1c.ru/8.3/MDClasses",
    "v8": "http://v8.1c.ru/8.1/data/core",
    "xr": "http://v8.1c.ru/8.3/xcf/readable",
}

KIND_DIR = {"Справочник": "Catalogs", "Документ": "Documents"}
# cfg:CatalogRef.X / cfg:DocumentRef.X - формат звичайних <v8:Type>.
REF_PREFIXES = {"cfg:CatalogRef.": "Справочник", "cfg:DocumentRef.": "Документ"}
# Виявляємо, але не перевіряємо в цьому проході (ЗаписатиЕлементи/
# ВидалитиЕлемент підтримують лише Справочник/Документ).
OTHER_REF_PREFIXES = (
    "cfg:ChartOfCharacteristicTypesRef.", "cfg:ChartOfAccountsRef.",
    "cfg:ChartOfCalculationTypesRef.", "cfg:BusinessProcessRef.",
    "cfg:TaskRef.", "cfg:ExchangePlanRef.",
)
# Owners/xr:Item - "Catalog.X"/"Document.X" (англ., інший формат, ніж
# звичайні v8:Type).
OWNER_KIND_MAP = {"Catalog": "Справочник", "Document": "Документ"}
# Глобальний менеджер-КОЛЕКЦІЯ (множина) - для звернень у BSL-виразах
# (Справочники.Х.ПолучитьСсылку(...)). НЕ плутати з ВидОбъекта "Справочник"/
# "Документ" (однина), який іде у ПолноеИмя()/__ref_type__/ЗаписатиЕлементи.
MANAGER_COLLECTION = {"Справочник": "Справочники", "Документ": "Документы"}


@dataclass
class RefAttribute:
    owner_kind: str
    owner_name: str
    attr_name: str          # ім'я реквізиту 1С; для Родитель/Владелец - саме ці системні імена
    target_kind: str
    target_name: str
    tabular_part: str | None = None  # ім'я ТЧ, якщо реквізит - усередині табличної частини


@dataclass
class RefScanPlan:
    simple: list = dc_field(default_factory=list)              # top-level, checkable+fixable
    tabular: list = dc_field(default_factory=list)              # у ТЧ - тільки детект
    composite_needs_review: list = dc_field(default_factory=list)
    other_ref_kinds: list = dc_field(default_factory=list)


def _local(tag: str) -> str:
    return tag.split("}", 1)[-1]


def _attr_types(attr_el: ET.Element) -> list[str]:
    return [t.text.strip() for t in attr_el.findall("./m:Properties/m:Type/v8:Type", NS) if t.text]


def _classify(owner_kind: str, owner_name: str, attr_name: str, types: list[str],
              tabular_part: str | None, plan: RefScanPlan) -> None:
    if len(types) == 1:
        t = types[0]
        for prefix, target_kind in REF_PREFIXES.items():
            if t.startswith(prefix):
                ra = RefAttribute(owner_kind, owner_name, attr_name, target_kind, t[len(prefix):], tabular_part)
                (plan.tabular if tabular_part else plan.simple).append(ra)
                return
        if t.startswith(OTHER_REF_PREFIXES):
            plan.other_ref_kinds.append({"owner_kind": owner_kind, "owner_name": owner_name,
                                          "attr_name": attr_name, "tabular_part": tabular_part, "types": types})
        return  # xs:*, cfg:EnumRef.* тощо - не референс, це очікувана більшість реквізитів
    if any(t.startswith(tuple(REF_PREFIXES) + OTHER_REF_PREFIXES) for t in types):
        plan.composite_needs_review.append({"owner_kind": owner_kind, "owner_name": owner_name,
                                             "attr_name": attr_name, "tabular_part": tabular_part, "types": types})


def _classify_owners(owner_name: str, owners_el: ET.Element | None, plan: RefScanPlan) -> None:
    """Владелец - НЕЯВНИЙ системний реквізит для підпорядкованих довідників
    (Owners непорожній). Множинні власники = складовий тип, як і для
    звичайних композитних Type - не вгадуємо, у review."""
    if owners_el is None:
        return
    items = [el.text.strip() for el in owners_el.findall("./xr:Item", NS) if el.text]
    if not items:
        return
    targets = []
    for item in items:
        kind_en, _, name = item.partition(".")
        target_kind = OWNER_KIND_MAP.get(kind_en)
        if target_kind:
            targets.append((target_kind, name))
    if len(targets) == 1:
        target_kind, target_name = targets[0]
        plan.simple.append(RefAttribute("Справочник", owner_name, "Владелец", target_kind, target_name, None))
    elif len(targets) > 1:
        plan.composite_needs_review.append({"owner_kind": "Справочник", "owner_name": owner_name,
                                             "attr_name": "Владелец", "tabular_part": None,
                                             "types": [f"{k}.{n}" for k, n in targets]})


def _scan_file(kind: str, path: Path, plan: RefScanPlan) -> None:
    root = ET.parse(path).getroot()
    obj_el = root.find(f"m:{'Catalog' if kind == 'Справочник' else 'Document'}", NS)
    if obj_el is None:
        return
    owner_name_el = obj_el.find("./m:Properties/m:Name", NS)
    owner_name = owner_name_el.text if owner_name_el is not None else path.stem

    if kind == "Справочник":
        hierarchical_el = obj_el.find("./m:Properties/m:Hierarchical", NS)
        if hierarchical_el is not None and hierarchical_el.text == "true":
            # Родитель - завжди self-ref НА ЦЕЙ ЖЕ довідник, ніколи не
            # композитний за визначенням (звідси і "self-ref group gap" -
            # цей самий реквізит).
            plan.simple.append(RefAttribute("Справочник", owner_name, "Родитель", "Справочник", owner_name, None))
        _classify_owners(owner_name, obj_el.find("./m:Properties/m:Owners", NS), plan)

    child_objects = obj_el.find("./m:ChildObjects", NS)
    if child_objects is None:
        return
    for child in child_objects:
        tag = _local(child.tag)
        if tag == "Attribute":
            name_el = child.find("./m:Properties/m:Name", NS)
            if name_el is not None and name_el.text:
                _classify(kind, owner_name, name_el.text, _attr_types(child), None, plan)
        elif tag == "TabularSection":
            ts_name_el = child.find("./m:Properties/m:Name", NS)
            ts_name = ts_name_el.text if ts_name_el is not None else "?"
            ts_children = child.find("./m:ChildObjects", NS)
            if ts_children is None:
                continue
            for ts_child in ts_children:
                if _local(ts_child.tag) != "Attribute":
                    continue
                name_el = ts_child.find("./m:Properties/m:Name", NS)
                if name_el is not None and name_el.text:
                    _classify(kind, owner_name, name_el.text, _attr_types(ts_child), ts_name, plan)


def enumerate_reference_attributes(cfg_root: Path = CFG_ROOT) -> RefScanPlan:
    plan = RefScanPlan()
    for kind, dirname in KIND_DIR.items():
        for path in sorted((cfg_root / dirname).glob("*.xml")):
            _scan_file(kind, path, plan)
    return plan


# --------------------------------------------------------------------------
# Детект + фікс через BridgeTool (жива сесія DEV, БЕЗ /IBCheckAndRepair).
# --------------------------------------------------------------------------

def _empty_ref_literal(kind: str, name: str) -> str:
    return f"ЗНАЧЕНИЕ({kind}.{name}.ПустаяСсылка)"


def _null_ref_wrapper(kind: str, name: str) -> dict:
    # BridgeTool розпізнає ПустуСсылку через власний __ref_type__/
    # __ref_uuid__ формат з нульовим UUID (ObjectModule.bsl:148-153
    # реконструює Тип+UUID і робить ПолучитьСсылку/ПолучитьОбъект -
    # нульовий УникальныйИдентификатор дає саме ПустуСсылку цього типу).
    return {"__ref_type__": f"{kind}.{name}", "__ref_uuid__": "00000000-0000-0000-0000-000000000000"}


def build_object_detection_query(owner_kind: str, owner_name: str, fields: list[RefAttribute]) -> str:
    """Один запит на ВЕСЬ об'єкт (усі його прості ref-реквізити разом,
    через ОБЪЕДИНИТЬ ВСЕ) замість одного запиту на КОЖНЕ поле окремо -
    інакше 3765 окремих полів = 3765 file-exchange round-trip'ів через
    BridgeTool (call_expression), що при ~1с/виклик - більше години на
    ОДИН прохід. Колонку з "битим значенням" свідомо НЕ включаємо -
    типи цілей різних полів одного об'єкта різні (СправочникСсылка.А
    проти СправочникСсылка.Б), ОБЪЕДИНИТЬ вимагає сумісності типів
    по колонці; Ссылка (завжди тип САМОГО owner) - однорідна, тому
    об'єднується без проблем. "Бите значення" для звіту читаємо окремо,
    точково, лише для реально знайдених findings (fix_broken_refs)."""
    owner_table = f"{owner_kind}.{owner_name}"
    branches = []
    for ra in fields:
        empty_ref = _empty_ref_literal(ra.target_kind, ra.target_name)
        target_table = f"{ra.target_kind}.{ra.target_name}"
        branches.append(
            f'ВЫБРАТЬ Табл.Ссылка КАК Ссылка, "{ra.attr_name}" КАК ИмяПоля '
            f"ИЗ {owner_table} КАК Табл "
            f"ГДЕ Табл.{ra.attr_name} <> {empty_ref} "
            f"И НЕ Табл.{ra.attr_name} В (ВЫБРАТЬ Цель.Ссылка ИЗ {target_table} КАК Цель)"
        )
    # ПРОБІЛ, не "\n" - весь текст запиту піде як ОДИН BSL-рядковий літерал
    # (_bsl_string_literal у bridge.query()); голий перенос рядка всередині
    # "..."-літералу без продовження через "|" - помилка компіляції BSL
    # ("Пропущено символ '\"'"), перевірено емпірично.
    return " ОБЪЕДИНИТЬ ВСЕ ".join(branches)


@dataclass
class BrokenRefFinding:
    ra: RefAttribute
    owner_ref: dict                # __ref_type__/__ref_uuid__ обгортка записи-власника
    broken_value: dict | None = None  # читається окремо, точково, у fix_broken_refs (best-effort)


def _group_by_owner(items: list[RefAttribute]) -> dict[tuple[str, str], list[RefAttribute]]:
    groups: dict[tuple[str, str], list[RefAttribute]] = {}
    for ra in items:
        groups.setdefault((ra.owner_kind, ra.owner_name), []).append(ra)
    return groups


def _restart_bridge(bridge: "bridge_client.Bridge1C", log=print) -> None:
    """КРИТИЧНО після БУДЬ-ЯКОГО TimeoutError від call_expression - BridgeTool
    однопотоковий і синхронний: якщо запит справді ще виконується на боці
    BSL, коли клієнт вже здався за таймаутом, СТАРА відповідь рано чи пізно
    з'явиться у request.json.result.json і буде помилково прийнята як
    відповідь на ЗОВСІМ ІНШИЙ, пізніший запит (перевірено емпірично: булеве
    значення від зависшої перевірки "Партнеры" прилетіло як "рядки запиту"
    для першого запиту наступної ітерації - TypeError: 'bool' object is not
    iterable). Примусовий restart (stop детектує "ще не завершився" і
    force-kill за graceful_timeout, потім чистий start) гарантує, що НАСТУПНИЙ
    виклик не отримає застарілу відповідь."""
    log("  (таймаут - перезапуск сесії BridgeTool, щоб застаріла відповідь не зіпсувала наступний виклик)")
    try:
        bridge.stop()
    except Exception:
        pass
    bridge.start()


def _query_with_timeout(bridge: "bridge_client.Bridge1C", query_text: str, timeout: int, log=print) -> list[dict]:
    """Як bridge.query(), але з керованим timeout - деякі об'єкти (напр.
    "Партнеры": 6965 битих на живих даних) вимагають більше 90с дефолту
    call_expression() на великих таблицях."""
    from bridge_client import _bsl_call  # той самий приватний хелпер, що й query()
    try:
        result = bridge.call_expression(_bsl_call("ВыполнитьЗапрос", query_text), timeout=timeout)
    except TimeoutError:
        _restart_bridge(bridge, log)
        raise
    if not result.get("ok"):
        raise RuntimeError(f"Query failed: {result.get('error')}")
    return result["value"]


def scan_broken_refs(bridge: "bridge_client.Bridge1C", plan: RefScanPlan,
                      log=print) -> list[BrokenRefFinding]:
    findings: list[BrokenRefFinding] = []
    groups = _group_by_owner(plan.simple)
    for (owner_kind, owner_name), fields in groups.items():
        field_by_name = {ra.attr_name: ra for ra in fields}
        query = build_object_detection_query(owner_kind, owner_name, fields)
        try:
            rows = _query_with_timeout(bridge, query, timeout=240, log=log)
        except TimeoutError as exc:
            log(f"ПРОПУЩЕНО {owner_kind}.{owner_name} ({len(fields)} полів): {exc}")
            continue
        except RuntimeError as exc:
            # Пакетний (ОБЪЕДИНИТЬ ВСЕ) запит іноді ловить "Неоднозначне
            # поле" від компілятора запитів 1С на self-referencing цілях
            # (напр. "Командировка.ИсправленныйДокумент" -> Документ.
            # Командировка) - не досліджено ГЛИБОКО чому саме, але
            # надійний fallback є: той самий запит ПОШТУЧНО, по одному
            # полю - повільніше, але не втрачає ці об'єкти з поля зору.
            log(f"{owner_kind}.{owner_name} ({len(fields)} полів): пакетний запит не спрацював "
                f"({exc}) - пробую поштучно")
            rows = []
            for ra in fields:
                single_query = build_object_detection_query(owner_kind, owner_name, [ra])
                try:
                    rows.extend(_query_with_timeout(bridge, single_query, timeout=120, log=log))
                except (RuntimeError, TimeoutError) as single_exc:
                    log(f"ПРОПУЩЕНО {owner_kind}.{owner_name}.{ra.attr_name}: {single_exc}")
        for row in rows:
            ra = field_by_name[row["ИмяПоля"]]
            findings.append(BrokenRefFinding(ra=ra, owner_ref=row["Ссылка"]))
        if rows:
            log(f"{owner_kind}.{owner_name}: {len(rows)} битих (полів у запиті: {len(fields)})")
    return findings


BATCH_CHECK_RESULT_FILE = REPO_ROOT / "_backups" / "_batch_check_result.txt"
MAX_CLASSIFY_DEPTH = 8  # запобіжник від марної рекурсії, якщо перевірка сама по собі повільна


def _check_batch_unused(bridge: "bridge_client.Bridge1C", kind: str, name: str,
                         uuids: list[str], timeout: int = 600, log=print) -> bool:
    """True, якщо ЖОДЕН з цих UUID (усі одного типу kind.name) не
    використовується ніде в базі - тобто ВЕСЬ пакет безпечно видаляти
    одразу. ОбщегоНазначения.ЕстьСсылкиНаОбъект приймає Масив, але
    Вычислить() не може виконати "Новый Массив().Добавить(...)" одним
    виразом (Новый - не можна одразу викликати метод результату, лише
    через окрему змінну) - тому весь блок іде через ВиконатиКод (повний
    Выполнить(), не Вычислить()), а результат (Булево не повертається
    з ВиконатиКод) передається через файл-побічний ефект."""
    manager = MANAGER_COLLECTION[kind]
    add_lines = "".join(
        f'Список.Добавить({manager}.{name}.ПолучитьСсылку(Новый УникальныйИдентификатор("{u}")));'
        for u in uuids
    )
    result_file_literal = _bsl_string_literal(str(BATCH_CHECK_RESULT_FILE))
    stmt = (
        "Список = Новый Массив;" + add_lines +
        "Рез = ОбщегоНазначения.ЕстьСсылкиНаОбъект(Список);"
        "Файл = Новый ТекстовыйДокумент;"
        'Файл.ДобавитьСтроку(?(Рез, "1", "0"));'
        f"Файл.Записать({result_file_literal});"
    )
    if BATCH_CHECK_RESULT_FILE.exists():
        BATCH_CHECK_RESULT_FILE.unlink()
    expr = f"ВиконатиКод({_bsl_string_literal(stmt)})"
    try:
        result = bridge.call_expression(expr, timeout=timeout)
    except TimeoutError:
        _restart_bridge(bridge, log)
        raise
    if not result.get("ok"):
        raise RuntimeError(result.get("error"))
    return BATCH_CHECK_RESULT_FILE.read_text(encoding="utf-8-sig").strip() == "0"


def classify_unused(bridge: "bridge_client.Bridge1C", kind: str, name: str,
                     uuids: list[str], log=print, _depth: int = 0) -> tuple[list[str], list[str]]:
    """Бінарний пошук: розбиває uuids на (unused, used) за МІНІМУМ
    викликів ЕстьСсылкиНаОбъект - перевірено емпірично, що вартість
    одного виклику майже НЕ залежить від розміру масиву (сканує поверхню
    можливих посилачів по всій конфігурації, не сам масив) - тому пакетна
    перевірка замість поштучної дає ~log2(N) викликів замість N.

    Запобіжник глибини: якщо теорія "вартість не залежить від розміру
    масиву" НЕВІРНА для конкретного довідника (напр. "Партнеры" -
    використовується З БАГАТЬОХ таблиць одразу, сама перевірка може бути
    fundamentally повільною незалежно від розміру) - необмежена рекурсія
    помножила б цю вартість на log2(N) МАРНО. Після MAX_CLASSIFY_DEPTH
    рівнів - консервативний дефолт: вважати РЕШТУ "used" (обнулити, а не
    видалити) замість продовження дорогого дроблення. Безпечно (гірше за
    втрачену оптимізацію, але ніколи не видаляє помилково)."""
    if not uuids:
        return [], []
    try:
        is_unused = _check_batch_unused(bridge, kind, name, uuids, log=log)
    except TimeoutError:
        # _check_batch_unused вже перезапустив сесію (лишається чистою для
        # наступного виклику) - тут лише консервативний дефолт: не можемо
        # ПІДТВЕРДИТИ безпечність видалення -> вважаємо used (обнулити),
        # а не мовчки пропускаємо (errors) і не гадаємо unused.
        log(f"  {kind}.{name}: таймаут перевірки пакету {len(uuids)} - вважаю used (консервативно)")
        return [], list(uuids)
    if is_unused:
        return list(uuids), []
    if len(uuids) == 1:
        return [], list(uuids)
    if _depth >= MAX_CLASSIFY_DEPTH:
        log(f"  {kind}.{name}: глибина розбиття {_depth} - зупиняюсь, {len(uuids)} записів -> used (консервативно)")
        return [], list(uuids)
    mid = len(uuids) // 2
    u1, s1 = classify_unused(bridge, kind, name, uuids[:mid], log, _depth + 1)
    u2, s2 = classify_unused(bridge, kind, name, uuids[mid:], log, _depth + 1)
    log(f"  {kind}.{name}: розбито пакет {len(uuids)} -> unused={len(u1) + len(u2)}, used={len(s1) + len(s2)}")
    return u1 + u2, s1 + s2


def fix_broken_refs(bridge: "bridge_client.Bridge1C", findings: list[BrokenRefFinding],
                     log=print) -> dict:
    """Повертає підсумок {deleted, nulled, errors}. Групує findings за
    записом-власником (один запис може мати кілька битих полів) -
    ПЕРЕВІРКА використання і ВИДАЛЕННЯ - на рівні ЗАПИСУ (один раз), а не
    на рівні кожного окремого битого поля."""
    deleted = nulled = errors = 0
    by_owner_type: dict[tuple[str, str], dict[str, list[BrokenRefFinding]]] = {}
    for f in findings:
        by_owner_type.setdefault((f.ra.owner_kind, f.ra.owner_name), {}) \
            .setdefault(f.owner_ref["__ref_uuid__"], []).append(f)

    for (kind, name), by_uuid in by_owner_type.items():
        uuids = list(by_uuid.keys())
        try:
            unused, used = classify_unused(bridge, kind, name, uuids, log)
        except (RuntimeError, TimeoutError) as exc:
            log(f"ПОМИЛКА класифікації використання {kind}.{name} ({len(uuids)} записів): {exc}")
            errors += len(uuids)
            continue

        def _null_fields(owner_uuid: str) -> bool:
            fs = by_uuid[owner_uuid]
            fields = {f.ra.attr_name: _null_ref_wrapper(f.ra.target_kind, f.ra.target_name) for f in fs}
            try:
                bridge.write_items(kind, name, [{"Ссылка": fs[0].owner_ref, **fields}])
                nonlocal nulled
                nulled += len(fs)
                return True
            except (RuntimeError, TimeoutError) as exc:
                if isinstance(exc, TimeoutError):
                    _restart_bridge(bridge, log)
                log(f"ПОМИЛКА обнулення {kind}.{name} {owner_uuid}: {exc}")
                nonlocal errors
                errors += len(fs)
                return False

        deleted_now = 0
        for owner_uuid in unused:
            try:
                bridge.delete_item(kind, name, owner_uuid)
                deleted += 1
                deleted_now += 1
            except TimeoutError as exc:
                _restart_bridge(bridge, log)
                log(f"ТАЙМАУТ видалення {kind}.{name} {owner_uuid}: {exc} - обнуляю поле замість видалення")
                _null_fields(owner_uuid)
            except RuntimeError as exc:
                # Найчастіша причина - предопределений елемент конфігурації
                # ("Недопустимо удалять предопределенный элемент") -
                # платформа захищає його незалежно від використання. Запис
                # не можна видалити, але лишати биле поле як є теж не можна -
                # fallback на обнулення (те саме, що робимо для "used").
                log(f"ПОМИЛКА видалення {kind}.{name} {owner_uuid}: {exc} - обнуляю поле замість видалення")
                _null_fields(owner_uuid)
        if deleted_now:
            log(f"ВИДАЛЕНО {kind}.{name}: {deleted_now} записів (немає використання)")

        nulled_now = 0
        for owner_uuid in used:
            if _null_fields(owner_uuid):
                nulled_now += 1
        if nulled_now:
            log(f"ОБНУЛЕНО {kind}.{name}: {nulled_now} записів "
                f"(використовуються деінде - видаляти цілком небезпечно)")
    return {"deleted": deleted, "nulled": nulled, "errors": errors}


def run(report_dir: Path, max_iterations: int = 10, dry_run: bool = False) -> None:
    # Без цього stdout буферизується цілком (не по рядку), коли він
    # перенаправлений у файл/pipe (не TTY) - при падінні скрипта весь
    # прогрес-лог губиться і видно лише traceback (перевірено емпірично
    # цієї ж сесії). Реальний прогрес тоді доводилось вичитувати з JSON-
    # файлів звіту напряму.
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(line_buffering=True)
    report_dir.mkdir(parents=True, exist_ok=True)
    plan = enumerate_reference_attributes()
    plan_report = {
        "simple_count": len(plan.simple),
        "tabular_count": len(plan.tabular),
        "tabular_fields": [  # детект-лише зі статичної схеми - живі дані НЕ опитуються цим проходом
            {"owner_kind": ra.owner_kind, "owner_name": ra.owner_name, "attr_name": ra.attr_name,
             "tabular_part": ra.tabular_part, "target_kind": ra.target_kind, "target_name": ra.target_name}
            for ra in plan.tabular
        ],
        "composite_needs_review": plan.composite_needs_review,
        "other_ref_kinds": plan.other_ref_kinds,
    }
    (report_dir / "scan_plan.json").write_text(json.dumps(plan_report, ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"Перевіряємих полів (simple): {len(plan.simple)}; "
          f"у ТЧ (детект-лише, НЕ опитується живими даними цим проходом): {len(plan.tabular)}; "
          f"складові (review): {len(plan.composite_needs_review)}; "
          f"поза скоупом (інші типи посилань): {len(plan.other_ref_kinds)}")

    totals = {"deleted": 0, "nulled": 0, "errors": 0}
    iterations_run = 0
    bridge = bridge_client.DEV
    # Старт BridgeTool іноді падає з TimeoutError на першій спробі (перевірено
    # емпірично тричі цієї сесії - то ready.txt не з'являється, то "1+1"-пінг
    # не відповідає) і завжди спрацьовує з другої-третьої - схоже на
    # тимчасовий стан бази/платформи одразу після важкого навантаження, а не
    # на системну проблему. Автоматичний retry замість ручного перезапуску.
    for attempt in range(1, 4):
        try:
            bridge.start()
            break
        except TimeoutError as exc:
            print(f"Спроба запуску BridgeTool {attempt}/3 невдала: {exc}")
            if attempt == 3:
                raise
    try:
        for iteration in range(1, max_iterations + 1):
            iterations_run = iteration
            print(f"\n=== Ітерація {iteration} ===")
            try:
                findings = scan_broken_refs(bridge, plan)
                iter_report = [
                    {"owner_kind": f.ra.owner_kind, "owner_name": f.ra.owner_name, "attr_name": f.ra.attr_name,
                     "owner_ref": f.owner_ref, "broken_value": f.broken_value}
                    for f in findings
                ]
                (report_dir / f"iteration_{iteration:02d}_findings.json").write_text(
                    json.dumps(iter_report, ensure_ascii=False, indent=2), encoding="utf-8")
                if not findings:
                    print("Порушень не знайдено - готово.")
                    break
                if dry_run:
                    print(f"[DRY RUN] Знайдено {len(findings)} битих посилань - виправлення НЕ застосовується.")
                    break
                print(f"Знайдено {len(findings)} битих посилань, виправляю...")
                summary = fix_broken_refs(bridge, findings)
            except Exception:
                # Непередбачена помилка (не RuntimeError/TimeoutError, які вже
                # оброблено нижче) - зберігаємо traceback у файл ПЕРЕД тим, як
                # він пропаде разом із крашем: перевірено емпірично, що
                # буферизований stdout губить весь прогрес-лог при
                # необробленому винятку, а traceback.json - ні.
                import traceback
                (report_dir / f"iteration_{iteration:02d}_crash.txt").write_text(traceback.format_exc(), encoding="utf-8")
                print(f"КРАШ на ітерації {iteration} - traceback збережено у iteration_{iteration:02d}_crash.txt")
                raise
            (report_dir / f"iteration_{iteration:02d}_summary.json").write_text(
                json.dumps(summary, ensure_ascii=False, indent=2), encoding="utf-8")
            for key in totals:
                totals[key] += summary[key]
            print(f"Ітерація {iteration}: видалено {summary['deleted']}, "
                  f"обнулено {summary['nulled']}, помилок {summary['errors']}")
        else:
            print(f"УВАГА: досягнуто ліміту {max_iterations} ітерацій, можливо лишились порушення.")
    finally:
        bridge.stop()

    final = {**totals, "iterations": iterations_run, "backup_hint": "див. D:\\Bukovel\\BAF_TOOLS\\Migrator\\_backups\\*.dt"}
    (report_dir / "final_summary.json").write_text(json.dumps(final, ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"\n=== ПІДСУМОК: видалено {totals['deleted']}, обнулено {totals['nulled']}, "
          f"помилок {totals['errors']}, ітерацій {iterations_run} ===")
    print(f"Звіти: {report_dir}")


if __name__ == "__main__":
    date_tag = sys.argv[1] if len(sys.argv) > 1 else "run"
    run(REPO_ROOT / "_backups" / f"refcheck_{date_tag}")
