#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
Генерация этикеток со штрих-кодами из «Ведомости остатков ОС, НМА, НПА» (1С).

Что делает скрипт:
  1. Читает один или несколько .xlsx-файлов выгрузки из 1С.
  2. Находит для каждого файла строку заголовка и колонки
     «Инвентарный номер» и «Основное средство» (наименование).
     Положение колонок в разных выгрузках отличается — они ищутся по названию.
  3. Для каждой позиции строит штрих-код Code128 по инвентарному номеру.
  4. Собирает этикетку 58×30 мм (размер из шаблона BarTender / принтер TSC TE200):
        ┌───────────────────────────────┐
        │ [ЛОГО]  Наименование позиции   │
        │         (перенос по словам)    │
        │   ▐█▌▐▐█▌ ▐█ ▐▐█▌ ▐█▌ штрих-код │
        │        1013400000XXXX          │
        └───────────────────────────────┘
     Лого — в левом верхнем углу.
  5. Сохраняет:
        out/labels/<инв_номер>.png   — по одной этикетке на позицию
        out/labels.pdf               — все этикетки одним файлом на печать
        out/inventory.csv            — список инв. номер + наименование
                                        (можно использовать как источник данных
                                         в BarTender)

Использование:
    python generate_barcodes.py "Ведомость*.xlsx" --logo logo.png
    python generate_barcodes.py file1.xlsx file2.xlsx --out ./out --dpi 300

