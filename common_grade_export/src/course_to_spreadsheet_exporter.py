import argparse
import csv
import logging
import logging.config
import subprocess
import sys
from json import load as json_load

from base_class import BaseGoogleSpreadsheetDataProcessor
from utils.arg_parser import parse_cmids

logging.config.fileConfig('./logging.conf')
logger = logging.getLogger(__name__)


class CourseToSpreadsheetExporter(BaseGoogleSpreadsheetDataProcessor):
    def __init__(self, table_id: str, sheet_id: str, google_cred: str, system_cred_path: str):
        super().__init__(table_id, sheet_id, google_cred)
        self.systems = {"moodle", "dis", "stepik", "wst"}
        self.system_cred = self.validate_system_credentials(self.load_system_creds(system_cred_path))
        self.results = [["subject", "table_link"]]
        self.google_cred_path = google_cred

    @staticmethod
    def load_system_creds(path: str) -> dict:
        with open(path, encoding="utf-8") as file:
            return json_load(file)

    def validate_system_credentials(self, system_cred: dict) -> dict:
        credentials = {key: value for key, value in system_cred.items() if key in self.systems and value}
        stepik = credentials.get("stepik")
        if stepik and (not isinstance(stepik, dict) or not all(stepik.get(k) for k in ("client_id", "client_secret"))):
            credentials.pop("stepik")
        if not credentials:
            raise ValueError("Нет учетных данных для поддерживаемых систем")
        return credentials

    def process(self) -> bool:
        control_data = self.get_control_data()

        if control_data:
            control_data = csv.DictReader(
                control_data,
                fieldnames=[
                    "subject",
                    "table_id",
                    "sheet_id",
                    "system",
                    "main_export_info",
                    "additional_export_info",
                ],
            )
            for export_line in control_data:
                subject = export_line.pop("subject")
                try:
                    logger.info(f">>>>> Экспорт для дисциплины {subject}")
                    is_ok = self.process_data(**export_line)
                    if not is_ok:
                        logger.error("Не выполнен экспорт дисциплины %s", subject)
                        self.set_errors_flag()
                    self.results.append(
                        [
                            subject,
                            f"https://docs.google.com/spreadsheets/d/{export_line['table_id']}/edit?gid={export_line['sheet_id']}",
                        ]
                        if is_ok
                        else [subject, "- (error)"]
                    )
                except Exception as e:
                    logger.error("Ошибка при экспорте дисциплины %s: %s", subject, e)
                    self.results.append([subject, "- (error)"])
                    self.set_errors_flag()
                finally:
                    logger.info(f">>>>> Конец экспорта для дисциплины {subject}")

            self.write_process_result()
            return self.check_errors()
        else:
            logger.error("Ошибка получения данных для экспорта")
            return False

    def process_data(self, system, **export_info) -> bool:
        """
        Обрабатывает одну строку данных - одиночная выгрузка

        Args: данные строки из таблицы
        """

        if system not in self.system_cred:
            raise ValueError(f"Для системы {system} нет валидных учетных данных")
        return self.run_export(system, **export_info)

    def run_export(self, system: str, **export_info) -> bool:
        """
        Запускает exporter-модуль с выгрузкой данных

        Return:
            bool: exporter run command returncode == 0
        """
        exporter_run_cmd = self.create_export_cmd(system, **export_info)
        result = subprocess.run(exporter_run_cmd, stdout=sys.stdout, stderr=subprocess.STDOUT)
        if result.returncode != 0:
            # Команду не логируем: её аргументы содержат токены.
            logger.error("Экспортер %s завершился с кодом %s", system, result.returncode)
        return result.returncode == 0

    def create_export_cmd(self, system: str, table_id: str, sheet_id: str, **export_info) -> list[str]:
        """
        Формирует полную команду запуска модуля экспортера
        """
        cmd = ["python3"]
        cmd.extend(self.get_extended_system_command(system, **export_info))
        cmd.extend(
            [
                "--table_id",
                table_id,
                "--sheet_id",
                sheet_id,
                "--google_token",
                self.google_cred_path,
            ]
        )
        return cmd

    def get_extended_system_command(
        self,
        system: str,
        main_export_info: str,
        additional_export_info: str | None = None,
    ) -> list[str]:
        """
        Формирует системо-зависимую часть команды
        """
        if system == "moodle":
            courses = parse_cmids(main_export_info or "")
            additional_export_info = (additional_export_info or "").strip()
            cmids = parse_cmids(additional_export_info) if additional_export_info else []
            if cmids and len(courses) != 1:
                raise ValueError("Для выгрузки активностей в строке должен быть указан один курс")
            return (
                [
                    "exporters/moodle_exporter.py",
                    "--moodle_token",
                    self.system_cred["moodle"],
                    "--url",
                    "https://e.moevm.pro",
                    "--csv_path",
                    "activities" if cmids else "grades",
                    "--options",
                    "github",
                ]
                + ["--course_id", ",".join(map(str, courses))]
                + (["--cmid", ",".join(map(str, cmids))] if cmids else [])
            )
        if system == "stepik":
            return [
                "exporters/stepik_exporter.py",
                "--client_id",
                self.system_cred["stepik"]["client_id"],
                "--client_secret",
                self.system_cred["stepik"]["client_secret"],
                "--url",
                "https://stepik.org:443/api",
                "--csv_path",
                "grades",
                "--course_id",
                main_export_info,
                "--class_id",
                additional_export_info,
            ]
        if system == "dis":
            return [
                "exporters/dis_exporter.py",
                "--checker_filter",
                main_export_info,
                "--checker_token",
                self.system_cred["dis"],
            ]
        if system == "wst":
            return [
                "exporters/wst_exporter.py",
                "--wst_filter",
                main_export_info,
                "--wst_token",
                self.system_cred["wst"],
            ]
        raise ValueError(f"Неподдерживаемая система: {system}")


def parse_args():
    parser = argparse.ArgumentParser(description="Download Admin Google Sheets with duplicate info")
    parser.add_argument("--table_id", required=True, help="Google Sheets table ID")
    parser.add_argument("--sheet_id", required=True, default=0, type=int, help="Sheet ID (default: 0)")
    parser.add_argument("--google_cred", required=True, help="Path to google credentials file")
    parser.add_argument(
        "--system_cred",
        required=True,
        help="Path to system (moodle/stepik/dis/wst) credentials file",
    )
    return parser.parse_args()


if __name__ == "__main__":
    args = parse_args()

    exporter = CourseToSpreadsheetExporter(
        table_id=args.table_id,
        sheet_id=args.sheet_id,
        google_cred=args.google_cred,
        system_cred_path=args.system_cred,
    )

    if not exporter.process():
        exit(1)
