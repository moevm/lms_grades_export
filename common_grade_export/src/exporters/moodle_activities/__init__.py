import json

from exporters.moodle_activities.assignment import AssignmentExporter
from exporters.moodle_activities.base import RESPONSE_COLUMNS, ActivityExporter
from exporters.moodle_activities.feedback import FeedbackExporter
from exporters.moodle_activities.quiz import QuizExporter
from pandas import concat, to_datetime

EXPORTERS: dict[str, ActivityExporter] = {
    "feedback": FeedbackExporter(),
    "quiz": QuizExporter(),
    "assign": AssignmentExporter(),
}


def parse_activity_config(value: str) -> list[dict]:
    """Проверить конфигурацию до запросов и записи в таблицу."""
    data = json.loads(value)
    if not isinstance(data, dict) or set(data) != {"activities"} or not isinstance(data["activities"], list):
        raise ValueError('Ожидается JSON {"activities": [...]}')
    seen = set()
    for activity in data["activities"]:
        if not isinstance(activity, dict) or set(activity) - {"type", "id", "cmid", "course_id", "fields"}:
            raise ValueError("Некорректные параметры активности")
        if "cmid" in activity:
            if "id" in activity:
                raise ValueError("Передайте cmid либо id формы, не оба сразу")
        elif not isinstance(activity.get("type"), str) or activity["type"] not in EXPORTERS:
            raise ValueError("Неизвестный тип активности")
        id_key = "cmid" if "cmid" in activity else "id"
        for key in [id_key] + (["course_id"] if "course_id" in activity else []):
            if type(activity.get(key)) is not int or activity[key] <= 0:
                raise ValueError(f"{key} должен быть положительным целым числом")
        identity = (activity.get("course_id"), activity.get("type"), activity.get("id"), activity.get("cmid"))
        if identity in seen:
            raise ValueError("Активность указана несколько раз")
        seen.add(identity)
        fields = activity.get("fields")
        if "fields" in activity and (
            not isinstance(fields, dict)
            or not fields
            or any(
                not key.strip() or not isinstance(column, str) or not column.strip() for key, column in fields.items()
            )
            or len(set(fields.values())) != len(fields)
        ):
            raise ValueError("fields должен содержать уникальные непустые названия столбцов по ID или меткам полей")
    return data["activities"]


def resolve_activities(request, activities, course_ids=None):
    result = []
    seen = set()
    allowed_courses = set(map(int, course_ids)) if course_ids else None
    for config in activities:
        config = config.copy()
        if "cmid" in config:
            module = request("core_course_get_course_module", cmid=config["cmid"])["cm"]
            if module["modname"] not in EXPORTERS:
                raise ValueError(f"Нет обработчика активности {module['modname']}")
            if (
                config.get("type", module["modname"]) != module["modname"]
                or config.get("course_id", module["course"]) != module["course"]
            ):
                raise ValueError("Тип или курс не соответствует cmid")
            config.update(
                type=module["modname"], id=module["instance"], course_id=module["course"], name=module["name"]
            )
        if (
            allowed_courses is not None
            and config.get("course_id") is not None
            and config["course_id"] not in allowed_courses
        ):
            raise ValueError("Активность не принадлежит указанному курсу")
        identity = (config.get("course_id"), config["type"], config["id"])
        if identity in seen:
            raise ValueError("Одна активность выбрана несколько раз")
        seen.add(identity)
        result.append(config)
    return result


