"""
Реєстр операцій пайплайна (хуків), які можна навісити на схему переносу за
іменем у field "hooks" (schema.py: HookSpec). Кожен хук - звичайна функція
(ctx, **args) -> None, ctx - engine.TransferContext поточного запуску.
Стадії: before_read, before_write, after_each_item, after_write
(engine.py викликає run() у кожній з цих точок).
"""

_REGISTRY: dict[str, callable] = {}


def register(name: str):
    def decorator(fn):
        _REGISTRY[name] = fn
        return fn
    return decorator


def get(name: str):
    if name not in _REGISTRY:
        raise KeyError(f"Хук '{name}' не зареєстровано (доступні: {', '.join(sorted(_REGISTRY)) or '(жодного)'})")
    return _REGISTRY[name]


def run(stage: str, ctx, hook_specs) -> None:
    for spec in hook_specs:
        if spec.stage != stage:
            continue
        get(spec.name)(ctx, **spec.args)


@register("require_fields")
def require_fields(ctx, fields: list[str]) -> None:
    """before_write: попереджає (не блокує запис) про рядки з порожнім
    обов'язковим полем - не блокуємо перенос, бо джерело може містити
    легітимно неповні старі записи, але оператору варто про це знати."""
    for row in ctx.rows:
        ref = row.get("Ссылка")
        row_id = ref.get("__ref_uuid__") if isinstance(ref, dict) else "?"
        for field_name in fields:
            value = row.get(field_name)
            if value in (None, ""):
                ctx.log(f"ПОПЕРЕДЖЕННЯ: {row_id} - порожнє обов'язкове поле '{field_name}'")


@register("log_progress")
def log_progress(ctx) -> None:
    """after_each_item: викликається ЛИШЕ якщо цей хук заявлено у схемі -
    інакше рушій пише всю пачку одним запитом до BridgeTool (швидше).
    Читає ctx.item/ctx.index/ctx.total, що engine.py виставляє ПЕРЕД
    кожним викликом (це рантайм-стан ітерації, не YAML-аргумент хука)."""
    ref = ctx.item.get("Ссылка")
    row_id = ref.get("__ref_uuid__") if isinstance(ref, dict) else "?"
    ctx.log(f"[{ctx.index}/{ctx.total}] {row_id}")


@register("print_summary")
def print_summary(ctx) -> None:
    """after_write: підсумок запису (перший рядок відповіді BridgeTool).
    Читає ctx.result, що engine.py виставляє перед викликом."""
    first_line = ctx.result.splitlines()[0] if ctx.result else "(порожня відповідь)"
    ctx.log(f"Підсумок {ctx.schema.kind}.{ctx.schema.name}: {first_line}")


@register("log_query")
def log_query(ctx) -> None:
    """before_read: логує СЕЛЕКТ-запит, яким буде прочитано джерело -
    корисно для діагностики select_mode=explicit (яка саме мапа полів
    реально пішла у запит)."""
    ctx.log(f"Запит: {ctx.query}")


@register("rename_field")
def rename_field(ctx, from_field: str, to_field: str) -> None:
    """before_write: перейменовує ключ у КОЖНОМУ рядку ctx.rows з
    from_field на to_field. Потрібно, коли select_query() змушений
    прочитати поле під ІНШИМ SQL-алиасом, ніж реальна назва поля приймача -
    напр. складене поле "Владелец" (СправочникСсылка.ВидыНоменклатуры АБО
    .Номенклатура), яке com_query.ps1/V83.COMConnector повертає null, якщо
    результуюча колонка запиту названа ТОЧНО як стандартний реквізит
    джерела - навіть після ВЫРАЗИТЬ(... КАК Тип) (перевірено емпірично
    2026-08-12, Transfer/seasons/schema.yaml). Схема читає під безпечним
    алісом (напр. "ВладелецВид") і перейменовує назад цим хуком ПЕРЕД
    записом, щоб write_items знайшов правильне поле на приймачі."""
    for row in ctx.rows:
        if from_field in row:
            row[to_field] = row.pop(from_field)


