from abc import ABC, abstractmethod
from collections.abc import Callable

from pandas import DataFrame

RESPONSE_COLUMNS = ["response_id", "userid", "fullname", "timemodified"]


class ActivityExporter(ABC):
    """Одна строка на отправленный ответ; response_id уникален внутри активности."""

    row_mode = "users"

    @abstractmethod
    def export(self, request: Callable, course_id: int, config: dict, *, users: list[dict] | None = None) -> DataFrame:
        """request проверяет API; attrs['group_title'] задаёт название группы столбцов и времени."""
        raise NotImplementedError
