"""Валидация и обработка Form.Info из OpenCode (общая для bot и web)."""
from __future__ import annotations

import math
import re
from datetime import date, datetime
from typing import Any
from urllib.parse import urlsplit

EMAIL_RE = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")


def _values_equal(a: Any, b: Any) -> bool:
    if isinstance(a, bool) or isinstance(b, bool):
        return isinstance(a, bool) and isinstance(b, bool) and a == b
    if isinstance(a, (int, float)) and isinstance(b, (int, float)):
        return a == b
    if a is None:
        return False
    return str(a) == str(b)


def field_visible(field: dict[str, Any], answers: dict[str, Any]) -> bool:
    for cond in field.get("when") or []:
        if not isinstance(cond, dict):
            continue
        key = cond.get("key")
        op = cond.get("op", "eq")
        wanted = cond.get("value")
        present = key in answers
        actual = answers.get(key)
        eq = present and _values_equal(actual, wanted)
        if op == "eq" and not eq:
            return False
        if op == "neq" and eq:
            return False
    return True


def is_hidden(field: dict[str, Any]) -> bool:
    return bool(field.get("hidden"))


def initial_answers(form: dict[str, Any]) -> dict[str, Any]:
    """Значения по умолчанию (включая hidden, если default задан)."""
    answers: dict[str, Any] = {}
    for field in form.get("fields") or []:
        if not isinstance(field, dict):
            continue
        key = field.get("key")
        if not key:
            continue
        if "default" in field and field["default"] is not None:
            answers[key] = field["default"]
    return answers


def visible_fields(form: dict[str, Any], answers: dict[str, Any]) -> list[dict[str, Any]]:
    out = []
    for field in form.get("fields") or []:
        if not isinstance(field, dict):
            continue
        if is_hidden(field) or field.get("type") == "external":
            continue
        if field_visible(field, answers):
            out.append(field)
    return out


def _validate_string(field: dict[str, Any], raw: Any, answers: dict[str, Any]) -> tuple[bool, Any]:
    if not isinstance(raw, str):
        return False, "Нужно текстовое значение"
    value = raw.strip()
    required = bool(field.get("required"))
    if not value:
        if required:
            return False, "Поле обязательно для заполнения"
        return True, None
    options = field.get("options") or []
    custom = bool(field.get("custom"))
    if options:
        values = [str(o.get("value")) for o in options if isinstance(o, dict)]
        if value not in values and not custom:
            return False, "Выберите вариант из списка"
    min_len = field.get("minLength")
    max_len = field.get("maxLength")
    if isinstance(min_len, int) and len(value) < min_len:
        return False, f"Минимум символов: {min_len}"
    if isinstance(max_len, int) and len(value) > max_len:
        return False, f"Максимум символов: {max_len}"
    pattern = field.get("pattern")
    if isinstance(pattern, str) and pattern:
        try:
            if not re.search(pattern, value):
                return False, "Значение не соответствует формату"
        except re.error:
            pass
    fmt = field.get("format")
    if fmt == "email" and not EMAIL_RE.match(value):
        return False, "Введите корректный email"
    if fmt == "uri":
        parts = urlsplit(value)
        if not parts.scheme or not parts.netloc:
            return False, "Введите корректный URL"
    if fmt == "date":
        try:
            date.fromisoformat(value)
        except ValueError:
            return False, "Введите дату в формате YYYY-MM-DD"
    if fmt == "date-time":
        try:
            datetime.fromisoformat(value.replace("Z", "+00:00"))
        except ValueError:
            return False, "Введите дату-время в формате ISO 8601"
    return True, value


