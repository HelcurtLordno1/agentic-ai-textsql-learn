"""Build the three-page mentor handoff from finalized offline experiment evidence.

Run with uv run --with python-docx; this optional reporting dependency is not core.
"""

from __future__ import annotations

import argparse
import json
from pathlib import Path


def build(summary_path: Path, output_path: Path) -> None:
    from docx import Document
    from docx.enum.table import WD_TABLE_ALIGNMENT
    from docx.oxml import OxmlElement
    from docx.oxml.ns import qn
    from docx.shared import Cm, Pt, RGBColor

    summary = json.loads(summary_path.read_text(encoding="utf-8"))
    if not summary["gate_A_useful_no_observed_loss"] or summary["manifest_N"] != 260:
        raise ValueError("This report requires the completed, useful no-loss A evaluation")
    verification = json.loads((summary_path.parent / "verification.json").read_text())
    if not verification["passed"]:
        raise ValueError("Evidence verification must pass before building the handoff")
    spider, olist = (summary["suites"][suite] for suite in ("spider", "olist"))
    document = Document()
    document.core_properties.author = "Nam Khánh Đinh"
    document.core_properties.last_modified_by = "Nam Khánh Đinh"
    document.core_properties.title = (
        "Cải thiện detector và repair V6 — kết quả can thiệp SQL đã lưu"
    )
    document.core_properties.subject = "Báo cáo gửi anh Nam — 05/11/2026"
    document.core_properties.keywords = "Text-to-SQL, V6, detector, repair, saved-SQL intervention"
    section = document.sections[0]
    section.page_width, section.page_height = Cm(21), Cm(29.7)
    section.top_margin = section.bottom_margin = Cm(1.8)
    section.left_margin = section.right_margin = Cm(1.8)
    section.header_distance = section.footer_distance = Cm(0.8)
    style = document.styles["Normal"]
    style.font.name, style.font.size = "Arial", Pt(11)
    style.paragraph_format.space_after = Pt(6)
    style.paragraph_format.line_spacing = 1.08
    for name, size in (("Title", 20), ("Heading 1", 15), ("Heading 2", 12)):
        item = document.styles[name]
        item.font.name, item.font.size = "Arial", Pt(size)
        item.font.color.rgb = RGBColor.from_string("0072BC")
        item.paragraph_format.space_before = Pt(8)
        item.paragraph_format.space_after = Pt(6)
    header = section.header.paragraphs[0]
    run = header.add_run("VNPT AI  |  NGHIÊN CỨU TEXT-TO-SQL")
    run.font.name, run.font.size = "Arial", Pt(10)
    run.bold = True
    run.font.color.rgb = RGBColor.from_string("0072BC")
    footer = section.footer.paragraphs[0]
    footer.add_run("Nam Khánh Đinh  •  05/11/2026                                      ")
    field = OxmlElement("w:fldSimple")
    field.set(qn("w:instr"), "PAGE")
    footer._p.append(field)
    for run in footer.runs:
        run.font.size = Pt(9)

    def paragraph(text: str) -> None:
        document.add_paragraph(text)

    def table(headers: tuple[str, ...], rows: list[tuple[str, ...]]) -> None:
        item = document.add_table(rows=1, cols=len(headers))
        item.alignment = WD_TABLE_ALIGNMENT.CENTER
        item.style = "Table Grid"
        for cell, text in zip(item.rows[0].cells, headers, strict=True):
            cell.text = text
            shade = OxmlElement("w:shd")
            shade.set(qn("w:fill"), "0072BC")
            cell._tc.get_or_add_tcPr().append(shade)
            for run in cell.paragraphs[0].runs:
                run.bold = True
                run.font.color.rgb = RGBColor(255, 255, 255)
        for index, row in enumerate(rows):
            for cell, text in zip(item.add_row().cells, row, strict=True):
                cell.text = text
                if index % 2 == 0:
                    shade = OxmlElement("w:shd")
                    shade.set(qn("w:fill"), "EEF5FB")
                    cell._tc.get_or_add_tcPr().append(shade)
        for row in item.rows:
            no_split = OxmlElement("w:cantSplit")
            row._tr.get_or_add_trPr().append(no_split)
            for cell in row.cells:
                for p in cell.paragraphs:
                    p.paragraph_format.space_after = Pt(4)
                    p.paragraph_format.space_before = Pt(4)
                    for run in p.runs:
                        run.font.name, run.font.size = "Arial", Pt(10)

    document.add_heading("Cải thiện detector và repair V6", 0)
    paragraph("Người gửi: Nam Khánh Đinh  |  Người nhận: anh Nam")
    document.add_heading("1. Từ benchmark cũ đến câu hỏi cải thiện", 1)
    paragraph(
        "Theo góp ý của anh, lần này giữ schema và generator làm đối chứng, tập trung "
        "vào phát hiện và sửa lỗi. C0 là SQL cuối của V6: Spider 151/200 (75,50%), "
        "Olist 54/60 (90,00%). Không tính lại 13 gain từ draft đến final trước đây."
    )
    table(
        ("Hạng mục", "Project đã báo cáo", "Mốc paper"),
        [
            (
                "Schema/table",
                "P 41,74%; R 100%\n199 Spider prompts",
                "ExSL-c: P 98,87%; R 98,80%\nSpider-dev, Table 2 [1]",
            ),
            (
                "Số cột đầu ra",
                "Spider 176/199 final;\nOlist 60/60",
                "Không có mốc cùng metric;\nsố cột đúng chưa đủ đúng nghĩa",
            ),
            (
                "Detector — draft",
                "Spider P 100%; R 16,07%\nTP 9, FP 0, FN 47",
                "SQLens: P 47,18%; R 48,09%\nDIN-SQL/Spider, Table 10 [2]",
            ),
            (
                "Repair — draft → final",
                "Spider 71,00 → 75,50%\nOlist 83,33 → 90,00%",
                "DIN-SQL/GPT-4: 73,3 → 74,2%\ngentle correction, Table 5 [3]",
            ),
        ],
    )
    paragraph(
        "Các mốc paper chỉ đặt cạnh để định hướng: khác mô hình, split, nhãn và boundary; "
        "chưa tái lập official checkpoint, không xếp hạng phương pháp."
    )
    document.add_heading("Điểm yếu còn lại", 2)
    paragraph(
        "Ở final C0, detector không flag 48 SQL Spider và 6 SQL Olist bị EX-mismatch: "
        "recall 0/48 và 0/6, precision chưa xác định vì không có flags. Đây là boundary "
        "khác bảng draft phía trên. Chọn cải thiện hẹp: câu hỏi xin tên/trường cụ thể "
        "nhưng SQL trả thêm cột thống kê."
    )

    document.add_page_break()
    document.add_heading("2. Thay đổi đã triển khai và cách đo", 1)
    paragraph(
        "Phương án A thêm một postprocessor opt-in, chỉ dùng câu hỏi, SQL C0 và catalog. "
        "Code tách danh sách trường được yêu cầu, bind đầy đủ tới owner duy nhất rồi "
        "đối chiếu SELECT. Không dùng case ID, gold SQL, expected rows hoặc nhãn lỗi."
    )
    table(
        ("Luồng xử lý",),
        [
            (
                "Câu hỏi + catalog → binding trường → so AST C0 → edit có license "
                "→ policy + chạy read-only → giữ A hoặc C0",
            ),
        ],
    )
    document.add_heading("Sửa đúng phạm vi có bằng chứng", 2)
    paragraph(
        "Chuẩn hóa tên cột CamelCase/snake_case và danh từ số nhiều; owner được chọn "
        "từ câu hỏi và catalog, không đoán theo SELECT. Bỏ cột thừa, bảo toàn join, lọc, "
        "group, limit và xếp hạng; alias của metric bị bỏ được thay bằng chính biểu thức "
        "cũ trong ORDER BY/HAVING để giữ nghĩa. Đây là kiểm tra theo clause lấy cảm hứng "
        "từ SQLens [2], không phải tái lập toàn bộ SQLens."
    )
    paragraph(
        "Ví dụ: “List the country name” nhưng C0 trả CountryName và MakerCount. A chỉ "
        "giữ CountryName; COUNT vẫn dùng để xếp hạng. Cùng hàng được chọn, đúng tập "
        "trường người hỏi cần, không đổi cách tính hay dữ liệu lọc."
    )
    document.add_heading("Thiết kế kiểm chứng", 2)
    paragraph(
        f"Kiểm lại hashes, đủ 260 IDs và replay C0 bằng scorer gốc, không đổi nhãn. "
        f"A chạy trên cả 259 SQL cuối, gồm 205 EX-correct controls; một Spider blocked "
        f"vẫn là failure trong mẫu số 200. Kiểm synthetic/đổi tên/SQL tương đương, "
        f"ca đúng và mơ hồ, gold firewall, guard/profile cùng toàn bộ make check "
        f"({verification['tests_passed']} tests pass)."
    )
    paragraph(
        "Không đủ binding, có DISTINCT, wildcard, subquery, window, self-join, ordinal "
        "hoặc yêu cầu nhiều trường chưa resolve thì UNKNOWN và giữ C0. Không tự gọi "
        "model sửa. Nhánh B entity/skeleton theo DAC [4] chưa thử vì A đã đạt điều kiện "
        "dừng có ích của plan. Không diễn giải B như kết quả âm."
    )

    document.add_page_break()
    document.add_heading("3. Kết quả mới và quyết định", 1)

    def percentage(value: float | None) -> str:
        return "chưa xác định" if value is None else f"{100 * value:.2f}%".replace(".", ",")

    sd, od = (suite["detector_final_ex_proxy"] for suite in (spider, olist))
    table(
        ("Chỉ số final SQL", "Spider", "Olist"),
        [
            (
                "EX C0 → A",
                f"{spider['c0_correct']}/200 → {spider['candidate_correct']}/200\n"
                f"{100 * spider['candidate_correct'] / 200:.2f}%",
                f"{olist['c0_correct']}/60 → {olist['candidate_correct']}/60\n"
                f"{100 * olist['candidate_correct'] / 60:.2f}%",
            ),
            (
                "Gain mới / prior-correct loss",
                f"{len(spider['gains'])} / {len(spider['losses'])}",
                f"{len(olist['gains'])} / {len(olist['losses'])}",
            ),
            (
                "TP / FP / FN / TN",
                f"{sd['TP']} / {sd['FP']} / {sd['FN']} / {sd['TN']}\nN={sd['N']}",
                f"{od['TP']} / {od['FP']} / {od['FN']} / {od['TN']}\nN={od['N']}",
            ),
            (
                "Detector precision / recall",
                f"{percentage(sd['precision'])} / {percentage(sd['recall'])}",
                f"{percentage(od['precision'])} / {percentage(od['recall'])}",
            ),
            (
                "Licensed / attempted / admitted",
                f"{spider['licensed']} / {spider['attempted']} / {spider['admitted']}",
                f"{olist['licensed']} / {olist['attempted']} / {olist['admitted']}",
            ),
            (
                "UNKNOWN / SQL đã kiểm",
                f"{spider['unknown']}/{spider['selected_N']}",
                f"{olist['unknown']}/{olist['selected_N']}",
            ),
        ],
    )
    paragraph(
        "Không có observed loss trên 205 câu đúng C0. Không câu đúng nào được đưa "
        "vào sửa, nên conditional harm vẫn chưa xác định (0/0), không phải đã đo harm=0%. "
        "A không tạo HTTP attempt hoặc token mới; B chưa chạy."
    )
    paragraph(
        "Giới hạn: A chỉ sửa projection có đủ bằng chứng, chưa xử lý lỗi population, "
        "correlation, giá trị và grain. Ví dụ, “đơn đã giao có timestamp” nhưng SQL chỉ "
        "lọc timestamp vẫn được giữ C0; cần kiểm tra predicate riêng. 23 reference "
        "concerns/mixed của audit cũ giữ nguyên, chưa có phân xử độc lập. Các flags "
        "mới được đối chiếu ledger clear-difference trong evidence nội bộ."
    )
    paragraph(
        "Quyết định: chọn A cho kết quả nghiên cứu vòng này; giữ P6/default và generator. "
        "Đây là can thiệp trên saved SQL của đủ cohort 200+60 đã từng xem, không phải "
        "một full generation run mới hay bằng chứng tổng quát hóa. B/fresh acceptance "
        "là bước nghiên cứu tiếp theo nếu cần mở rộng phạm vi lỗi."
    )
    paragraph(
        "Nguồn: [1] ExSL, arxiv.org/abs/2501.17174, Table 2. "
        "[2] SQLens, arxiv.org/abs/2506.04494, §3/Table 10. "
        "[3] DIN-SQL, arxiv.org/abs/2304.11015, Table 5. "
        "[4] DAC, arxiv.org/abs/2408.08779, §3. "
        "Số project: full_report_benchmark.md và summary/verification của revision "
        + summary["revision"]
        + "."
    )
    output_path.parent.mkdir(parents=True, exist_ok=True)
    document.save(output_path)
    print(output_path)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--summary", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    build(args.summary, args.output)


if __name__ == "__main__":
    main()
