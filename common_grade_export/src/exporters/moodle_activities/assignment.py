from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

from bs4 import BeautifulSoup
from exporters.moodle_activities.base import RESPONSE_COLUMNS, ActivityExporter
from pandas import DataFrame, to_datetime


class AssignmentExporter(ActivityExporter):
    row_mode = "attempts"
    default_fields = {
        "attempt": "Номер попытки",
        "status": "Статус ответа",
        "gradingstatus": "Статус оценивания",
        "state": "Состояние",
        "modified": "Изменён (UTC)",
        "text": "Текст ответа",
    }
    submission_labels = {"draft": "Черновик", "reopened": "Открыто повторно", "new": "Ответ не сохранён"}
    grading_labels = {
        "notgraded": "Ожидает оценивания",
        "notmarked": "Ожидает оценивания",
        "grading": "На проверке",
        "inmarking": "На проверке",
        "graded": "Оценено",
        "markingcompleted": "Проверка завершена",
        "inreview": "На перепроверке",
        "readyforrelease": "Ожидает публикации оценки",
        "released": "Оценка опубликована",
    }

    @staticmethod
    def file_link(url):
        """Ссылка для браузера с Moodle-сессией; без токенов веб-сервиса."""
        parts = urlsplit(url)
        if parts.scheme not in {"http", "https"} or not parts.netloc or parts.username or parts.password:
            raise ValueError("Задание вернуло некорректную ссылку на файл")
        path = parts.path.replace("/webservice/pluginfile.php", "/pluginfile.php", 1)
        if not path.endswith("/pluginfile.php") and "/pluginfile.php/" not in path:
            raise ValueError("Ожидалась ссылка на файл Moodle pluginfile.php")
        query = [
            (key, value)
            for key, value in parse_qsl(parts.query)
            if key.lower() not in {"token", "wstoken", "forcedownload"}
        ]
        return urlunsplit((parts.scheme, parts.netloc, path, urlencode(query + [("forcedownload", "1")]), ""))

    @classmethod
    def content(cls, submission):
        texts, files = [], {}
        for plugin in submission.get("plugins", []):
            if plugin["type"] == "onlinetext":
                for field in plugin.get("editorfields", []):
                    text = field.get("text", "")
                    if field.get("format") == 1:
                        soup = BeautifulSoup(text, "html.parser")
                        for link in soup.find_all("a", href=True):
                            label, href = link.get_text(" ", strip=True), link["href"]
                            link.replace_with(label if label == href else f"{label} ({href})")
                        text = soup.get_text("\n", strip=True)
                    texts.append(text)
            if plugin["type"] == "file":
                for area in plugin.get("fileareas", []):
                    for file in area.get("files", []):
                        url = cls.file_link(file["fileurl"])
                        files[url] = file.get("filename", "")
        return "\n".join(texts), sorted((name, url) for url, name in files.items())

    @staticmethod
    def grading_status(grade):
        value = grade.get("grade")
        return "graded" if value is not None and float(value) != -1 else "notgraded"

    def get_attempts(self, request, assignment_id, current):
        """Список ответов содержит только актуальную попытку; историю читаем отдельно."""
        history = request("mod_assign_get_submission_status", assignid=assignment_id, userid=current["userid"])
        last = history.get("lastattempt", {})
        submission = last.get("submission", current)
        if submission["id"] != current["id"]:
            raise ValueError("Попытка задания изменилась во время выгрузки")
        if current["attemptnumber"] > 0 and "previousattempts" not in history:
            raise ValueError("Moodle не вернул историю предыдущих попыток задания")
        attempts = [(submission, last.get("gradingstatus", current.get("gradingstatus", "notgraded")))]
        attempts.extend(
            (old["submission"], self.grading_status(old.get("grade") or {}))
            for old in history.get("previousattempts", [])
            if old.get("submission")
        )
        return attempts

    def export(self, request, course_id, config, *, users=None):
        data = request("mod_assign_get_assignments", **{"courseids[0]": course_id})
        assignment = next(
            (
                item
                for course in data["courses"]
                if course["id"] == course_id
                for item in course["assignments"]
                if item["id"] == config["id"]
            ),
            None,
        )
        if assignment is None:
            raise ValueError("Задание недоступно или не принадлежит указанному курсу")
        if assignment.get("teamsubmission"):
            raise ValueError("Для группового задания требуется обработчик сопоставления участников группы")
        title = BeautifulSoup(config.get("name", assignment["name"]), "html.parser").get_text(" ", strip=True)
        if config.get("cmid"):
            title += f" (id={config['cmid']})"
        fields = config.get("fields", self.default_fields)
        if set(fields) - set(self.default_fields):
            raise ValueError("Неизвестные поля задания")
        columns = {key: f"{title} / {label}" for key, label in fields.items()}
        if users is None:
            users = request("core_enrol_get_enrolled_users", courseid=course_id)
        names = {user["id"]: user.get("fullname", "") for user in users}
        result = request("mod_assign_get_submissions", **{"assignmentids[0]": config["id"]})
        latest = next(
            (item["submissions"] for item in result["assignments"] if item["assignmentid"] == config["id"]), None
        )
        if latest is None:
            raise ValueError("Moodle не вернул запрошенное задание")
        rows, seen, seen_users = [], set(), set()
        file_count = 1
        for current in latest:
            user_id = current["userid"]
            if user_id <= 0 or current.get("groupid") or user_id in seen_users:
                raise ValueError("Задание вернуло групповой или повторный ответ пользователя")
            seen_users.add(user_id)
            for submission, grading in self.get_attempts(request, config["id"], current):
                if submission["id"] in seen or submission["userid"] != user_id:
                    raise ValueError("Задание вернуло повторную попытку или ответ другого пользователя")
                seen.add(submission["id"])
                text, files = self.content(submission)
                status = submission["status"]
                if status == "new" and not text and not files:
                    continue
                modified = submission["timemodified"]
                if status == "submitted":
                    state = self.grading_labels.get(grading, grading)
                else:
                    state = self.submission_labels.get(status, status)
                values = {
                    "attempt": submission["attemptnumber"] + 1,
                    "status": status,
                    "gradingstatus": grading,
                    "state": state,
                    "text": text,
                    "modified": to_datetime(modified, unit="s", utc=True).strftime("%Y-%m-%dT%H:%M:%SZ")
                    if modified
                    else "",
                }
                row = {
                    "response_id": submission["id"],
                    "userid": user_id,
                    "fullname": names.get(user_id, ""),
                    "timemodified": modified if status == "submitted" else 0,
                    **{column: values[key] for key, column in columns.items()},
                }
                file_count = max(file_count, len(files))
                for number, (name, url) in enumerate(files, 1):
                    row[f"{title} / Файл {number} / Имя"] = name
                    row[f"{title} / Файл {number} / Ссылка"] = url
                rows.append(row)
        file_columns = [
            f"{title} / Файл {number} / {label}" for number in range(1, file_count + 1) for label in ("Имя", "Ссылка")
        ]
        if len(set(columns.values())) != len(columns) or set(columns.values()) & set(file_columns):
            raise ValueError("Повторяющиеся столбцы задания")
        table = DataFrame(rows, columns=RESPONSE_COLUMNS + list(columns.values()) + file_columns).fillna("")
        table = table.sort_values(["timemodified", "response_id"], ascending=False, kind="stable").reset_index(
            drop=True
        )
        table.attrs["group_title"] = title
        return table