def _validate_number(field: dict[str, Any], raw: Any, *, integer: bool) -> tuple[bool, Any]:
    if isinstance(raw, bool):
        return False, "Введите число"
    if isinstance(raw, str):
        val = raw.strip().replace(",", ".")
        if not val:
            if field.get("required"):
                return False, "Поле обязательно для заполнения"
            return True, None
        try:
            if integer:
                if not re.fullmatch(r"[+-]?\d+", val):
                    return False, "Введите целое число"
                num: Any = int(val)
            else:
                if not re.fullmatch(r"[+-]?(\d+(\.\d*)?|\.\d+)([eE][+-]?\d+)?", val):
                    return False, "Введите число"
                num = float(val)
        except ValueError:
            return False, "Введите число"
    elif isinstance(raw, (int, float)):
        num = int(raw) if integer and isinstance(raw, int) else raw
        if integer and not isinstance(num, int):
            return False, "Введите целое число"
    else:
        return False, "Введите число"
    if isinstance(num, float) and (math.isnan(num) or math.isinf(num)):
        return False, "Недопустимое число"
    minimum = field.get("minimum")
    maximum = field.get("maximum")
    if isinstance(minimum, (int, float)) and not isinstance(minimum, bool):
        if num < minimum:
            return False, f"Минимальное значение: {minimum}"
    if isinstance(maximum, (int, float)) and not isinstance(maximum, bool):
        if num > maximum:
            return False, f"Максимальное значение: {maximum}"
    return True, num


def validate_field(field: dict[str, Any], raw: Any, answers: dict[str, Any]) -> tuple[bool, Any]:
    """Возвращает (ok, normalized_value | error_text)."""
    ftype = field.get("type")
    if ftype == "string":
        return _validate_string(field, raw, answers)
    if ftype == "number":
        return _validate_number(field, raw, integer=False)
    if ftype == "integer":
        return _validate_number(field, raw, integer=True)
    if ftype == "boolean":
        if isinstance(raw, bool):
            return True, raw
        if isinstance(raw, str):
            low = raw.strip().lower()
            if low in ("true", "да", "yes", "1"):
                return True, True
            if low in ("false", "нет", "no", "0"):
                return True, False
        return False, "Выберите Да или Нет"
    if ftype == "multiselect":
        if isinstance(raw, str):
            # одиночный свой вариант, если custom
            if not field.get("custom"):
                return False, "Выберите варианты кнопками"
            raw = [raw.strip()] if raw.strip() else []
        if not isinstance(raw, list) or any(not isinstance(x, str) for x in raw):
            return False, "Некорректный выбор вариантов"
        values: list[str] = []
        for x in raw:
            x = x.strip()
            if x and x not in values:
                values.append(x)
        option_values = [str(o.get("value")) for o in (field.get("options") or []) if isinstance(o, dict)]
        if option_values and not field.get("custom"):
            for x in values:
                if x not in option_values:
                    return False, "Некорректный вариант выбора"
        min_items = field.get("minItems")
        max_items = field.get("maxItems")
        required = bool(field.get("required"))
        if required and min_items is None:
            min_items = 1
        if isinstance(min_items, int) and len(values) < min_items:
            return False, f"Выберите минимум {min_items}"
        if isinstance(max_items, int) and len(values) > max_items:
            return False, f"Можно выбрать не более {max_items}"
        return True, values
    if ftype == "external":
        return True, None
    return False, f"Неизвестный тип поля: {ftype}"


def validate_answers(form: dict[str, Any], answers: dict[str, Any]) -> tuple[bool, dict[str, Any] | str]:
    """Проверяет видимые поля и собирает итоговый Form.Answer."""
    result: dict[str, Any] = dict(initial_answers(form))
    for field in form.get("fields") or []:
        if not isinstance(field, dict):
            continue
        key = field.get("key")
        if not key:
            continue
        if field.get("type") == "external":
            if is_hidden(field) or not field_visible(field, {**result, **answers}):
                continue
            ack = answers.get(key)
            if not (ack is True or (isinstance(ack, str) and ack.strip().lower() in ("true", "1", "yes", "да"))):
                title = field.get("title") or key
                return False, f"Подтверди выполнение внешнего действия: {title}"
            result[key] = True
            continue
        if is_hidden(field):
            if key in result:
                continue
            # скрытые поля без default не отправляем
            continue
        if not field_visible(field, {**result, **answers}):
            continue
        if key not in answers:
            if field.get("required"):
                return False, f"Не заполнено обязательное поле: {field.get('title') or key}"
            continue
        ok, val = validate_field(field, answers[key], {**result, **answers})
        if not ok:
            title = field.get("title") or key
            return False, f"{title}: {val}"
        if val is not None:
            result[key] = val
        else:
            result.pop(key, None)
    # для скрытых полей без ответа default уже включён; удалим None
    result = {k: v for k, v in result.items() if v is not None}
    return True, result


def field_title(field: dict[str, Any]) -> str:
    return str(field.get("title") or field.get("key") or "Поле")
