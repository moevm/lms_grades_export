from decimal import Decimal, InvalidOperation

from bs4 import BeautifulSoup
from exporters.moodle_activities.base import RESPONSE_COLUMNS, ActivityExporter
from pandas import DataFrame, to_datetime


class QuizExporter(ActivityExporter):
    row_mode = "attempts"
    default_fields = {
        "attempt": "Номер попытки",
        "state": "Состояние",
        "timestart": "Начало (UTC)",
        "duration": "Продолжительность, с",
        "sumgrades": "Баллы",
        "maxmarks": "Максимум баллов",
        "grade": "Оценка",
        "maxgrade": "Максимальная оценка",
    }

    @staticmethod
    def question_mark(value):
        if value is None or value in ("", "-"):
            return ""
        try:
            mark = Decimal(str(value).replace(",", ".").replace(" ", "").replace("\u00a0", "").replace("\u202f", ""))
        except InvalidOperation:
            raise ValueError("Quiz вернул некорректный числовой балл вопроса") from None
        if not mark.is_finite():
            raise ValueError("Quiz вернул неконечный балл вопроса")
        return float(mark)

    def question_scores(self, request, attempt):
        review = request("mod_quiz_get_attempt_review", attemptid=attempt["id"], page=-1)
        reviewed = review["attempt"]
        if any(reviewed[key] != attempt[key] for key in ("id", "userid", "quiz")):
            raise ValueError("Quiz вернул вопросы другой попытки")
        scores = {}
        slots = set()
        for question in review["questions"]:
            if question.get("type") == "description":
                continue
            slot = question["slot"]
            if type(slot) is not int or slot <= 0 or slot in slots:
                raise ValueError("Quiz вернул некорректную или повторную позицию вопроса")
            slots.add(slot)
            scores[(slot, "Баллы")] = self.question_mark(question.get("mark"))
            scores[(slot, "Максимум баллов")] = self.question_mark(question.get("maxmark"))
        return scores

    def export(self, request, course_id, config, *, users=None):
        quizzes = request("mod_quiz_get_quizzes_by_courses", **{"courseids[0]": course_id})["quizzes"]
        quiz = next((quiz for quiz in quizzes if quiz["id"] == config["id"] and quiz["course"] == course_id), None)
        if quiz is None:
            raise ValueError(f"Quiz {config['id']}: тест недоступен или не принадлежит курсу {course_id}")
        access = request("mod_quiz_get_quiz_access_information", quizid=config["id"])
        if not access["canviewreports"]:
            raise ValueError(f"Quiz {config['id']}: нет права mod/quiz:viewreports")
        fields = config.get("fields", self.default_fields)
        if set(fields) - set(self.default_fields):
            raise ValueError("Неизвестные поля статистики Quiz")
        title = BeautifulSoup(config.get("name", quiz["name"]), "html.parser").get_text(" ", strip=True)
        if config.get("cmid"):
            title += f" (id={config['cmid']})"
        columns = {key: f"{title} / {label}" for key, label in fields.items()}
        if users is None:
            users = request("core_enrol_get_enrolled_users", courseid=course_id)
        rows = []
        seen = set()
        question_columns = set()
        for user in users:
            attempts = request(
                "mod_quiz_get_user_quiz_attempts",
                quizid=config["id"],
                userid=user["id"],
                status="all",
                includepreviews=0,
            )["attempts"]
            for attempt in attempts:
                if attempt.get("preview"):
                    continue
                if attempt["id"] in seen or attempt["userid"] != user["id"] or attempt["quiz"] != config["id"]:
                    raise ValueError("Quiz вернул повторную попытку или попытку другого пользователя/теста")
                seen.add(attempt["id"])
                start, finish = attempt["timestart"], attempt["timefinish"]
                marks = attempt.get("sumgrades")
                maximum = quiz.get("sumgrades")
                fraction = marks / maximum if marks is not None and maximum and attempt["state"] == "finished" else None
                values = {
                    "attempt": attempt["attempt"],
                    "state": attempt["state"],
                    "timestart": to_datetime(start, unit="s", utc=True).strftime("%Y-%m-%dT%H:%M:%SZ") if start else "",
                    "duration": max(0, finish - start) if finish and start else "",
                    "sumgrades": marks if marks is not None else "",
                    "maxmarks": maximum if maximum is not None else "",
                    "grade": fraction * quiz["grade"] if fraction is not None else "",
                    "maxgrade": quiz.get("grade", ""),
                }
                scores = self.question_scores(request, attempt)
                question_columns.update(scores)
                rows.append(
                    {
                        "response_id": attempt["id"],
                        "userid": user["id"],
                        "fullname": user.get("fullname", ""),
                        "timemodified": finish,
                        **{column: values[key] for key, column in columns.items()},
                        **{f"{title} / Вопрос {slot} / {label}": value for (slot, label), value in scores.items()},
                    }
                )
        question_headers = [f"{title} / Вопрос {slot} / {label}" for slot, label in sorted(question_columns)]
        if set(columns.values()) & set(question_headers):
            raise ValueError("Название статистики совпадает со столбцом баллов вопроса")
        result = DataFrame(rows, columns=RESPONSE_COLUMNS + list(columns.values()) + question_headers).fillna("")
        result = result.sort_values(["timemodified", "response_id"], ascending=False, kind="stable").reset_index(
            drop=True
        )
        result.attrs["group_title"] = title
        return result
