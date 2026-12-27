#!/usr/bin/env python3
"""添削のJSONを読み，PDFにハイライト・取り消し線・付箋を書き込む．

元のPDFは変えず，同じフォルダに <元ファイル名>_corrected.pdf を作る．
JSON は複数渡せる．後のファイルに同じ id があれば，書いてある項目だけを上書きする
（誤検知の除外は {"id": "A003", "status": "rejected"} と書く）．

使い方:
    python3 annotate_pdf.py 資料.pdf auto.json review.json
    python3 annotate_pdf.py 資料.pdf auto.json review.json --report 資料_添削レポート.md

終了コード: 0=作成できた，2=入力の誤り，3=PyMuPDF がない
"""

from __future__ import annotations

import argparse
import json
import os
import re
import sys
import tempfile
from collections import Counter
from pathlib import Path

# -I（隔離モード）でも隣の pdf_text.py を読めるようにする
sys.path.insert(0, str(Path(__file__).resolve().parent))

import pdf_text  # noqa: E402
from pdf_text import PageText, exitWithError, fitz  # noqa: E402

OUTPUT_SUFFIX = "_corrected.pdf"
REPORT_TEMPLATE = Path(__file__).resolve().parent.parent / "templates" / "report.md"

# 重要度で色を分けず，すべての注釈を同じ色にする
ANNOTATION_COLOR = (1.0, 0.76, 0.0)
HIGHLIGHT_OPACITY = 0.4
ANNOTATION_AUTHOR = "rinkou-correction"

NOTE_SIZE = 20
NOTE_STEP = 24
NOTE_MARGIN = 6

TYPES = ("highlight", "strikeout", "note")
STATUSES = ("candidate", "accepted", "rejected")
SOURCES = ("auto", "llm", "visual", "tex")
SEVERITY_NAMES = {"high": "高", "mid": "中", "low": "低"}
DEFAULTS = {
  "page": None, "type": "highlight", "target": "", "context_before": "", "context_after": "",
  "occurrence": None, "category": "", "comment": "", "suggestion": "", "rule": "",
  "severity": "mid", "source": "llm", "status": "accepted",
}
KNOWN_KEYS = {"id", *DEFAULTS}
TEXT_KEYS = ("target", "context_before", "context_after", "category", "comment", "suggestion", "rule")


# ---------------------------------------------------------------- JSON の読み込み


def loadJson(path: Path) -> dict:
  """添削のJSONを読む．findings だけの一覧でもよい．"""
  try:
    data = json.loads(path.read_text(encoding="utf-8"))
  except OSError as error:
    exitWithError(f"JSONを読めない: {path}（{error}）")
  except ValueError as error:
    exitWithError(f"JSONの書式が誤っている: {path}（{error}）")
  if isinstance(data, list):
    data = {"findings": data}
  if not isinstance(data, dict) or not isinstance(data.get("findings"), list):
    exitWithError(f"findings の一覧がない: {path}")
  return data


def mergeFindings(documents: list[tuple[Path, dict]]) -> list[dict]:
  """複数のJSONの指摘を，id で突き合わせてまとめる．"""
  merged: dict[str, dict] = {}
  problems: list[str] = []
  for path, data in documents:
    seen: set[str] = set()
    for number, finding in enumerate(data["findings"], 1):
      label = f"{path.name} の{number}件目"
      if not isinstance(finding, dict):
        problems.append(f"{label}: オブジェクトではない")
        continue
      unknown = sorted(set(finding) - KNOWN_KEYS)
      if unknown:
        problems.append(f"{label}: 知らない項目 {', '.join(unknown)}")
      key = finding.get("id") or unusedId(merged)
      if not isinstance(key, str):
        problems.append(f"{label}: id は文字列にする")
        continue
      if key in seen:
        problems.append(f"{label}: id {key} が同じファイルの中で重複している")
      seen.add(key)
      isPatch = key not in merged and set(finding) <= {"id", "status"}
      if isPatch:
        problems.append(f"{label}: id {key} の指摘が，前のJSONにない")
        continue
      base = merged.get(key, {**DEFAULTS, "id": key})
      merged[key] = {**base, **finding, "id": key}
  if problems:
    exitWithError("JSONに誤りがある\n  " + "\n  ".join(problems))
  return list(merged.values())


def unusedId(merged: dict[str, dict]) -> str:
  """id のない指摘に付ける，まだ使っていない番号を返す．"""
  number = 1
  while f"L{number:03d}" in merged:
    number += 1
  return f"L{number:03d}"