@register("create_ib_users")
def create_ib_users(ctx, login_field: str = "Наименование", enabled: bool = True, skip_deleted: bool = True) -> None:
    """after_write: для кожного перенесеного рядка запускає БСП-логіку
    створення/прив'язки користувача інформаційної бази через
    bridge.write_with_business_logic (BridgeTool >= 1.4.0) - на відміну від
    основного шляху write_items(), який навмисно встановлює
    ОбменДанными.Загрузка=Истина і тому ПРОПУСКАЄ
    ПользователиСлужебный.НачатьОбработкуПользователяИБ/
    ЗавершитьОбработкуПользователяИБ (Справочник.Пользователи.ПередЗаписью/
    ПриЗаписи виходять одразу за цим прапорцем). Довідник Пользователи в SKI
    не має власного поля "Код" (CodeLength=0, перевірено емпірично
    2026-08-12) - як логін (ОписаниеПользователяИБ.Имя) типово береться
    login_field ("Наименование"). Паролі НЕ встановлюються (без реквізиту
    Пароль обліковий запис створюється без пароля - навмисно, за вимогою
    користувача); enabled керує ВходВПрограммуРазрешен. skip_deleted
    пропускає рядки з ПометкаУдаления=Истина - немає сенсу створювати
    обліковий запис для елемента, позначеного на видалення в джерелі."""
    bridge = ctx._engine.bridge
    for row in ctx.rows:
        ref = row.get("Ссылка")
        row_uuid = ref.get("__ref_uuid__") if isinstance(ref, dict) else None
        if not row_uuid:
            continue
        if skip_deleted and row.get("ПометкаУдаления"):
            ctx.log(f"[create_ib_users] {row_uuid} - позначено на видалення, пропущено")
            continue
        login = row.get(login_field)
        if not login:
            ctx.log(f"[create_ib_users] ПОПЕРЕДЖЕННЯ: {row_uuid} - порожній {login_field}, користувача ІБ пропущено")
            continue
        additional_properties = {
            "ОписаниеПользователяИБ": {
                "Действие": "Записать",
                "Имя": login,
                "ВходВПрограммуРазрешен": enabled,
            }
        }
        try:
            result = bridge.write_with_business_logic(ctx.schema.kind, ctx.schema.name, row_uuid, additional_properties)
            описание = result.get("ОписаниеПользователяИБ", {}) if isinstance(result, dict) else {}
            ctx.log(f"[create_ib_users] {row_uuid} ({login}): {описание.get('РезультатДействия', '?')}")
        except Exception as exc:
            ctx.log(f"[create_ib_users] ПОМИЛКА {row_uuid} ({login}): {exc}")


@register("remap_reference")
def remap_reference(ctx, field: str, uuid_map: dict[str, str]) -> None:
    """before_write: для посилального поля field підміняє __ref_uuid__ за
    словником uuid_map {старий_uuid: новий_uuid} (тип __ref_type__ не
    міняється - лише сам UUID). Потрібно для передвизначених елементів,
    чий UUID НЕ збігається між джерелом і приймачем (на відміну від
    звичайних елементів, де внутрішній UUID зберігається переносом 1:1) -
    напр. Справочник.ВидыНоменклатуры."Прокат літній" має різний UUID у
    TEST_SKI_HIRE й DEV/SKI (перевірено емпірично 2026-08-12), тоді як
    "Прокат зимовий" - однаковий. Без ремапу рядки з таким полем пишуться
    з UUID джерела, що в приймачі є "висячим" посиланням (1С це толерує
    мовчки - запис не падає, але посилання ні на що не вказує)."""
    for row in ctx.rows:
        ref = row.get(field)
        if isinstance(ref, dict) and "__ref_uuid__" in ref:
            new_uuid = uuid_map.get(ref["__ref_uuid__"])
            if new_uuid:
                row[field] = {**ref, "__ref_uuid__": new_uuid}