Зависимости: openpyxl, python-barcode, Pillow  (см. requirements.txt)
"""
from __future__ import annotations

import argparse
import csv
import glob
import os
import re
import sys
import textwrap

import openpyxl
from barcode import Code128
from barcode.writer import ImageWriter
from PIL import Image, ImageDraw, ImageFont

# --- параметры этикетки по умолчанию (из шаблона BarTender 58x30) ------------
LABEL_W_MM = 58.0
LABEL_H_MM = 30.0

# --- названия колонок в выгрузке 1С -----------------------------------------
COL_INV_NAMES = ("инвентарный номер",)
COL_NAME_NAMES = ("основное средство",)

# --- шрифты (DejaVu поддерживает кириллицу) ---------------------------------
FONT_CANDIDATES_BOLD = (
    "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf",
    "/usr/share/fonts/truetype/liberation/LiberationSans-Bold.ttf",
    "C:/Windows/Fonts/arialbd.ttf",
)
FONT_CANDIDATES_REGULAR = (
    "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf",
    "/usr/share/fonts/truetype/liberation/LiberationSans-Regular.ttf",
    "C:/Windows/Fonts/arial.ttf",
)

# Транслитерация кириллицы в латиницу — только для кодирования в Code128
# (Code128 не умеет кодировать кириллицу). В подписи под кодом и в CSV
# всегда остаётся исходный инвентарный номер.
CYR2LAT = {
    "А": "A", "Б": "B", "В": "V", "Г": "G", "Д": "D", "Е": "E", "Ё": "E",
    "Ж": "ZH", "З": "Z", "И": "I", "Й": "Y", "К": "K", "Л": "L", "М": "M",
    "Н": "N", "О": "O", "П": "P", "Р": "R", "С": "S", "Т": "T", "У": "U",
    "Ф": "F", "Х": "H", "Ц": "TS", "Ч": "CH", "Ш": "SH", "Щ": "SCH",
    "Ъ": "", "Ы": "Y", "Ь": "", "Э": "E", "Ю": "YU", "Я": "YA",
}
# нижний регистр — из верхнего
CYR2LAT.update({k.lower(): v.lower() for k, v in CYR2LAT.items() if k})


def find_font(candidates):
    for path in candidates:
        if os.path.exists(path):
            return path
    return None


FONT_BOLD_PATH = find_font(FONT_CANDIDATES_BOLD)
FONT_REG_PATH = find_font(FONT_CANDIDATES_REGULAR)


def load_font(bold: bool, size: int) -> ImageFont.FreeTypeFont:
    path = FONT_BOLD_PATH if bold else FONT_REG_PATH
    if path:
        return ImageFont.truetype(path, size)
    return ImageFont.load_default()


def transliterate_for_code(value: str) -> str:
    """Готовит инв. номер к кодированию в Code128.

    Кириллица заменяется латиницей, затем остаются только ASCII-символы
    (Code128 кодирует любой печатный ASCII 32..126) — это гарантирует,
    что штрих-код построится для любого номера. Исходный номер при этом
    остаётся в подписи под кодом и в CSV без изменений.
    """
    translit = "".join(CYR2LAT.get(ch, ch) for ch in value)
    return "".join(ch for ch in translit if 32 <= ord(ch) <= 126)


# ----------------------------------------------------------------------------
# 1. Чтение выгрузки 1С
# ----------------------------------------------------------------------------
def norm(s) -> str:
    return re.sub(r"\s+", " ", str(s)).strip().lower() if s is not None else ""


def find_columns(ws):
    """Ищет строку заголовка и возвращает (row_idx, col_inv, col_name)."""
    for row in ws.iter_rows(min_row=1, max_row=min(ws.max_row, 30)):
        headers = {norm(c.value): c.column for c in row if c.value is not None}
        col_inv = next((headers[h] for h in headers
                        if any(h == n for n in COL_INV_NAMES)), None)
        col_name = next((headers[h] for h in headers
                         if any(h == n for n in COL_NAME_NAMES)), None)
        if col_inv and col_name:
            return row[0].row, col_inv, col_name
    return None, None, None


def extract_items(path):
    """Возвращает список (inv_number, name) из одного .xlsx."""
    wb = openpyxl.load_workbook(path, data_only=True)
    items = []
    for ws in wb.worksheets:
        header_row, col_inv, col_name = find_columns(ws)
        if not header_row:
            continue
        for row in ws.iter_rows(min_row=header_row + 1):
            inv = row[col_inv - 1].value
            name = row[col_name - 1].value
            if inv is None or name is None:
                continue
            inv = str(inv).strip()
            name = str(name).strip()
            # инв. номер — непустая строка без пробелов внутри (итоговые строки
            # и подзаголовки таких значений в колонке инв. номера не содержат)
            if not inv or not name or " " in inv:
                continue
            items.append((inv, name))
    return items


# ----------------------------------------------------------------------------
# 2. Построение штрих-кода
# ----------------------------------------------------------------------------
def make_barcode_image(inv: str, dpi: int, module_height_mm: float = 8.0) -> Image.Image:
    """Возвращает PIL.Image со штрих-кодом Code128 без текста."""
    code_value = inv
    try:
        Code128(code_value)
    except Exception:
        code_value = transliterate_for_code(inv)
    writer = ImageWriter()
    bc = Code128(code_value, writer=writer)
    opts = {
        "write_text": False,
        "module_height": module_height_mm,
        "quiet_zone": 1.0,
        "dpi": dpi,
        "background": "white",
        "foreground": "black",
    }
    return bc.render(writer_options=opts).convert("RGB")


# ----------------------------------------------------------------------------
# 3. Сборка этикетки
# ----------------------------------------------------------------------------
def wrap_text(draw, text, font, max_width, max_lines):
    """Перенос текста по словам под заданную ширину."""
    words = text.split()
    lines, cur = [], ""
    for w in words:
        trial = (cur + " " + w).strip()
        if draw.textlength(trial, font=font) <= max_width or not cur:
            cur = trial
        else:
            lines.append(cur)
            cur = w
        if len(lines) == max_lines:
            break
    if cur and len(lines) < max_lines:
        lines.append(cur)
    # если не всё влезло — обрезаем последнюю строку с многоточием
    if len(lines) == max_lines:
        last = lines[-1]
        while last and draw.textlength(last + "…", font=font) > max_width:
            last = last[:-1]
        remaining = text
        used = " ".join(lines[:-1] + [last])
        if len(used) < len(text):
            lines[-1] = last + "…"
    return lines


def build_label(inv, name, logo_img, dpi, w_mm, h_mm):
    W = round(w_mm / 25.4 * dpi)
    H = round(h_mm / 25.4 * dpi)
    label = Image.new("RGB", (W, H), "white")
    draw = ImageDraw.Draw(label)

    margin = round(W * 0.02)
    top_zone_h = round(H * 0.40)

    # --- ЛОГО в левом верхнем углу -----------------------------------------
    logo_w = 0
    if logo_img is not None:
        max_logo_h = top_zone_h - 2 * margin
        max_logo_w = round(W * 0.30)
        lw, lh = logo_img.size
        scale = min(max_logo_w / lw, max_logo_h / lh)
        new_size = (max(1, round(lw * scale)), max(1, round(lh * scale)))
        logo_resized = logo_img.resize(new_size, Image.LANCZOS)
        ly = margin
        label.paste(logo_resized, (margin, ly),
                    logo_resized if logo_resized.mode == "RGBA" else None)
        logo_w = new_size[0]

    # --- НАИМЕНОВАНИЕ (справа от лого) -------------------------------------
    name_x = margin + logo_w + (margin if logo_w else 0)
    name_w = W - name_x - margin
    fsize = max(12, round(H * 0.085))
    name_font = load_font(bold=True, size=fsize)
    lines = wrap_text(draw, name, name_font, name_w, max_lines=3)
    line_h = (name_font.getbbox("Ад")[3] - name_font.getbbox("Ад")[1]) + 2
    ty = margin
    for ln in lines:
        draw.text((name_x, ty), ln, fill="black", font=name_font)
        ty += line_h

    # --- ШТРИХ-КОД ----------------------------------------------------------
    num_font = load_font(bold=True, size=max(14, round(H * 0.10)))
    num_h = num_font.getbbox("0")[3] - num_font.getbbox("0")[1]
    bc_area_top = top_zone_h
    bc_area_h = H - bc_area_top - num_h - 3 * margin
    bc_area_w = W - 2 * margin

    bc_img = make_barcode_image(inv, dpi=dpi)
    bw, bh = bc_img.size
    scale = min(bc_area_w / bw, bc_area_h / bh)
    bc_img = bc_img.resize((max(1, round(bw * scale)), max(1, round(bh * scale))),
                           Image.NEAREST)
    bx = (W - bc_img.size[0]) // 2
    by = bc_area_top + margin
    label.paste(bc_img, (bx, by))

    # --- Инвентарный номер под штрих-кодом ---------------------------------
    tw = draw.textlength(inv, font=num_font)
    draw.text(((W - tw) / 2, by + bc_img.size[1] + margin // 2),
              inv, fill="black", font=num_font)

    return label


# ----------------------------------------------------------------------------
# main
# ----------------------------------------------------------------------------
def sanitize_filename(name: str) -> str:
    return re.sub(r'[<>:"/\\|?*\s]+', "_", name).strip("_") or "label"


def main():
    ap = argparse.ArgumentParser(
        description="Генерация штрих-кодов из ведомости остатков 1С")
    ap.add_argument("inputs", nargs="+",
                    help="xlsx-файлы или маски (напр. 'Ведомость*.xlsx')")
    ap.add_argument("--logo", default="logo.png",
                    help="путь к файлу логотипа (png/jpg). По умолчанию logo.png")
    ap.add_argument("--out", default="out", help="папка для результатов")
    ap.add_argument("--dpi", type=int, default=300, help="разрешение печати")
    ap.add_argument("--width-mm", type=float, default=LABEL_W_MM,
                    help="ширина этикетки, мм")
    ap.add_argument("--height-mm", type=float, default=LABEL_H_MM,
                    help="высота этикетки, мм")
    args = ap.parse_args()

    # разворачиваем маски
    files = []
    for pat in args.inputs:
        matched = glob.glob(pat)
        files.extend(matched if matched else [pat])
    files = [f for f in files if os.path.isfile(f)]
    if not files:
        print("Не найдено ни одного xlsx-файла.", file=sys.stderr)
        sys.exit(1)

    # логотип
    logo_img = None
    if args.logo and os.path.exists(args.logo):
        logo_img = Image.open(args.logo).convert("RGBA")
        print(f"Логотип: {args.logo}")
    else:
        print(f"ВНИМАНИЕ: логотип '{args.logo}' не найден — этикетки будут без лого.\n"
              f"          Положите файл логотипа рядом со скриптом как logo.png "
              f"или укажите путь через --logo.")

    labels_dir = os.path.join(args.out, "labels")
    os.makedirs(labels_dir, exist_ok=True)

    all_items = []
    seen = set()
    for f in files:
        items = extract_items(f)
        print(f"{os.path.basename(f)}: найдено позиций — {len(items)}")
        for inv, name in items:
            all_items.append((inv, name, os.path.basename(f)))

    if not all_items:
        print("Инвентарные номера не найдены. Проверьте формат выгрузки.",
              file=sys.stderr)
        sys.exit(1)

    # CSV со всеми позициями
    csv_path = os.path.join(args.out, "inventory.csv")
    with open(csv_path, "w", newline="", encoding="utf-8-sig") as fh:
        w = csv.writer(fh, delimiter=";")
        w.writerow(["Инвентарный номер", "Наименование", "Файл"])
        w.writerows(all_items)
    print(f"Список позиций: {csv_path}")

    # этикетки
    pages = []
    used_names = {}
    for inv, name, src in all_items:
        label = build_label(inv, name, logo_img, args.dpi,
                            args.width_mm, args.height_mm)
        base = sanitize_filename(inv)
        n = used_names.get(base, 0)
        used_names[base] = n + 1
        fname = base if n == 0 else f"{base}_{n}"
        label.save(os.path.join(labels_dir, f"{fname}.png"), dpi=(args.dpi, args.dpi))
        pages.append(label)

    # общий PDF на печать
    pdf_path = os.path.join(args.out, "labels.pdf")
    pages[0].save(pdf_path, save_all=True, append_images=pages[1:],
                  resolution=args.dpi)
    print(f"Этикетки (PNG): {labels_dir}  ({len(pages)} шт.)")
    print(f"Этикетки (PDF): {pdf_path}")


if __name__ == "__main__":
    main()