def validateFindings(findings: list[dict], pageCount: int) -> None:
  """指摘の項目を調べ，誤りをまとめて表示して終了する．"""
  problems: list[str] = []
  for finding in findings:
    if finding["status"] == "rejected":
      continue
    problems += [f"{finding['id']}: {message}" for message in findingProblems(finding, pageCount)]
  if problems:
    exitWithError("指摘の内容に誤りがある\n  " + "\n  ".join(problems))


def findingProblems(finding: dict, pageCount: int) -> list[str]:
  """1件の指摘の誤りを一覧にする．"""
  problems = []
  for key, allowed in (("type", TYPES), ("status", STATUSES), ("source", SOURCES), ("severity", tuple(SEVERITY_NAMES))):
    if finding[key] not in allowed:
      problems.append(f"{key} は {' / '.join(allowed)} のどれかにする（今は {finding[key]!r}）")
  for key in TEXT_KEYS:
    if not isinstance(finding[key], str):
      problems.append(f"{key} は文字列にする")
  if problems:
    return problems
  page, occurrence = finding["page"], finding["occurrence"]
  if page is not None and (not isPositiveInteger(page) or page > pageCount):
    problems.append(f"page は 1〜{pageCount} か null にする（今は {page!r}）")
  if occurrence is not None and not isPositiveInteger(occurrence):
    problems.append(f"occurrence は1以上の整数か null にする（今は {occurrence!r}）")
  if finding["type"] != "note" and (page is None or not finding["target"].strip()):
    problems.append("highlight と strikeout には page と target が要る（資料全体への指摘は note にする）")
  if finding["type"] != "strikeout" and not (finding["comment"].strip() or finding["suggestion"].strip()):
    problems.append("comment か suggestion が要る")
  return problems


def isPositiveInteger(value: object) -> bool:
  """1以上の整数かどうかを返す（True は整数とみなさない）．"""
  return isinstance(value, int) and not isinstance(value, bool) and value >= 1


# ---------------------------------------------------------------- 注釈の書き込み


class NotePlacer:
  """付箋どうしが重ならないように，ページの余白の位置を決める．"""

  def __init__(self) -> None:
    self.used: dict[int, list[tuple[float, float]]] = {}

  def place(self, page, preferredTop: float | None = None) -> tuple[float, float]:
    """右の余白の，希望の高さに近い空きを返す．右が埋まれば左の余白を使う．"""
    width, height = page.rect.width, page.rect.height
    used = self.used.setdefault(page.number, [])
    bottom = height - NOTE_SIZE - NOTE_MARGIN
    first = min(max(preferredTop if preferredTop is not None else NOTE_MARGIN, NOTE_MARGIN), max(bottom, NOTE_MARGIN))
    tops = [first]
    for step in range(1, int(height / NOTE_STEP) + 1):
      tops += [top for top in (first + step * NOTE_STEP, first - step * NOTE_STEP) if NOTE_MARGIN <= top <= bottom]
    for left in (width - NOTE_SIZE - NOTE_MARGIN, NOTE_MARGIN):
      for top in tops:
        if all(abs(left - x) >= NOTE_SIZE or abs(top - y) >= NOTE_STEP - 1 for x, y in used):
          used.append((left, top))
          return left, top
    used.append((width - NOTE_SIZE - NOTE_MARGIN, first))
    return used[-1]


def commentText(finding: dict) -> str:
  """注釈に入れる文面を作る（修正案を先に書く）．"""
  suggestion, comment = finding["suggestion"].strip(), finding["comment"].strip()
  if finding["type"] == "strikeout" and not suggestion and not comment:
    return "削除"
  parts = [f"→ {suggestion}" if suggestion else "", comment]
  return "\n".join(part for part in parts if part)


def finishAnnotation(annotation, text: str, opacity: float) -> None:
  """注釈に色，作成者，コメントを設定する．"""
  annotation.set_colors(stroke=ANNOTATION_COLOR)
  annotation.set_opacity(opacity)
  annotation.set_info(content=text, title=ANNOTATION_AUTHOR)
  annotation.update()


def addNote(page, placer: NotePlacer, text: str, top: float | None = None) -> None:
  """ページの余白に付箋を付ける．"""
  left, noteTop = placer.place(page, top)
  annotation = page.add_text_annot(fitz.Point(left, noteTop) * page.derotation_matrix, text, icon="Note")
  finishAnnotation(annotation, text, 1.0)