def build_user_table(users, request, course_id, activities):
    """Одна строка на userid, ответы разных элементов — отдельными группами столбцов."""
    participants = {user["id"]: user for user in users}
    names = {}
    frames = []
    used_columns = {"userid", "fullname", "username", "email"}
    for config in activities:
        frame = EXPORTERS[config["type"]].export(request, course_id, config, users=users).copy()
        if not frame.columns.is_unique or not set(RESPONSE_COLUMNS) <= set(frame.columns):
            raise ValueError("Некорректные или повторяющиеся столбцы обработчика активности")
        if frame["response_id"].isna().any() or frame["response_id"].duplicated().any():
            raise ValueError("Обработчик вернул повторные или пустые ID ответов")
        names.update(dict(zip(frame["userid"], frame["fullname"], strict=True)))
        title = frame.attrs.get("group_title", config.get("name", config["type"]))
        time_column = f"{title} / Время заполнения"
        if time_column in frame.columns:
            raise ValueError("Название вопроса совпадает со столбцом времени заполнения")
        fields = [column for column in frame.columns if column not in RESPONSE_COLUMNS]
        frame[time_column] = to_datetime(frame["timemodified"], unit="s", utc=True).dt.strftime("%Y-%m-%dT%H:%M:%SZ")
        frame = frame.sort_values(["timemodified", "response_id"], kind="stable")
        # Если другой тип активности хранит несколько отправок, не теряем их:
        # вторая и следующие получают дополнительные столбцы в той же строке.
        numbers = frame.groupby("userid").cumcount()
        groups = list(frame.groupby(numbers, sort=True)) if not frame.empty else [(0, frame)]
        for number, group in groups:
            extra = group.set_index("userid")[[time_column] + fields]
            if number:
                prefix = f"{title} / Ответ {number + 1} / "
                extra = extra.rename(
                    columns={column: prefix + column.removeprefix(title + " / ") for column in extra.columns}
                )
            if used_columns & set(extra.columns):
                raise ValueError("Повторяющиеся столбцы активностей")
            used_columns.update(extra.columns)
            frames.append(extra)
    table = concat(frames, axis=1).fillna("")
    table.insert(0, "email", [participants.get(user_id, {}).get("email", "") for user_id in table.index])
    table.insert(0, "username", [participants.get(user_id, {}).get("username", "") for user_id in table.index])
    table.insert(
        0,
        "fullname",
        [participants.get(user_id, {}).get("fullname", names.get(user_id, "")) for user_id in table.index],
    )
    table.index.name = "userid"
    return table.reset_index()


def build_activity_table(users, request, course_id, activities):
    attempts = [config for config in activities if EXPORTERS[config["type"]].row_mode == "attempts"]
    if not attempts:
        return build_user_table(users, request, course_id, activities)
    other = [config for config in activities if EXPORTERS[config["type"]].row_mode != "attempts"]
    context = build_user_table(users, request, course_id, other) if other else None
    participants = {user["id"]: user for user in users}
    frames = []
    for config in attempts:
        frame = EXPORTERS[config["type"]].export(request, course_id, config, users=users).copy()
        if not frame.columns.is_unique or not set(RESPONSE_COLUMNS) <= set(frame.columns):
            raise ValueError("Некорректные столбцы попыток")
        if frame["response_id"].isna().any() or frame["response_id"].duplicated().any():
            raise ValueError("Повторяющиеся или пустые ID попыток")
        frame = frame.rename(columns={"response_id": "attempt_id", "timemodified": "timefinish"})
        frame["cmid"] = config.get("cmid", "")
        frame["activity_name"] = frame.attrs.get("group_title", config.get("name", config["type"]))
        frame["submitted_at"] = to_datetime(
            frame["timefinish"].where(frame["timefinish"] > 0), unit="s", utc=True
        ).dt.strftime("%Y-%m-%dT%H:%M:%SZ")
        for column in ("username", "email"):
            frame[column] = frame["userid"].map(
                {user_id: user.get(column, "") for user_id, user in participants.items()}
            )
        common = [
            "userid",
            "fullname",
            "username",
            "email",
            "cmid",
            "activity_name",
            "attempt_id",
            "timefinish",
            "submitted_at",
        ]
        fields = [column for column in frame.columns if column not in common]
        frames.append(frame[common + fields])
    result = concat(frames, ignore_index=True)
    if context is not None:
        context = context.drop(columns=["fullname", "username", "email"])
        if (set(result.columns) & set(context.columns)) - {"userid"}:
            raise ValueError("Повторяющиеся столбцы попыток и других активностей")
        result = result.merge(context, on="userid", how="left", validate="many_to_one")
    return (
        result.sort_values(["timefinish", "attempt_id"], ascending=False, kind="stable")
        .reset_index(drop=True)
        .fillna("")
    )
