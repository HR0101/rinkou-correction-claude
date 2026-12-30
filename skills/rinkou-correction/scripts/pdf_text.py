#!/usr/bin/env python3
"""PDFの文字を座標つきで読み取り，文字列の位置を特定する共通部品．

check_correction.py と annotate_pdf.py が同じ数え方で occurrence（同じページの
何番目か）を扱えるように，抽出と照合をこのファイルにまとめる．

PyMuPDF の search_for() は大文字と小文字を区別せず（pdf が PDF にも当たる），
行をまたぐ日本語にも弱いので，1文字ずつの座標から自前で照合する．
"""

from __future__ import annotations

import re
import sys
import unicodedata
from dataclasses import dataclass, field
from pathlib import Path

EXIT_INPUT_ERROR = 2
EXIT_MISSING_DEPENDENCY = 3

INSTALL_GUIDE = """エラー: PyMuPDF（pymupdf）が見つかりません．次のどちらかで導入してください．

  python3 -m pip install pymupdf

「externally-managed-environment」と出る場合は，仮想環境に入れます．

  python3 -m venv ~/.venvs/rinkou-correction
  ~/.venvs/rinkou-correction/bin/python -m pip install pymupdf
  （以後は ~/.venvs/rinkou-correction/bin/python でスクリプトを実行する）"""

try:
  import pymupdf as fitz  # 新しい名前（1.24以降）
except ImportError:
  try:
    import fitz  # 古い名前
    fitz.TEXTFLAGS_RAWDICT  # 無関係な同名パッケージ「fitz」を見分ける
  except (ImportError, AttributeError):
    print(INSTALL_GUIDE, file=sys.stderr)
    sys.exit(EXIT_MISSING_DEPENDENCY)

# 数式用フォント（CMR は本文の英数字にも使うので含めない）
MATH_FONT = re.compile(r"^(CMMI|CMSY|CMEX|CMMIB|CMBSY|MSAM|MSBM|EUFM|EUSM|RSFS|LMMathI|LMMathS|LMMathE)|Math", re.I)

# NFKC で直しても意味が変わらない文字（康熙部首，互換漢字，合字）
FOLDABLE_RANGES = ((0x2E80, 0x2FDF), (0xF900, 0xFAFF), (0xFB00, 0xFB4F))

DASHES = dict.fromkeys(map(ord, "‐‑‒–—−－"), "-")

# 日本語フォントのダッシュ「—」は，重ね打ち用の横線の文字として取り出されることがある
OVERLAY_DASH = "\u0336"
EM_DASH = "—"

CJK_CHAR = re.compile(r"[\u3000-\u30ff\u3400-\u9fff\uff00-\uffef々]")

# 同じ行とみなす縦の重なりの割合
SAME_LINE_OVERLAP = 0.5


@dataclass
class CharInfo:
  """1文字の内容と位置．"""

  text: str
  bbox: tuple[float, float, float, float]
  font: str
  size: float
  block: int
  line: int

  @property
  def isMath(self) -> bool:
    """数式用フォントの文字かどうかを返す．"""
    return bool(MATH_FONT.search(self.font))


@dataclass
class VisualLine:
  """紙面で1行に見える文字のまとまり．"""

  indexes: list[int]
  bbox: tuple[float, float, float, float]
  text: str
  size: float


@dataclass
class PageText:
  """1ページ分の文字と，検索用の文字列．"""

  number: int
  width: float
  height: float
  chars: list[CharInfo] = field(default_factory=list)
  # 正規表現で調べるための文字列．和文どうしの改行は詰め，ブロックの境は改行にする
  flow: str = ""
  flowIndex: list[int] = field(default_factory=list)
  # 空白を除いた文字列（完全一致用と，表記の揺れを吸収したもの）
  compact: str = ""
  compactIndex: list[int] = field(default_factory=list)
  loose: str = ""
  looseIndex: list[int] = field(default_factory=list)

  def flowRangeToChars(self, start: int, end: int) -> list[int]:
    """flow の範囲を，文字番号の一覧に直す．"""
    return [index for index in self.flowIndex[start:end] if index >= 0]


def foldChar(char: str) -> str:
  """見た目が同じ互換文字だけを通常の文字に直す（句読点の全角・半角は変えない）．"""
  if char == OVERLAY_DASH:
    return EM_DASH
  code = ord(char[0]) if char else 0
  if any(low <= code <= high for low, high in FOLDABLE_RANGES):
    return unicodedata.normalize("NFKC", char)
  return char