def addMarkup(page, finding: dict, quads: list) -> None:
  """ハイライトか取り消し線を付ける．"""
  # 文字の座標も注釈の座標も回転前のものなので，回転したページでもそのまま渡せる
  if finding["type"] == "strikeout":
    finishAnnotation(page.add_strikeout_annot(quads=quads), commentText(finding), 1.0)
  else:
    finishAnnotation(page.add_highlight_annot(quads=quads), commentText(finding), HIGHLIGHT_OPACITY)


def searchFallback(page, target: str) -> list:
  """自前の照合で見つからないときに，PyMuPDF の検索で1か所だけに決まれば使う．"""
  try:
    quads = page.search_for(target, quads=True)
  except (RuntimeError, ValueError):
    return []
  return quads if len(quads) == 1 else []


def annotate(document, findings: list[dict]) -> tuple[list[str], Counter, list[str]]:
  """すべての指摘を書き込み，コメントの一覧，種類ごとの件数，付箋に替えた指摘の一覧を返す．"""
  pages: dict[int, PageText] = {}
  placer = NotePlacer()
  counts: Counter = Counter()
  fallbacks: list[str] = []
  written: list[str] = []
  for finding in findings:
    page = document[(finding["page"] or 1) - 1]
    text = pages.setdefault(page.number, None) or pdf_text.readPage(page)
    pages[page.number] = text
    target = finding["target"].strip()
    quads, reason = [], ""
    if target:
      indexes, reason = pdf_text.locateFinding(text, finding)
      matches = pdf_text.findMatches(text, target)
      if indexes is None and matches and finding["type"] == "note":
        # 付箋は高さの目安がわかればよいので，複数あれば最初の箇所にそろえる
        indexes = matches[0].indexes
      quads = pdf_text.charQuads(text, indexes) if indexes else []
      if not quads and not matches:
        quads = searchFallback(page, target)
    if finding["type"] != "note" and quads:
      addMarkup(page, finding, quads)
      written.append(commentText(finding))
      counts[finding["type"]] += 1
      continue
    comment = commentText(finding)
    if target:
      comment = f"該当箇所：「{target}」\n{comment}"
    if finding["type"] != "note":
      fallbacks.append(f"{finding['id']} p.{page.number + 1}「{target[:30]}」: {reason}")
    # 付箋の位置は，見えている向きの座標で決める
    top = (quads[0] * page.rotation_matrix).rect.y0 if quads else None
    addNote(page, placer, comment, top)
    written.append(comment)
    counts["note"] += 1
  return written, counts, fallbacks


# ---------------------------------------------------------------- 出力


def outputPath(source: Path, option: str | None, isForced: bool) -> Path:
  """出力先を決める．元のPDFと，既にあるファイルは上書きしない．"""
  output = Path(option) if option else source.with_name(source.stem + OUTPUT_SUFFIX)
  if output.resolve() == source.resolve() or (output.exists() and output.samefile(source)):
    exitWithError("出力先が元のPDFと同じになっている．別の名前にする")
  if output.exists() and not isForced:
    exitWithError(f"出力先が既にある: {output}（上書きしてよければ --force，残すなら -o で別の名前にする）")
  if not output.parent.is_dir():
    exitWithError(f"出力先のフォルダがない: {output.parent}")
  return output


def savePdf(document, output: Path) -> None:
  """一時ファイルに書いてから置き換え，途中で止まっても壊れたPDFを残さない．"""
  temporary = None
  try:
    handle, temporary = tempfile.mkstemp(suffix=".pdf", prefix=".rinkou-", dir=output.parent)
    os.close(handle)
    document.save(temporary, garbage=1, deflate=True)
    os.chmod(temporary, 0o644)
    os.replace(temporary, output)
  except (OSError, RuntimeError, ValueError) as error:
    if temporary and os.path.exists(temporary):
      os.unlink(temporary)
    exitWithError(f"PDFを保存できない: {output}（{error}）")


def verifyOutput(output: Path, expected: list[str]) -> None:
  """保存したPDFを開き直し，コメントがすべて同じ文字で入っていることを確かめる．"""
  document = pdf_text.openPdf(output)
  actual = Counter(
    normalizeNewlines(annotation.info["content"]) for page in document for annotation in page.annots()
  )
  missing = Counter(map(normalizeNewlines, expected)) - actual
  if missing:
    exitWithError(f"保存したPDFに，コメントが正しく入っていない（{sum(missing.values())}件）: {output}")


def normalizeNewlines(text: str) -> str:
  """改行の表し方をそろえる．"""
  return text.replace("\r\n", "\n").replace("\r", "\n")


