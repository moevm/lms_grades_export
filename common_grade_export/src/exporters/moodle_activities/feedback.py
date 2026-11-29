from bs4 import BeautifulSoup
from exporters.moodle_activities.base import RESPONSE_COLUMNS, ActivityExporter
from pandas import DataFrame


class FeedbackExporter(ActivityExporter):
    page_size = 500

    @staticmethod
    def source_title(config):
        title = BeautifulSoup(config.get("name", "Обратная связь"), "html.parser").get_text(" ", strip=True)
        return title + (f" (id={config['cmid']})" if config.get("cmid") else "")

    @staticmethod
    def select_fields(items, config):
        items = [item for item in items if item["hasvalue"]]
        fields = config.get("fields")
        if fields is None:
            columns = {}
            source = FeedbackExporter.source_title(config)
            for item in items:
                name = (
                    item["label"]
                    or BeautifulSoup(item.get("name", ""), "html.parser").get_text(" ", strip=True)
                    or "поле"
                )
                columns[item["id"]] = f"{source} / {name}"
            return columns
        selected = {}
        for selector, column in fields.items():
            matches = [item for item in items if str(item["id"]) == selector or item["label"] == selector]
            if len(matches) != 1:
                raise ValueError(f"Feedback {config['id']}: поле {selector!r} не найдено или неоднозначно")
            item_id = matches[0]["id"]
            if item_id in selected:
                raise ValueError(f"Feedback {config['id']}: одно поле выбрано несколько раз")
            selected[item_id] = f"{FeedbackExporter.source_title(config)} / {column}"
        return selected

    def export(self, request, course_id, config, *, users=None):
        feedback_id = config["id"]
        forms = request("mod_feedback_get_feedbacks_by_courses", **{"courseids[0]": course_id})
        form = next(
            (form for form in forms["feedbacks"] if form["id"] == feedback_id and form["course"] == course_id), None
        )
        if form is None:
            raise ValueError(f"Feedback {feedback_id}: форма недоступна или не принадлежит курсу {course_id}")
        access = request("mod_feedback_get_feedback_access_information", feedbackid=feedback_id)
        if access["isanonymous"]:
            raise ValueError(f"Feedback {feedback_id}: нужна неанонимная форма для сопоставления по userid")
        if not access["canviewreports"]:
            raise ValueError(f"Feedback {feedback_id}: нет права mod/feedback:viewreports")
        items = request("mod_feedback_get_items", feedbackid=feedback_id)["items"]
        config = {**config, "name": config.get("name", form["name"])}
        columns = self.select_fields(items, config)
        if not columns:
            raise ValueError(f"Feedback {feedback_id}: нет полей для выгрузки")
        item_types = {item["id"]: item["typ"] for item in items}
        attempts = []
        seen = set()
        total = None
        page = 0
        while True:
            data = request(
                "mod_feedback_get_responses_analysis", feedbackid=feedback_id, page=page, perpage=self.page_size
            )
            if data["totalanonattempts"]:
                raise ValueError(f"Feedback {feedback_id}: есть анонимные ответы, сопоставление неполно")
            if total is None:
                total = data["totalattempts"]
            if data["totalattempts"] != total:
                raise ValueError(f"Feedback {feedback_id}: число ответов изменилось во время выгрузки")
            for attempt in data["attempts"]:
                if attempt["id"] in seen or attempt["userid"] <= 0:
                    raise ValueError(f"Feedback {feedback_id}: повторный или неидентифицированный ответ")
                seen.add(attempt["id"])
                attempts.append(attempt)
            if len(seen) == total:
                break
            if not data["attempts"] or len(seen) > total:
                raise ValueError(f"Feedback {feedback_id}: получен неполный список ответов")
            page += 1

        if set(columns.values()) & set(RESPONSE_COLUMNS):
            raise ValueError("Название поля совпадает со служебным столбцом ответа")
        rows = []
        for attempt in attempts:
            row = {key: attempt.get(key, "") for key in RESPONSE_COLUMNS}
            row["response_id"] = attempt["id"]
            row.update(dict.fromkeys(columns.values(), ""))
            for response in attempt["responses"]:
                item_id = response["id"]
                if item_id not in columns:
                    continue
                # Текст и ссылки сохраняем буквально; варианты выбора декодирует Moodle.
                value = response["rawval"]
                if item_types[item_id] not in {"textfield", "textarea", "numeric"}:
                    value = BeautifulSoup(response["printval"], "html.parser").get_text("\n", strip=True)
                row[columns[item_id]] = value
            rows.append(row)
        result = DataFrame(rows, columns=RESPONSE_COLUMNS + list(columns.values()))
        result.attrs["group_title"] = self.source_title(config)
        return result
