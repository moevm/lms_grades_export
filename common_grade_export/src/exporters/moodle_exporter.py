#!/usr/bin/python3
import datetime
from decimal import Decimal, InvalidOperation
from functools import partial

import requests
from bs4 import BeautifulSoup
from exporters.moodle_activities import build_activity_table, resolve_activities
from pandas import DataFrame, notna
from utils.arg_parser import arg_parser_moodle
from utils.gspread import write_data_to_table


class Main:
    args = None

    @staticmethod
    def grade_value(item, percentages=False):
        """Сохранить точность отображения Moodle, передавая оценку числом."""
        grade = item.get("graderaw")
        if grade is None:
            return 0.0 if item["itemtype"] == "course" else "-"
        if not percentages and item.get("gradeformatted") is None:
            return grade
        formatted = item.get("percentageformatted", "-") if percentages else item["gradeformatted"]
        text = BeautifulSoup(str(formatted), "html.parser").get_text(" ", strip=True)
        try:
            value = Decimal(
                text.replace("%", "").replace(",", ".").replace("\xa0", "").replace("\u202f", "").replace(" ", "")
            )
        except InvalidOperation:
            return "-"
        return float(value) if value.is_finite() else "-"

    @classmethod
    def build_table(cls, users, usergrades, percentages=False, options=None):
        """Собрать строки по userid; категории оценок не являются работами."""
        users_by_id = {user["id"]: user for user in users}
        rows = []
        for person in usergrades:
            user = users_by_id.get(person["userid"], {})
            row = {
                "fullname": person["userfullname"],
                "username": user.get("username", "-"),
                "email": user.get("email", "-"),
            }
            if options and "github" in options:
                fields = user.get("customfields") or []
                row["github"] = fields[0].get("value", "-") if fields else "-"
            row["last_access"] = datetime.datetime.fromtimestamp(user.get("lastcourseaccess", 0)).strftime(
                "%Y-%m-%d %H:%M:%S"
            )
            for item in person["gradeitems"]:
                if item["itemtype"] == "category":
                    continue
                name = "total" if item["itemtype"] == "course" else item["itemname"]
                if item.get("cmid"):
                    name += f" (id={item['cmid']})"
                if name in row:
                    raise ValueError(f"Неоднозначное название столбца Moodle: {name}")
                value = cls.grade_value(item, percentages)
                row[name] = value
            rows.append(row)
        return DataFrame(rows)

    @classmethod
    def download_table(cls, session, course_id):
        users = cls.request(session, "core_enrol_get_enrolled_users", courseid=course_id)
        configs = getattr(cls.args, "activity_config", [])
        if configs:
            activities = [config for config in configs if config.get("course_id", int(course_id)) == int(course_id)]
            if not activities:
                raise ValueError(f"Для курса {course_id} не выбраны активности")
            return build_activity_table(users, partial(cls.request, session), int(course_id), activities)
        grades = cls.request(session, "gradereport_user_get_grade_items", courseid=course_id)
        if grades.get("warnings"):
            raise SystemExit(f"Moodle course {course_id}: API вернул предупреждения; выгрузка отменена")
        return cls.build_table(users, grades["usergrades"], cls.args.percentages, cls.args.options)

    @staticmethod
    def destination(values, course_index):
        """Один параметр применяется ко всем курсам; список — по порядку курсов."""
        if not values:
            return None
        if len(values) == 1:
            return values[0]
        if course_index >= len(values):
            raise ValueError("Число параметров назначения не соответствует числу курсов")
        return values[course_index]

    @classmethod
    def validate_destinations(cls):
        if not cls.args.google_token or not cls.args.table_id:
            return
        for values in (cls.args.table_id, cls.args.sheet_id, cls.args.sheet_name):
            if values and len(values) not in (1, len(cls.args.course_id)):
                raise ValueError("Параметр назначения должен быть один или по одному на каждый курс")
        targets = set()
        for index, course_id in enumerate(cls.args.course_id):
            sheet_id = cls.destination(cls.args.sheet_id, index)
            sheet = (
                sheet_id
                if sheet_id is not None
                else cls.destination(cls.args.sheet_name, index) or cls.default_sheet_name(course_id)
            )
            target = (cls.destination(cls.args.table_id, index), sheet)
            if target in targets:
                raise ValueError("Несколько курсов направлены в один лист Google Sheets")
            targets.add(target)

    @classmethod
    def save_table(cls, df, course_id, course_index):
        csv_path = f"{cls.args.csv_path}_{course_id}.csv"
        # Локализация нужна только CSV; в Google Sheets передаём настоящие числа.
        csv_data = df.map(
            lambda value: (
                format(Decimal(str(value)), "f").replace(".", ",")
                if isinstance(value, float) and notna(value)
                else value
            )
        )
        csv_data.to_csv(
            csv_path, sep=";", decimal=",", encoding="UTF-8", index=not bool(getattr(cls.args, "activity_config", []))
        )
        if cls.args.google_token and cls.args.table_id:
            sheet_id = cls.destination(cls.args.sheet_id, course_index)
            sheet_name = None if sheet_id is not None else cls.destination(cls.args.sheet_name, course_index)
            write_data_to_table(
                df,
                cls.args.google_token,
                cls.destination(cls.args.table_id, course_index),
                sheet_id=sheet_id,
                sheet_name=sheet_name or cls.default_sheet_name(course_id),
                number_columns=None
                if getattr(cls.args, "activity_config", [])
                else [
                    column
                    for column in df.columns
                    if column not in {"fullname", "username", "email", "github", "last_access"}
                ],
            )
        if cls.args.yandex_token and cls.args.yandex_path:
            from utils.yandex_disk import write_sheet_to_file

            write_sheet_to_file(cls.args.yandex_token, cls.args.yandex_path, csv_path, sheet_name="Онлайн-курс")

    @classmethod
    def request(cls, session, function, **params):
        """Вызвать Moodle REST API, не раскрывая токен в сообщениях об ошибках."""
        try:
            response = session.get(
                f"{cls.args.url.rstrip('/')}/webservice/rest/server.php",
                params={
                    "wstoken": cls.args.moodle_token,
                    "wsfunction": function,
                    "moodlewsrestformat": "json",
                    "moodlewssettinglang": "ru",
                    **params,
                },
                # Большой журнал Moodle может формироваться дольше минуты.
                timeout=(10, None if function == "gradereport_user_get_grade_items" else 60),
            )
        except requests.RequestException as error:
            raise SystemExit(f"Moodle {function}: {type(error).__name__}") from None
        if response.status_code != 200:
            raise SystemExit(f"Moodle {function}: HTTP {response.status_code}")
        try:
            data = response.json()
        except ValueError:
            raise SystemExit(f"Moodle {function}: некорректный JSON") from None
        if isinstance(data, dict) and ("exception" in data or "errorcode" in data or "message" in data):
            raise SystemExit(f"Moodle {function}: {data.get('errorcode', 'API error')}")
        if isinstance(data, dict) and data.get("warnings"):
            raise SystemExit(f"Moodle {function}: API вернул предупреждения; выгрузка отменена")
        return data

    @classmethod
    def default_sheet_name(cls, course_id):
        prefix = "activities" if getattr(cls.args, "activity_config", []) else "course"
        return f"{prefix} {course_id}"

    @classmethod
    def main(cls):
        cls.args = arg_parser_moodle()
        with requests.Session() as session:
            cls.args.activity_config = resolve_activities(
                partial(cls.request, session), getattr(cls.args, "activity_config", []), cls.args.course_id
            )
            if not cls.args.course_id:
                if any("course_id" not in config for config in cls.args.activity_config):
                    raise ValueError("Укажите course_id для активности либо передайте cmid")
                cls.args.course_id = list(
                    dict.fromkeys(str(config["course_id"]) for config in cls.args.activity_config)
                )
            cls.validate_destinations()
            for index, course_id in enumerate(cls.args.course_id):
                table = cls.download_table(session, course_id)
                if table.empty and not cls.args.activity_config:
                    print(f"No students in course {course_id}, skipping")
                    continue
                cls.save_table(table, course_id, index)
                print(f"End exporting for course_id={course_id}")


if __name__ == "__main__":
    Main.main()