def escapeCell(text: str) -> str:
  """Markdown の表の中に置ける形にする．"""
  return re.sub(r"\s*\n\s*", "<br>", text.strip()).replace("|", "\\|")


def writeReport(path: Path, source: Path, information: dict, findings: list[dict], isForced: bool) -> None:
  """ひな形に指摘を差し込み，Markdown のレポートを書く．"""
  if path.exists() and not isForced:
    exitWithError(f"レポートの出力先が既にある: {path}（上書きしてよければ --force）")
  order = list(SEVERITY_NAMES)
  ordered = sorted(findings, key=lambda item: (item["page"] or 0, order.index(item["severity"])))
  rows = [
    "| " + " | ".join(escapeCell(cell) for cell in (
      SEVERITY_NAMES[item["severity"]], f"p.{item['page']}" if item["page"] else "全体", item["category"],
      item["target"] or "—", commentText(item), item["rule"] or "—",
    )) + " |"
    for item in ordered
  ]
  important = [
    f"- {'p.' + str(item['page']) if item['page'] else '全体'}：{escapeCell(commentText(item))}"
    for item in ordered if item["severity"] == "high"
  ]
  categories = Counter(item["category"] or "その他" for item in findings)
  tex = (information.get("source") or {}).get("tex")
  values = {
    "資料名": source.name, "モード": information.get("mode", "不明"), "判定理由": information.get("mode_reason", "—"),
    "件数": str(len(findings)), "カテゴリ別件数": "，".join(f"{name}{count}" for name, count in categories.most_common()) or "なし",
    "TeX": Path(tex).name if tex else "なし", "重要な指摘": "\n".join(important) or "重要度の高い指摘はありません．",
    "指摘の行": "\n".join(rows) or "| — | — | — | — | 指摘なし | — |",
  }
  try:
    template = REPORT_TEMPLATE.read_text(encoding="utf-8")
    # 1回の置換で差し込み，指摘の本文にある {{…}} を置き換えない
    path.write_text(re.sub(r"\{\{(.+?)\}\}", lambda match: values.get(match.group(1), match.group()), template), encoding="utf-8")
  except OSError as error:
    exitWithError(f"レポートを書けない: {path}（{error}）")


def parseArguments() -> argparse.Namespace:
  """引数を読む．"""
  parser = argparse.ArgumentParser(description="添削のJSONを読み，注釈つきのPDFを作る．")
  parser.add_argument("pdf", help="添削するPDF（変更しない）")
  parser.add_argument("findings", nargs="+", help="添削のJSON（後のファイルが，同じ id の指摘を上書きする）")
  parser.add_argument("--output", "-o", help=f"出力先（既定は同じフォルダの <元ファイル名>{OUTPUT_SUFFIX}）")
  parser.add_argument("--report", metavar="FILE", help="Markdown のレポートも書き出す")
  parser.add_argument("--force", action="store_true", help="既にある出力を上書きする（元のPDFは上書きしない）")
  return parser.parse_args()


def main() -> int:
  """JSONを読み，PDFに書き込む．"""
  options = parseArguments()
  source = Path(options.pdf)
  document = pdf_text.openPdf(source)
  documents = [(Path(name), loadJson(Path(name))) for name in options.findings]
  merged = mergeFindings(documents)
  validateFindings(merged, document.page_count)
  information = documents[0][1]
  checkedPages = (information.get("source") or {}).get("pages")
  if checkedPages is not None and checkedPages != document.page_count:
    exitWithError(f"JSONは{checkedPages}ページの資料のもので，このPDFは{document.page_count}ページある．check_correction.py からやり直す")

  output = outputPath(source, options.output, options.force)
  findings = [finding for finding in merged if finding["status"] != "rejected"]
  if options.report and Path(options.report).resolve() in (source.resolve(), output.resolve()):
    exitWithError("レポートの出力先が，PDFと同じになっている")
  if options.report:
    writeReport(Path(options.report), source, information, findings, options.force)
  written, counts, fallbacks = annotate(document, findings)
  savePdf(document, output)
  verifyOutput(output, written)

  print(f"作成: {output}")
  print(f"注釈: ハイライト{counts['highlight']}，取り消し線{counts['strikeout']}，付箋{counts['note']}"
        f"（除外した候補{len(merged) - len(findings)}件）")
  if fallbacks:
    print(f"位置を決められず，余白の付箋にした指摘: {len(fallbacks)}件")
    for line in fallbacks:
      print(f"  {line}")
  if options.report:
    print(f"レポート: {options.report}")
  return 0


if __name__ == "__main__":
  sys.exit(main())