def charBox(char: dict, size: float, previous: CharInfo | None) -> tuple[float, float, float, float]:
  """文字の矩形を返す．PyMuPDF 2 以降で幅が0になるダッシュは，1文字分の幅に直す．"""
  left, top, right, bottom = char["bbox"]
  if char["c"] != OVERLAY_DASH or right > left:
    return (left, top, right, bottom)
  # 続けて並ぶダッシュは，どれも最初のダッシュと同じ位置で取り出される
  if previous is not None and previous.text == EM_DASH and previous.bbox[1] == top:
    left = max(left, previous.bbox[2])
  return (left, top, left + size, bottom)


def looseText(text: str) -> str:
  """全角・半角とハイフン類の違いを吸収する（大文字と小文字は区別する）．"""
  return unicodedata.normalize("NFKC", text).translate(DASHES)


def openPdf(path: Path):
  """PDFを開く．開けないときは理由を表示して終了する．"""
  if not path.is_file():
    exitWithError(f"PDFが見つからない: {path}")
  try:
    document = fitz.open(str(path))
  except Exception as error:  # 壊れたPDFでは例外の型が版によって違う
    exitWithError(f"PDFを開けない: {path}（{error}）")
  if not document.is_pdf:
    exitWithError(f"PDFではない: {path}")
  if document.needs_pass:
    exitWithError(f"パスワード付きのPDFは扱えない．解除したものを渡す: {path}")
  if document.page_count == 0:
    exitWithError(f"ページがない: {path}")
  return document


def exitWithError(message: str) -> None:
  """入力の誤りを表示して終了する．"""
  print(f"エラー: {message}", file=sys.stderr)
  sys.exit(EXIT_INPUT_ERROR)


def readPage(page) -> PageText:
  """1ページの文字を読み取り，検索用の文字列を組み立てる．"""
  flags = fitz.TEXTFLAGS_RAWDICT & ~fitz.TEXT_PRESERVE_IMAGES & ~fitz.TEXT_PRESERVE_LIGATURES
  # 抽出した座標は，回転したページでも回転前のものなので，大きさも回転前にそろえる
  size = (page.rect * page.derotation_matrix).normalize()
  result = PageText(page.number + 1, size.width, size.height)
  lineNumber = 0
  for blockNumber, block in enumerate(page.get_text("rawdict", flags=flags)["blocks"]):
    for line in block.get("lines", []):
      for span in line["spans"]:
        font = span["font"].split("+")[-1]
        for char in span["chars"]:
          box = charBox(char, span["size"], result.chars[-1] if result.chars else None)
          result.chars.append(CharInfo(foldChar(char["c"]), box, font, span["size"], blockNumber, lineNumber))
      lineNumber += 1
  buildFlow(result)
  buildCompact(result)
  return result


def buildFlow(page: PageText) -> None:
  """正規表現用の文字列を作る．"""
  parts: list[str] = []
  previous: CharInfo | None = None
  for index, char in enumerate(page.chars):
    if previous is not None and char.block != previous.block:
      parts.append("\n")
      page.flowIndex.append(-1)
    elif previous is not None and char.line != previous.line:
      bothJapanese = CJK_CHAR.match(previous.text) and CJK_CHAR.match(char.text)
      if not bothJapanese or isSameRow(previous.bbox, char.bbox):
        parts.append(" ")
        page.flowIndex.append(-1)
    for piece in char.text:
      parts.append(piece)
      page.flowIndex.append(index)
    previous = char
  page.flow = "".join(parts)


def buildCompact(page: PageText) -> None:
  """空白を除いた照合用の文字列を作る．"""
  compactParts: list[str] = []
  looseParts: list[str] = []
  for index, char in enumerate(page.chars):
    if not char.text.strip():
      continue
    for piece in char.text:
      compactParts.append(piece)
      page.compactIndex.append(index)
    for piece in looseText(char.text):
      if piece.strip():
        looseParts.append(piece)
        page.looseIndex.append(index)
  page.compact = "".join(compactParts)
  page.loose = "".join(looseParts)


def isSameRow(first: tuple, second: tuple) -> bool:
  """二つの矩形が，紙面の同じ行にあるかどうかを返す．"""
  overlap = min(first[3], second[3]) - max(first[1], second[1])
  shorter = min(first[3] - first[1], second[3] - second[1])
  return shorter > 0 and overlap / shorter > SAME_LINE_OVERLAP


