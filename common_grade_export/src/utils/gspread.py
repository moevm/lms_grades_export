import csv
import os

import pandas as pd
import pygsheets
from pygsheets.exceptions import RangeNotFound

CSV_DELIMITER = os.getenv("CSV_DELIMITER", ";")


def add_csv_to_table(csv_filepath, workbook, sheet_name="export", delimiter=CSV_DELIMITER):
    # delete existing sheet to rewrite
    if sheet_name in workbook.sheetnames:
        # workbook.remove(workbook[sheet_name])
        ws = workbook[sheet_name]
        ws.insert_rows(idx=0, amount=0)  # clear sheet instead removing, that can break formulas
    else:
        ws = workbook.create_sheet(sheet_name)

    with open(csv_filepath, encoding="utf-8") as f:
        reader = csv.reader(f, delimiter=delimiter)
        for row in reader:
            ws.append(row)


def write_data_to_table(df_data, google_token, table_id, sheet_name=None, sheet_id=None, number_columns=None):
    if not google_token or not table_id or (sheet_id is None and not sheet_name):
        raise ValueError("Необходимы учетные данные Google, ID таблицы и ID или название листа")
    gc = pygsheets.authorize(service_file=google_token)
    sh = gc.open_by_key(table_id)

    if sheet_id is not None:
        wk_content = sh.worksheet("id", sheet_id)
    else:
        try:
            wk_content = sh.worksheet_by_title(sheet_name)
        except pygsheets.WorksheetNotFound:
            wk_content = sh.add_worksheet(sheet_name)

    update_export_range(wk_content, df_data, number_columns=number_columns)


def update_export_range(worksheet, data, number_columns=None):
    """Обновить выгрузку от A1, удаляя хвост только ранее зарегистрированного диапазона."""
    if data.shape[1] == 0:
        raise ValueError("Таблица выгрузки должна содержать столбцы")
    name = f"lms_export_{worksheet.id}"
    end = (len(data) + 1, len(data.columns))
    try:
        owned = worksheet.get_named_range(name)
    except RangeNotFound:
        owned = None
    previous = owned.end_addr if owned else end
    if owned and owned.start_addr != (1, 1):
        raise ValueError(f"Диапазон {name} должен начинаться с A1")
    bounds = (max(end[0], previous[0]), max(end[1], previous[1]))
    if owned and bounds != previous:
        # Не расширять выгрузку поверх ручных значений и формул.
        existing_end = (min(worksheet.rows, bounds[0]), min(worksheet.cols, bounds[1]))
        values = worksheet.get_values((1, 1), existing_end, value_render=pygsheets.ValueRenderOption.FORMULA)
        if any(
            value != "" and (r >= previous[0] or c >= previous[1])
            for r, row in enumerate(values)
            for c, value in enumerate(row)
        ):
            raise ValueError(f"Расширение {name} затронет данные вне диапазона выгрузки")
    if bounds[0] > worksheet.rows or bounds[1] > worksheet.cols:
        worksheet.resize(rows=max(worksheet.rows, bounds[0]), cols=max(worksheet.cols, bounds[1]))
    # Регистрируем границы до записи: повторный запуск уберёт хвост и после сбоя.
    if owned:
        owned.end_addr = bounds
    else:
        worksheet.create_named_range(name, start=(1, 1), end=bounds, returnas="json")
        owned = worksheet.get_named_range(name)
    padded = data.reset_index(drop=True).copy()
    padded.columns = range(len(data.columns))
    padded = padded.reindex(index=range(bounds[0] - 1), columns=range(bounds[1]))
    padded.columns = list(data.columns) + [""] * (bounds[1] - len(data.columns))
    # set_dataframe превращает числа в строки; USER_ENTERED затем зависит от локали.
    values = [list(padded.columns)] + padded.astype(object).where(pd.notna(padded), "").values.tolist()
    worksheet.update_values(crange="A1", values=values, parse=False)
    if number_columns and len(data):
        ranges = [
            f"{pygsheets.Address((2, index)).label}:{pygsheets.Address((len(data) + 1, index)).label}"
            for index, column in enumerate(data.columns, 1)
            if column in number_columns
        ]
        if ranges:
            worksheet.apply_format(
                ranges,
                {"numberFormat": {"type": "NUMBER", "pattern": "0.###############"}},
                fields="userEnteredFormat.numberFormat",
            )
    owned.end_addr = end


def add_csv_to_table_dis(csv_filepath, workbook, sheet_name="export", delimiter=CSV_DELIMITER):
    # clear sheet instead removing, that can break formulas
    if sheet_name in workbook.sheetnames:
        # workbook.remove(workbook[sheet_name])
        ws = workbook[sheet_name]
        ws.insert_rows(idx=0, amount=0)
    else:
        ws = workbook.create_sheet(sheet_name)

    with open(csv_filepath, encoding="utf-8") as f:
        reader = csv.reader(f, delimiter=delimiter)
        for row in reader:
            ws.append(row)


def write_data_to_table_stepik(csv_path, google_token, table_id, sheet_name=None, sheet_id=None):
    if google_token and (sheet_id or sheet_name) and table_id:
        gc = pygsheets.authorize(service_file=google_token)
        sh = gc.open_by_key(table_id)

    if sheet_id:
        wk_content = sh.worksheet("id", sheet_id)
    else:
        try:
            sh.worksheets("title", sheet_name)
        except Exception:
            sh.add_worksheet(sheet_name)

        wk_content = sh.worksheet_by_title(sheet_name)

    if csv_path:
        df = pd.read_csv(csv_path)
        df.fillna(0, inplace=True)
        content = pd.DataFrame(df.to_dict("records"))

    wk_content.set_dataframe(content, "A1", copy_head=True)
