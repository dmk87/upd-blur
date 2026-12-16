import io
import os
import re
import tkinter as tk
from tkinter import filedialog, messagebox
from PIL import Image, ImageFilter
import pymupdf


def get_value_rect_right_of(page, label_text, max_right_ratio=0.95, height_pad=18):
    """Находит надпись (например, 'Покупатель:') и возвращает область справа от неё."""
    rects = []
    w = page.rect.width
    for inst in page.search_for(label_text):
        r = pymupdf.Rect(
            inst.x1 + 2,
            inst.y0 - 2,
            w * max_right_ratio,
            inst.y1 + height_pad,
        )
        rects.append(r)
    return rects


def extract_buyer_data(page):
    """Собирает реквизиты контрагента (Покупателя) и ФИО его подписанта для точного поиска."""
    buyer_keywords = set()
    w, h = page.rect.width, page.rect.height

    # 1. ИНН/КПП покупателя справа от надписи 'ИНН/КПП покупателя'
    for inst in page.search_for("ИНН/КПП покупателя"):
        clip = pymupdf.Rect(inst.x1, inst.y0 - 3, w * 0.92, inst.y1 + 5)
        txt = page.get_text("text", clip=clip)
        for num in re.findall(r"\b\d{9,12}\b", txt):
            buyer_keywords.add(num)

    # 2. Название покупателя справа от 'Покупатель:'
    for inst in page.search_for("Покупатель:"):
        clip = pymupdf.Rect(inst.x1, inst.y0 - 3, w * 0.92, inst.y1 + 12)
        txt = page.get_text("text", clip=clip)
        for name in re.findall(r"[«\"]([^»\"]{3,})[»\"]", txt):
            buyer_keywords.add(name.strip())

    # 3. ФИО подписанта со стороны контрагента (правая половина нижней части листа)
    bottom_right = pymupdf.Rect(0.50 * w, 0.65 * h, 0.92 * w, 0.92 * h)
    bottom_txt = page.get_text("text", clip=bottom_right)
    for fio in re.findall(r"[А-ЯЁ][а-яёА-ЯЁ]+\s+[А-ЯЁ]\.\s*[А-ЯЁ]\.", bottom_txt):
        buyer_keywords.add(fio.strip())

    # 4. Наименование организации контрагента в строке [21]
    for inst in page.search_for("[21]"):
        clip = pymupdf.Rect(0.50 * w, inst.y0 - 15, inst.x0 - 2, inst.y1 + 12)
        for line in page.get_text("text", clip=clip).splitlines():
            clean = line.strip()
            if len(clean) > 4 and "Наименование" not in clean:
                buyer_keywords.add(clean)

    return buyer_keywords


def apply_blur_redaction(page, rects, blur_radius=8):
    """Размывает указанные области и физически удаляет исходный текст под ними."""
    blurred_patches = []

    for rect in rects:
        clip = rect & page.rect
        if clip.is_empty or clip.width < 2 or clip.height < 2:
            continue

        pix = page.get_pixmap(clip=clip, dpi=150)
        img = Image.open(io.BytesIO(pix.tobytes("png")))
        img_blurred = img.filter(ImageFilter.GaussianBlur(radius=blur_radius))

        buf = io.BytesIO()
        img_blurred.save(buf, format="PNG")
        blurred_patches.append((clip, buf.getvalue()))

        page.add_redact_annot(clip, fill=(1, 1, 1))

    page.apply_redactions()

    for clip, img_bytes in blurred_patches:
        page.insert_image(clip, stream=img_bytes, keep_proportion=False)


def redact_document(pdf_path, out_path):
    doc = pymupdf.open(pdf_path)
    buyer_keywords = extract_buyer_data(doc[0])

    for page_num, page in enumerate(doc):
        w, h = page.rect.width, page.rect.height
        rects_to_blur = []

        if w > h:
            # 1. Верхний идентификатор файла ЭДО (ON_NSCHFDOPPR_...)
            for inst in page.search_for("ON_"):
                rects_to_blur.append(pymupdf.Rect(inst.x0 - 2, inst.y0 - 2, 0.80 * w, inst.y1 + 4))

            if page_num == 0:
                # 2. Грузополучатель и его адрес (строка 4 — только до середины листа)
                rects_to_blur.extend(
                    get_value_rect_right_of(
                        page, "Грузополучатель и его адрес:", max_right_ratio=0.49, height_pad=14
                    )
                )
                # 3. Покупатель (6), Адрес (6а), ИНН/КПП покупателя (6б)
                rects_to_blur.extend(
                    get_value_rect_right_of(
                        page, "Покупатель:", max_right_ratio=0.88, height_pad=38
                    )
                )

            # 4. Таблица: столбцы с ценами, стоимостью и налогами (графы 4–9)
            total_instances = page.search_for("Всего к оплате")
            if total_instances:
                table_bottom = total_instances[0].y1 + 5
                table_top = 0.36 * h if page_num == 0 else 0.08 * h
                rects_to_blur.append(pymupdf.Rect(0.385 * w, table_top, 0.68 * w, table_bottom))

                # 5. Основание передачи / договор (строка 10)
                rects_to_blur.extend(
                    get_value_rect_right_of(
                        page, "Основание передачи", max_right_ratio=0.65, height_pad=6
                    )
                )

                # 6. Правый нижний блок контрагента: ФИО принявшего ([17], [20]) и организация ([21])
                y_start = total_instances[0].y1 + 2
                rects_to_blur.append(pymupdf.Rect(0.66 * w, y_start + 0.15 * h, 0.88 * w, y_start + 0.33 * h))
                rects_to_blur.append(pymupdf.Rect(0.50 * w, y_start + 0.33 * h, 0.88 * w, 0.90 * h))
            else:
                rects_to_blur.append(pymupdf.Rect(0.385 * w, 0.08 * h, 0.68 * w, 0.92 * h))

        # 7. Точечное размытие реквизитов и ФИО подписанта контрагента по всему документу (включая штампы ЭП)
        for kw in buyer_keywords:
            for inst in page.search_for(kw):
                rects_to_blur.append(pymupdf.Rect(inst.x0 - 2, inst.y0 - 2, inst.x1 + 2, inst.y1 + 2))

        apply_blur_redaction(page, rects_to_blur, blur_radius=8)

    doc.save(out_path)
    doc.close()


def main():
    root = tk.Tk()
    root.withdraw()

    file_paths = filedialog.askopenfilenames(
        title="Выберите PDF-файлы УПД для скрытия данных контрагента",
        filetypes=[("PDF файлы", "*.pdf"), ("Все файлы", "*.*")],
    )

    if not file_paths:
        return

    base_dir = os.path.dirname(file_paths[0])
    output_folder = os.path.join(base_dir, "output_upd")
    os.makedirs(output_folder, exist_ok=True)

    errors = []
    processed = 0

    for path in file_paths:
        filename = os.path.basename(path)
        out_path = os.path.join(output_folder, filename)
        try:
            redact_document(path, out_path)
            processed += 1
        except Exception as e:
            errors.append(f"{filename}: {e}")

    msg = f"Успешно обработано файлов: {processed} из {len(file_paths)}\n\nПапка с результатом:\n{output_folder}"
    if errors:
        msg += "\n\nОшибки:\n" + "\n".join(errors)

    messagebox.showinfo("Обработка УПД завершена", msg)
    os.startfile(output_folder)


if __name__ == "__main__":
    main()