def visualLines(page: PageText) -> list[VisualLine]:
  """抽出の都合で分かれた断片を，紙面の行にまとめる（上から順）．"""
  fragments: dict[int, list[int]] = {}
  for index, char in enumerate(page.chars):
    if char.text.strip():
      fragments.setdefault(char.line, []).append(index)
  rows: list[tuple[list[int], tuple]] = []
  ordered = sorted(fragments.values(), key=lambda item: unionBox(page, item)[1])
  for indexes in ordered:
    box = unionBox(page, indexes)
    for position in range(len(rows) - 1, max(-1, len(rows) - 6), -1):
      if isSameRow(rows[position][1], box):
        merged = rows[position][0] + indexes
        rows[position] = (merged, unionBox(page, merged))
        break
    else:
      rows.append((list(indexes), box))
  result = []
  for indexes, box in rows:
    indexes.sort(key=lambda index: page.chars[index].bbox[0])
    text = "".join(page.chars[index].text for index in indexes)
    sizes = sorted(page.chars[index].size for index in indexes)
    result.append(VisualLine(indexes, box, text, sizes[len(sizes) // 2]))
  return result


def unionBox(page: PageText, indexes: list[int]) -> tuple[float, float, float, float]:
  """文字の一覧を囲む矩形を返す．"""
  boxes = [page.chars[index].bbox for index in indexes]
  return (
    min(box[0] for box in boxes), min(box[1] for box in boxes),
    max(box[2] for box in boxes), max(box[3] for box in boxes),
  )


def stripSpaces(text: str) -> str:
  """空白を除き，互換文字を直す．"""
  return "".join(foldChar(char) for char in text if char.strip())


def searchAll(haystack: str, needle: str) -> list[int]:
  """重なりも含めて，見つかった開始位置をすべて返す．"""
  positions = []
  start = haystack.find(needle) if needle else -1
  while start >= 0:
    positions.append(start)
    start = haystack.find(needle, start + 1)
  return positions


@dataclass
class Match:
  """ページ内で見つかった箇所．"""

  indexes: list[int]
  before: str
  after: str


def findMatches(page: PageText, target: str) -> list[Match]:
  """対象の文字列を探す．完全一致がなければ，全角・半角の違いを吸収して探す．"""
  stages = (
    (page.compact, page.compactIndex, stripSpaces(target)),
    (page.loose, page.looseIndex, stripSpaces(looseText(target))),
  )
  for text, indexes, needle in stages:
    starts = searchAll(text, needle)
    if starts:
      return [
        Match(
          sorted(set(indexes[start:start + len(needle)])),
          looseText(text[:start]), looseText(text[start + len(needle):]),
        )
        for start in starts
      ]
  return []


def describeChars(page: PageText, indexes: list[int], contextLength: int = 12) -> dict:
  """文字番号の一覧から，注釈の位置指定（target，前後の文脈，occurrence）を作る．"""
  target = "".join(page.chars[index].text for index in range(indexes[0], indexes[-1] + 1))
  target = re.sub(r"\s+", " ", target).strip()
  occurrence = None
  matches = findMatches(page, target)
  for number, match in enumerate(matches, 1):
    if match.indexes[0] == indexes[0]:
      occurrence = number
      break
  start = page.compactIndex.index(indexes[0])
  length = len(stripSpaces(target))
  return {
    "target": target,
    "context_before": page.compact[max(0, start - contextLength):start],
    "context_after": page.compact[start + length:start + length + contextLength],
    "occurrence": occurrence,
  }


def locateFinding(page: PageText, finding: dict) -> tuple[list[int] | None, str]:
  """指摘の対象箇所を一つに決める．決められないときは None と理由を返す．"""
  matches = findMatches(page, finding.get("target") or "")
  if not matches:
    return None, "ページ内に見つからない"
  before = stripSpaces(looseText(finding.get("context_before") or ""))
  after = stripSpaces(looseText(finding.get("context_after") or ""))
  occurrence = finding.get("occurrence")
  byContext = [
    match for match in matches
    if match.before.endswith(before) and match.after.startswith(after)
  ]
  if (before or after) and len(byContext) == 1:
    return byContext[0].indexes, ""
  if occurrence is not None:
    if occurrence > len(matches):
      return None, f"occurrence={occurrence} だが，{len(matches)}箇所しかない"
    return matches[occurrence - 1].indexes, ""
  if len(matches) == 1:
    return matches[0].indexes, ""
  if (before or after) and not byContext:
    return None, f"{len(matches)}箇所あり，前後の文脈がどれとも合わない"
  return None, f"{len(matches)}箇所あり，どれか決められない（occurrence か文脈を足す）"


def charQuads(page: PageText, indexes: list[int]) -> list:
  """文字の一覧を，行ごとの四角形に直す（改行をまたぐと複数になる）．"""
  groups: list[list[int]] = []
  for index in indexes:
    if not page.chars[index].text.strip():
      continue
    if groups and isSameRow(page.chars[groups[-1][-1]].bbox, page.chars[index].bbox) \
        and page.chars[index].bbox[0] >= page.chars[groups[-1][0]].bbox[0]:
      groups[-1].append(index)
    else:
      groups.append([index])
  return [fitz.Rect(*unionBox(page, group)).quad for group in groups]


if __name__ == "__main__":
  print("共通部品なので単体では使わない．check_correction.py か annotate_pdf.py を実行する．", file=sys.stderr)
  sys.exit(EXIT_INPUT_ERROR)
