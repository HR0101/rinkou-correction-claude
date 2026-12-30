#!/usr/bin/env python3
"""輪講・課題資料のPDFから，規則で決められる添削の候補を抽出する．

PDF（と，あれば .tex）を読み，指摘の候補を共通のJSON形式で出力する．
候補には誤検知が混ざるので，本文を読んで除外してから annotate_pdf.py に渡す．

使い方:
    python3 check_correction.py 資料.pdf --output auto.json
    python3 check_correction.py 資料.pdf --mode kadai --render pages --text text.txt --list list.txt --output auto.json
    python3 check_correction.py 資料.pdf --tex 資料.tex --output auto.json

終了コード: 0=抽出できた（指摘の有無によらない），2=入力の誤り，3=PyMuPDF がない
"""

from __future__ import annotations

import argparse
import json
import re
import sys
from collections import Counter
from dataclasses import dataclass
from pathlib import Path

# -I（隔離モード）でも隣の pdf_text.py を読めるようにする
sys.path.insert(0, str(Path(__file__).resolve().parent))

import pdf_text  # noqa: E402
from pdf_text import CJK_CHAR, PageText, exitWithError  # noqa: E402

SCHEMA_NAME = "rinkou-correction/1"
TERMINOLOGY_FILE = Path(__file__).resolve().parent.parent / "references" / "terminology.md"

DEFAULT_DPI = 130
MIN_DPI = 50
MAX_DPI = 400
# 句読点の誤りがこの数を超えたら，1つずつではなく全置換の付箋にまとめる
PUNCTUATION_LIMIT = 5
# 同じ語の指摘がこの数以上なら，全置換の一覧にも載せる
REPLACE_ALL_LIMIT = 3
SHORT_LINE_LIMIT = 5
KADAI_MAX_PAGES = 2
COMPOUND_NAME_LENGTH = 6
MAX_LISTED_LINES = 15
# .tex とPDFが同じ資料かどうかを判断する一致率
TEX_MATCH_MIN = 0.5
TEX_MATCH_MARGIN = 0.15
TEX_SAMPLE_LENGTH = 6

KANJI_NUMBERS = dict(zip("1 2 3 4 5 6 7 8 9 10".split(), "一二三四五六七八九十"))

WORD = r"[一-龥々ァ-ヶー]"
KANA_KANJI = r"[ぁ-んァ-ヶー一-龥々]"


@dataclass
class Document:
  """読み込んだPDFと，その各ページの文字．"""

  path: Path
  pdf: object
  pages: list[PageText]


# ---------------------------------------------------------------- 指摘の作成


def makeFinding(category: str, rule: str, comment: str, **fields) -> dict:
  """共通スキーマの指摘を1件作る．"""
  finding = {
    "page": None, "type": "highlight", "target": "", "context_before": "", "context_after": "",
    "occurrence": None, "category": category, "comment": comment, "suggestion": "", "rule": rule,
    "severity": "mid", "source": "auto", "status": "candidate",
  }
  finding.update(fields)
  return finding


def findingAt(page: PageText, start: int, end: int, category: str, rule: str, comment: str, **fields) -> dict | None:
  """flow の範囲を対象にした指摘を作る．"""
  indexes = [index for index in page.flowRangeToChars(start, end) if page.chars[index].text.strip()]
  if not indexes:
    return None
  finding = makeFinding(category, rule, comment, page=page.number, **pdf_text.describeChars(page, indexes), **fields)
  finding["_order"] = indexes[0]
  return finding


def appendFinding(findings: list[dict], finding: dict | None) -> None:
  """空でない指摘だけを加える．"""
  if finding is not None:
    findings.append(finding)


# ---------------------------------------------------------------- 用語辞書


def readSections(path: Path) -> dict[str, str]:
  """Markdown を「## 見出し」ごとに分ける．"""
  try:
    text = path.read_text(encoding="utf-8")
  except OSError as error:
    exitWithError(f"用語辞書を読めない: {path}（{error}）")
  sections = {}
  for part in re.split(r"^## ", text, flags=re.M)[1:]:
    title, _, body = part.partition("\n")
    sections[title.strip()] = body
  return sections


def tableRows(body: str) -> list[list[str]]:
  """表の本体の行を，列の一覧にして返す（見出しの行と区切りの行は除く）．"""
  rows = [line for line in body.split("\n") if line.startswith("|")]
  return [[cell.strip() for cell in row.strip().strip("|").split("|")] for row in rows[2:]]


def codeWords(cell: str) -> list[str]:
  """バッククォートで囲んだ語を取り出す．"""
  return re.findall(r"`([^`]+)`", cell)


def loadTerminology() -> dict:
  """用語辞書の表を読み込む．"""
  sections = readSections(TERMINOLOGY_FILE)
  names = ("自動で検出する語", "添削者によって揺れる語", "個数の数え方", "略語として扱わない語")
  for name in names:
    if name not in sections:
      exitWithError(f"用語辞書に「## {name}」の節がない: {TERMINOLOGY_FILE}")
  terms = []
  for row in tableRows(sections[names[0]]):
    words, replacements = codeWords(row[0]), codeWords(row[1])
    if len(words) != 1 or len(replacements) != 1:
      exitWithError(f"用語辞書の行の書式が誤っている: {' | '.join(row)}")
    terms.append({
      "word": words[0], "replacement": replacements[0],
      "exclusions": codeWords(row[2]), "note": row[3] if len(row) > 3 else "",
    })
  return {
    # 長い語から調べ，「プロットする」を「プロット」より優先する
    "terms": sorted(terms, key=lambda term: -len(term["word"])),
    "variants": [(codeWords(row[0]), codeWords(row[1]), row[2]) for row in tableRows(sections[names[1]])],
    "counters": {codeWords(row[0])[0]: codeWords(row[1])[0] for row in tableRows(sections[names[2]])},
    "notAbbreviations": set(codeWords(sections[names[3]])),
  }


def termPattern(word: str) -> str:
  """語の正規表現を作る．抽出時に入る空白を許し，英字の語は単語の途中に当てない．"""
  body = " ?".join(re.escape(char) for char in word)
  if re.match(r"[A-Za-z]", word):
    body = r"(?<![A-Za-z])" + body
  if re.search(r"[A-Za-z]$", word):
    body += r"(?![A-Za-z])"
  return body


# ---------------------------------------------------------------- 句読点


HALF_WIDTH_COMMA = re.compile(r"(?<=[ぁ-んァ-ヶー一-龥々）」])[ ]?,|(?<=[A-Za-z0-9)\]]),(?= ?[ぁ-んァ-ヶ一-龥])")
HALF_WIDTH_PERIOD = re.compile(r"(?<=[ぁ-んァ-ヶー一-龥々）」])[ ]?\.(?![0-9A-Za-z])")
PUNCTUATION_RULES = (
  ("、", re.compile("、"), "，"), ("。", re.compile("。"), "．"),
  ("半角カンマ", HALF_WIDTH_COMMA, "，"), ("半角ピリオド", HALF_WIDTH_PERIOD, "．"),
)


def checkPunctuation(pages: list[PageText], replaceAll: list[str]) -> list[dict]:
  """全角の「，」「．」以外の句読点を探す．多いときは各ページの最初の1つだけに印を付ける．"""
  findings: list[dict] = []
  for name, pattern, replacement in PUNCTUATION_RULES:
    hits = [(page, match) for page in pages for match in pattern.finditer(page.flow)
            if not isMathRange(page, match.start(), match.end())]
    isMany = len(hits) > PUNCTUATION_LIMIT
    if isMany:
      replaceAll.append(f"「{name}」→「{replacement}」（{len(hits)}か所）")
    markedPages: set[int] = set()
    for page, match in hits:
      if isMany and page.number in markedPages:
        continue
      markedPages.add(page.number)
      comment = "句読点は全角の「，」「．」に統一する．" + ("資料全体で置き換える．" if isMany else "")
      appendFinding(findings, findingAt(
        page, match.start(), match.end(), "句読点", "D1", comment, suggestion=replacement,
      ))
  return findings


def isMathRange(page: PageText, start: int, end: int) -> bool:
  """範囲に数式用フォントの文字があるかどうかを返す．"""
  return any(page.chars[index].isMath for index in page.flowRangeToChars(start, end))


# ---------------------------------------------------------------- 文体


SA_GODAN = "示表写移残施隠消流戻通返崩促費渡壊起押外離記課話出為成直倒指増減満離逃落探刺冒汚貸脅鳴"
ICHIDAN_KANJI = "得見着経寝似煮用"
# 語尾 → 活用形
VERB_TAILS = (
  ("たい", "dict"), ("てい(?:る|ます)", "dict"), ("ていた", "past"), ("ていない", "neg"), ("てい", "renyo"),
  ("る", "dict"), ("た", "past"), ("て", "te"), ("ない", "neg"), ("ず", "zu"), ("れば", "ba"), ("", "renyo"),
)
TAIL_PATTERN = r"(?P<tail>たい(?![てたるま])|てい(?:る|ます|た|ない)|てい(?![くきけこ])|る|た|て|ない|ず|れば|)"
CONJUGATIONS = {
  "sahen": dict(dict="する", past="した", te="して", neg="しない", zu="せず", ba="すれば", renyo="し"),
  "ichidan": dict(dict="る", past="た", te="て", neg="ない", zu="ず", ba="れば", renyo=""),
  "さ": dict(dict="す", past="した", te="して", neg="さない", zu="さず", ba="せば", renyo="し"),
  "わ": dict(dict="う", past="った", te="って", neg="わない", zu="わず", ba="えば", renyo="い"),
  "か": dict(dict="く", past="いた", te="いて", neg="かない", zu="かず", ba="けば", renyo="き"),
  "が": dict(dict="ぐ", past="いだ", te="いで", neg="がない", zu="がず", ba="げば", renyo="ぎ"),
  "た": dict(dict="つ", past="った", te="って", neg="たない", zu="たず", ba="てば", renyo="ち"),
  "ば": dict(dict="ぶ", past="んだ", te="んで", neg="ばない", zu="ばず", ba="べば", renyo="び"),
  "ま": dict(dict="む", past="んだ", te="んで", neg="まない", zu="まず", ba="めば", renyo="み"),
  "ら": dict(dict="る", past="った", te="って", neg="らない", zu="らず", ba="れば", renyo="り"),
}
OKURIGANA = r"[えけせてねへめれげぜでべいきしちひみりぎじびらやわ]"
STEM = rf"(?P<stem>(?:{WORD}{{1,6}}(?:[りきいえけみびち]{WORD})?{OKURIGANA}?|みな|もたら)?)"

CAUSATIVE = re.compile(rf"{STEM}させ(?:られ)?{TAIL_PATTERN}")
PASSIVE_SA = re.compile(rf"{STEM}され(?!ど){TAIL_PATTERN}")
# 語幹の直後に来る「を」「に」などは助詞なので，語幹に含めない
NOT_PARTICLE = r"(?![をにではがとのもへ])"
COMPOUND_HEAD = r"(?:[一-龥々][いきりちみえけ])?"
PASSIVE_RA = re.compile(rf"(?P<stem>(?:{COMPOUND_HEAD}[一-龥々]{{1,2}}(?:{NOT_PARTICLE}[ぁ-ん][ぁ-ん]{{0,2}}?)?)?)られ{TAIL_PATTERN}")
PASSIVE_GODAN = re.compile(
  rf"(?P<stem>[一-龥々](?:[りきいえけみびち]?[一-龥々])?)(?P<row>[わかがたばま])れ{TAIL_PATTERN}"
)
PROGRESSIVE_SHI = re.compile(rf"{STEM}してい(?P<tail>る|た|ない|ます|て|れば|(?=[，．、。]))")
PROGRESSIVE = re.compile(
  r"(?:[一-龥々]{1,2}(?:(?![をにはがとのもへ])[ぁ-ん][ぁ-ん]?)?|(?![をにではがとのへ])[ぁ-ん]{2,3}?)[てで]い(?:る|た|ない|ます)"
)
CONTINUOUS_ORI = re.compile(r"(?P<stem>[一-龥々]{1,3}[ぁ-ん]?|[一-龥々]{0,3})(?P<verb>し|[べげえけせれねめ])ており(?=[，、,])")
MUST = re.compile(r"(?P<head>[でし]?)なければならない")
MUST_SUGGESTIONS = {"で": "である必要がある", "し": "する必要がある"}
# 「K を 5 に選んでいる」「K は 5 である」のように，変数の値を言葉で述べる書き方
VALUE_IN_WORDS = re.compile(
  r"(?<![A-Za-z0-9])(?P<name>[A-Za-z]) ?(?:を ?(?P<chosen>[0-9]+(?:\.[0-9]+)?) ?に(?P<verb>選んでいる|選んでおり|選んだ|選ぶ|選び|する|して|し(?=，))"
  r"|[はが] ?(?P<stated>[0-9]+(?:\.[0-9]+)?) ?で(?P<copula>ある|あり))"
)
VALUE_VERBS = {"選んでいる": "とする", "選んだ": "とした", "選ぶ": "とする", "する": "とする", "して": "として"}
QUESTION = re.compile(r"の?だろうか")
EXPRESSIBLE = re.compile(r"表せる(?!か)")
ABLE_PHRASE = re.compile(rf"{KANA_KANJI}{{1,3}}ことができ(?:る|た|ない|ます|，)")

# 受動でも使役でもない語（自動詞など）
NOT_PASSIVE = re.compile(r"分かれ|別かれ|生まれ|恵まれ")
# 状態を表す決まった言い方
FIXED_PASSIVE = re.compile(r"(?:知|限)られた")
FIXED_PROGRESSIVE = re.compile(r"^(?:似て|優れて)")

STYLE_COMMENTS = {
  "A1": "受動態を避けて能動態にする．助詞も合わせて直す．",
  "A2": "進行形を避けて現在形にする．",
  "A3": "使役を避ける．助詞も合わせて直す．",
  "A4": "可能の言い方を短くする．できることを強調しないなら，「〜する」と言い切る．",
  "A7": "読み手への呼びかけや問いかけを避けて言い切る．",
  "A10": "意味を足さない文末を削り，言い切る．",
  "A13": "「〜する必要がある」にするか，言い切る．",
  "E12": "変数の値は，言葉でなく等式で書く．TeX では $ $ の中に「=」まで入れる．",
}
UNDERSTOOD_PHRASE = re.compile(r"ことが(?:わか|分か)る")


def tailForm(tail: str) -> str:
  """語尾から活用形の名前を返す．"""
  for pattern, form in VERB_TAILS:
    if re.fullmatch(pattern, tail):
      return form
  return "dict"


def activeSuggestion(stem: str, kind: str, form: str) -> str:
  """能動・現在の形を作る．語幹がわからないときは空文字を返す．"""
  if not stem:
    return ""
  if kind == "sa":
    isGodan = bool(re.search(r"[ぁ-ん]$", stem)) or (len(stem) == 1 and stem in SA_GODAN)
    kind = "さ" if isGodan else "sahen"
  elif kind == "causative":
    kind = "ichidan" if re.search(r"[じえけせてねめれげべ]$", stem) else "sahen"
  elif kind == "ra":
    if form == "neg":
      # 「避けられない」のような可能の否定は，「避けない」にすると意味が変わる
      return ""
    isIchidan = bool(re.search(r"[えけせてねめれげべいきしちみりびじ]$", stem)) or stem[-1] in ICHIDAN_KANJI
    kind = "ichidan" if isIchidan else "ら"
    if isIchidan and form == "renyo" and stem[-1] in ICHIDAN_KANJI:
      form = "te"
  return stem + CONJUGATIONS[kind][form]


def checkStyle(page: PageText) -> list[dict]:
  """受動態，進行形，使役，回りくどい可能表現の候補を探す．"""
  findings: list[dict] = []
  used: list[tuple[int, int]] = []

  def add(match: re.Match, rule: str, category: str, suggestion: str, **fields) -> None:
    span = match.span()
    if any(span[0] < end and start < span[1] for start, end in used):
      return
    used.append(span)
    appendFinding(findings, findingAt(
      page, *span, category, rule, STYLE_COMMENTS[rule], suggestion=suggestion, **fields,
    ))

  def suggest(match: re.Match, kind: str) -> str:
    return activeSuggestion(match.group("stem"), kind, tailForm(match.group("tail")))

  for match in VALUE_IN_WORDS.finditer(page.flow):
    value, ending = match["chosen"], VALUE_VERBS.get(match["verb"], "とし")
    if value is None:
      value, ending = match["stated"], "で" + match["copula"]
    add(match, "E12", "変数の値", f"{match['name']}={value}{ending}")
  for match in MUST.finditer(page.flow):
    add(match, "A13", "強い義務の言い方", MUST_SUGGESTIONS.get(match["head"], ""), severity="low")
  for match in QUESTION.finditer(page.flow):
    add(match, "A7", "問いかけ", "")
  for match in UNDERSTOOD_PHRASE.finditer(page.flow):
    add(match, "A10", "冗長な文末", "", type="strikeout")
  for match in EXPRESSIBLE.finditer(page.flow):
    add(match, "A4", "可能の「表せる」", "表す", severity="low")
  for match in ABLE_PHRASE.finditer(page.flow):
    add(match, "A4", "冗長な可能表現", "")
  for match in CAUSATIVE.finditer(page.flow):
    # 「〜させたい」という願望は，言い切りに直すと意味が変わるので，修正案を出さない
    isWish = match.group("tail") == "たい"
    add(match, "A3", "使役", "" if isWish else suggest(match, "causative"))
  for match in PASSIVE_SA.finditer(page.flow):
    isAppeal = match.group("tail") == "たい"
    add(match, *(("A7", "呼びかけ") if isAppeal else ("A1", "受動態")), suggest(match, "sa"))
  for match in PASSIVE_GODAN.finditer(page.flow):
    if not NOT_PASSIVE.search(match.group()):
      add(match, "A1", "受動態", suggest(match, match.group("row")))
  for match in PASSIVE_RA.finditer(page.flow):
    if not FIXED_PASSIVE.search(match.group()):
      add(match, "A1", "受動態", suggest(match, "ra"))
  for match in CONTINUOUS_ORI.finditer(page.flow):
    add(match, "A2", "進行形", match.group("stem") + match.group("verb"))
  for match in PROGRESSIVE_SHI.finditer(page.flow):
    add(match, "A2", "進行形", suggest(match, "sa"))
  for match in PROGRESSIVE.finditer(page.flow):
    if not FIXED_PROGRESSIVE.search(match.group()):
      add(match, "A2", "進行形", "")
  return findings


AUXILIARY_KANJI = (
  (re.compile(r"(?<![保維支所堅把])持(?=[つちたっ])"), "もつ", "補助動詞はひらがなで書く．"),
  (re.compile(r"(?<=[ぁ-ん])時(?=[ぁ-ん，．、。,])"), "とき", "形式名詞はひらがなで書く．"),
)


def checkAuxiliaryKanji(page: PageText) -> list[dict]:
  """ひらがなで書く「持つ」「時」を探す．"""
  findings: list[dict] = []
  for pattern, reading, comment in AUXILIARY_KANJI:
    for match in pattern.finditer(page.flow):
      end = match.end()
      suggestion = reading
      if reading == "もつ":
        end += 1
        suggestion = "も" + page.flow[match.end()]
      appendFinding(findings, findingAt(
        page, match.start(), end, "漢字の補助動詞", "A5", comment, suggestion=suggestion,
      ))
  return findings


# ---------------------------------------------------------------- 用語と個数


def checkTerms(pages: list[PageText], terminology: dict, replaceAll: list[str]) -> list[dict]:
  """用語辞書の語を探す．"""
  findings: list[dict] = []
  used: dict[int, list[tuple[int, int]]] = {page.number: [] for page in pages}
  for term in terminology["terms"]:
    count = 0
    exclusions = [re.compile(termPattern(word)) for word in term["exclusions"]]
    for page in pages:
      protected = [match.span() for pattern in exclusions for match in pattern.finditer(page.flow)]
      for match in re.finditer(termPattern(term["word"]), page.flow):
        start, end = match.span()
        if any(low <= start and end <= high for low, high in protected):
          continue
        if any(start < high and low < end for low, high in used[page.number]):
          continue
        used[page.number].append((start, end))
        count += 1
        comment = f"「{term['replacement']}」に統一する．" + (f"（{term['note']}）" if term["note"] else "")
        appendFinding(findings, findingAt(
          page, start, end, "用語", "B1", comment, suggestion=term["replacement"],
        ))
    if count >= REPLACE_ALL_LIMIT:
      replaceAll.append(f"「{term['word']}」→「{term['replacement']}」（{count}か所）")
  return findings


def checkCounters(page: PageText, terminology: dict) -> list[dict]:
  """個数や本数を表す算用数字を探す．"""
  findings: list[dict] = []
  counters = terminology["counters"]
  names = "|".join(sorted(counters, key=len, reverse=True))
  # 直前が数字，英字，演算子なら，数式の一部とみなす．「第2回」は checkOrdinals が扱う
  pattern = re.compile(rf"(?<!第)(?<!第 )(?<![0-9A-Za-z.,/=+×−\-^)])(?P<number>10|[1-9]) ?(?P<counter>{names})")
  for match in pattern.finditer(page.flow):
    before = page.flow[:match.start()]
    # 「図2.3 2値信号」「2.3.1 2値信号」のような，番号の後の見出しは数式とみなさない
    isHeading = re.search(r"(?<![0-9A-Za-z.])[0-9]+(?:\.[0-9]+)+ $", before)
    if re.search(r"[A-Za-z0-9=+×−\-<>≤≥] $", before) and not isHeading:
      continue
    number, counter = match.group("number"), match.group("counter")
    # 縦に組んだ分数や根号の下の「2 倍」は，数式の一部とみなす
    if counter == "倍" and re.search(r"[0-9√/]\s*$", before):
      continue
    # 代数の「2元の体」は，二値とは別の用語である
    if counter == "元" and re.match(r" ?の? ?体", page.flow[match.end():]):
      continue
    isTen = number == "10"
    suggestion = KANJI_NUMBERS[number] + (counter if isTen and counter != "つ" else "" if isTen else counters[counter])
    appendFinding(findings, findingAt(
      page, *match.span(), "個数の表記", "B4", "個数や本数は漢数字で書く．", suggestion=suggestion,
    ))
  return findings


# 章，節，図表などの番号は，参照先と同じ算用数字のままにする
ORDINAL = re.compile(r"第 ?(?P<number>10|[1-9])(?![0-9.]| ?[章節版部巻図表式])")
FRACTION = re.compile(r"(?<![0-9.])(?P<lower>10|[1-9]) ?分の ?(?P<upper>10|[1-9])(?![0-9.])")
# ビットは単位として扱うので，前の数は算用数字にする．「単一ビット」の「一」は数ではない
BIT_COUNT = re.compile(r"(?<![単同唯統第一二三四五六七八九十])(?P<number>[一二三四五六七八九十]) ?ビット")


def checkOrdinals(page: PageText) -> list[dict]:
  """順序と分数の算用数字と，「ビット」の前の漢数字を探す．"""
  suggestions = (
    (ORDINAL, lambda match: "第" + KANJI_NUMBERS[match["number"]]),
    (FRACTION, lambda match: f"{KANJI_NUMBERS[match['lower']]}分の{KANJI_NUMBERS[match['upper']]}"),
  )
  arabic = {kanji: number for number, kanji in KANJI_NUMBERS.items()}
  findings: list[dict] = []
  for pattern, suggest in suggestions:
    for match in pattern.finditer(page.flow):
      appendFinding(findings, findingAt(
        page, *match.span(), "個数の表記", "B4", "言葉として使う数は漢数字で書く．", suggestion=suggest(match),
      ))
  for match in BIT_COUNT.finditer(page.flow):
    appendFinding(findings, findingAt(
      page, *match.span(), "個数の表記", "B4", "単位の「ビット」に付く数は算用数字で書く．",
      suggestion=f"{arabic[match['number']]} ビット",
    ))
  return findings


SECTION_ITEM = re.compile(r"(?<![0-9.])(?P<number>[0-9]+(?:\.[0-9]+)+) ?項")


def checkSectionNames(page: PageText) -> list[dict]:
  """「3.2.2項」のように，節を「項」と呼んでいる箇所を探す．"""
  findings: list[dict] = []
  for match in SECTION_ITEM.finditer(page.flow):
    appendFinding(findings, findingAt(
      page, *match.span(), "用語", "B1", "参照先は「節」と呼ぶ．", suggestion=f"{match['number']}節",
    ))
  return findings


# 欧文の範囲や複合語に使う短いダッシュ（–）は対象にしない
DASH = re.compile(r"[―—─]+")
# キャプションに並べた訳語「（Input: 入力，Output: 出力）」．略語のスペルアウトは右側が英語なので当たらない
TRANSLATION_LIST = re.compile(r"[（(][A-Z][A-Za-z \-]{3,}[:：] ?[ぁ-んァ-ヶ一-龥][^（）()]*[）)]|図中の英[文語]の訳")
EQUATION_REST = re.compile(
  r"^(?:となる|になる|であ[るり]|でなければ|と[表書]|で[表与]|と定義|を[得用]|が[得使成]|[とに]等し|は[，、]|および|または)"
)


def checkDashes(page: PageText) -> list[dict]:
  """挿入句に使っているダッシュを探す．"""
  findings: list[dict] = []
  for match in DASH.finditer(page.flow):
    # 表の空欄を表す「—」は，前後に和文が続かない（前の行の句点につながって取り出されることがある）
    before = page.flow[max(0, match.start() - 1):match.start()].strip("．。")
    isInSentence = CJK_CHAR.search(before + page.flow[match.end():match.end() + 1])
    if isInSentence and not isMathRange(page, *match.span()):
      appendFinding(findings, findingAt(
        page, *match.span(), "ダッシュ", "D14", "ダッシュで語句を挟まない．括弧に入れるか，文を分ける．",
      ))
  return findings


def checkTranslationLists(page: PageText) -> list[dict]:
  """図の訳語を，図の外に並べている箇所を探す．"""
  findings: list[dict] = []
  for match in TRANSLATION_LIST.finditer(page.flow):
    appendFinding(findings, findingAt(
      page, *match.span(), "図の訳語", "F15", "図の訳語は図の中に書き込み，キャプションや本文には並べない．", type="strikeout",
    ))
  return findings


def checkSplitSentences(page: PageText) -> list[dict]:
  """別行の式を挟んで，1つの文が前後に分かれている箇所を探す．"""
  findings: list[dict] = []
  rows = pdf_text.visualLines(page)
  for previous, row in zip(rows, rows[1:]):
    mathCount = sum(page.chars[index].isMath for index in previous.indexes)
    isEquation = not CJK_CHAR.search(previous.text) and (mathCount >= 2 or "=" in previous.text)
    match = EQUATION_REST.match(row.text)
    if not isEquation or not match:
      continue
    indexes = sorted(row.indexes[:match.end()])
    finding = makeFinding(
      "式を挟む文", "E10",
      "式を文の途中に挟まない．式の前で文を切り，式の後は新しい文で始める．式と式をつなぐ「および」などは書かない．",
      page=page.number, **pdf_text.describeChars(page, indexes),
    )
    finding["_order"] = indexes[0]
    findings.append(finding)
  return findings


# 字下げの量は，文字の大きさの何倍かで測る．これより大きいずれは，中央ぞろえや箇条書きとみなす
INDENT_MIN = 0.6
INDENT_MAX = 1.6
# 左端の位置は，これより長い和文の行だけから決める
BODY_LINE_LENGTH = 25


def bodyLeft(pages: list[PageText]) -> int | None:
  """本文の左端の位置を返す．"""
  positions = Counter(
    round(row.bbox[0]) for page in pages for row in pdf_text.visualLines(page)
    if len(row.text) > BODY_LINE_LENGTH and CJK_CHAR.search(row.text)
  )
  return positions.most_common(1)[0][0] if positions else None


def checkIndents(pages: list[PageText]) -> list[dict]:
  """別行の式のすぐ後で，字下げしている行を探す．"""
  findings: list[dict] = []
  left = bodyLeft(pages)
  if left is None:
    return findings
  for page in pages:
    rows = pdf_text.visualLines(page)
    for previous, row in zip(rows, rows[1:]):
      isEquation = not CJK_CHAR.search(previous.text) and (
        "=" in previous.text or any(page.chars[index].isMath for index in previous.indexes)
      )
      indent = (row.bbox[0] - left) / row.size
      isItem = re.match(r"[(（•・]|[0-9]+[.．)]", row.text)
      if not isEquation or isItem or not CJK_CHAR.search(row.text) or not INDENT_MIN < indent < INDENT_MAX:
        continue
      indexes = sorted(row.indexes[:2])
      finding = makeFinding(
        "字下げ", "G1",
        "式のすぐ後の行は字下げしない（TeX では，式の後の空行を消すか \\noindent を付ける）．原著で段落が変わるところなら，このままでよい．",
        page=page.number, **pdf_text.describeChars(page, indexes),
      )
      finding["_order"] = indexes[0]
      findings.append(finding)
  return findings


QUOTED = re.compile(r"「[^「」\n]{1,20}」")
DOUBLE_QUOTED = re.compile(r"“(?P<inner>[^“”\n]{1,80})”")
# 英語の3語以上は，文献の題名とみなす
TITLE_WORDS = 3
# 直後の式を番号で指していない書き方
UNNUMBERED_REFERENCE = re.compile(r"次式|次のように(?=表|書[きくけ]|定義)|次で(?=与|表)")
# 本文の立体の英字1字．「付録A」「5 V」「A/D」「NRZ-L」のような記号や単位は除く
UPRIGHT_VARIABLE = re.compile(
  r"(?<![A-Za-z0-9\-])(?<![0-9] )(?<![録種型級表図章節][ ])(?<![録種型級表図章節/])(?P<name>[A-Za-z])"
  r"(?= ?[ぁ-んァ-ヶ一-龥]|/[0-9])"
)
# 本文で変数でなく名前として使う文字（I 成分，Q 成分など）
CHANNEL_NAMES = {"I", "Q"}
# 「T s」のように，変数の後ろに置く単位
UNIT_NAMES = set("sVWJKmA")
SLANTED_FONT = re.compile(r"Ital|Obli|Slant|CMTI|SFTI|TI[0-9]", re.I)
BOLD_FONT = re.compile(r"Bold|-Bo|CMBX|SFBX|SFRB|BX[0-9]", re.I)
FIGURE_FONT = re.compile(r"Hira|Helvetica|Arial", re.I)


def checkQuotes(page: PageText) -> list[dict]:
  """強調に使っている引用符とかぎ括弧を探す．"""
  findings: list[dict] = []
  for match in DOUBLE_QUOTED.finditer(page.flow):
    inner = match["inner"]
    if inner.isascii() and len(inner.split()) >= TITLE_WORDS:
      continue
    appendFinding(findings, findingAt(page, *match.span(), "引用符", "D6", "“ ” を外す．"))
  for match in QUOTED.finditer(page.flow):
    appendFinding(findings, findingAt(
      page, *match.span(), "引用符", "D10",
      "強調のかぎ括弧を外す．“ ” にも置き換えない．", severity="low",
    ))
  return findings


def checkEquationReferences(page: PageText) -> list[dict]:
  """式を番号でなく「次式」などで指している箇所を探す．"""
  findings: list[dict] = []
  for match in UNNUMBERED_REFERENCE.finditer(page.flow):
    appendFinding(findings, findingAt(
      page, *match.span(), "式の指し方", "D13",
      f"「{match.group()}」でなく，式番号で示す（例：式(2.3)で表す）．式に番号がなければ付ける．",
    ))
  return findings


def checkUprightVariables(page: PageText) -> list[dict]:
  """本文の中で立体になっている1文字の変数を探す．"""
  findings: list[dict] = []
  for match in UPRIGHT_VARIABLE.finditer(page.flow):
    indexes = page.flowRangeToChars(*match.span("name"))
    if not indexes or match.group("name") in CHANNEL_NAMES:
      continue
    char = page.chars[indexes[0]]
    isUnit = match.group("name") in UNIT_NAMES and indexes[0] > 0 and any(
      page.chars[index].isMath for index in range(max(0, indexes[0] - 2), indexes[0])
    )
    if isUnit or char.isMath or any(kind.search(char.font) for kind in (SLANTED_FONT, BOLD_FONT, FIGURE_FONT)):
      continue
    appendFinding(findings, findingAt(
      page, *match.span("name"), "変数の書体", "E9", "変数なら斜体にする．TeX では $ $ で囲む．",
    ))
  return findings


def checkVariants(pages: list[PageText], terminology: dict) -> list[dict]:
  """添削者によって揺れる語が，同じ資料の中で混ざっていないかを調べる．"""
  findings: list[dict] = []
  for wordsA, wordsB, question in terminology["variants"]:
    hitsA, hitsB = (
      [(page, match) for page in pages for word in words for match in re.finditer(termPattern(word), page.flow)]
      for words in (wordsA, wordsB)
    )
    if not hitsA or not hitsB:
      continue
    page, match = min(hitsA, hitsB, key=len)[0]
    comment = (
      f"「{'／'.join(wordsA)}」（{describePages(hitsA)}）と「{'／'.join(wordsB)}」（{describePages(hitsB)}）が"
      f"混ざっている．どちらかに統一する．確認：{question}．"
    )
    appendFinding(findings, findingAt(page, *match.span(), "用語の混在", "B3", comment))
  return findings


def describePages(hits: list) -> str:
  """「p.1，3 に4か所」の形で，出てくるページを示す．"""
  numbers = sorted({page.number for page, _ in hits})
  return f"p.{'，'.join(map(str, numbers))} に{len(hits)}か所"


# ---------------------------------------------------------------- 略語


# 「vol. IT10」のような文献の巻号と，「C = AB」のような積は略語とみなさない
ABBREVIATION = re.compile(r"(?<![A-Za-z0-9])(?<!vol\. )(?<!=)(?<!= )[A-Z]{2,}[A-Z0-9]*(?![A-Za-z0-9])")
ENGLISH = r"[A-Za-z][A-Za-z0-9 \-/,'’&]*[A-Za-z0-9]"
ENGLISH_NOTE = re.compile(rf"(?<=[ぁ-んァ-ヶー一-龥々]) ?[（(] ?(?P<english>{ENGLISH}) ?[）)]")


def isPlainWord(page: PageText, start: int, end: int) -> bool:
  """数式の変数や添字ではなく，同じ書体と大きさで書かれた語かどうかを返す．"""
  chars = [page.chars[index] for index in page.flowRangeToChars(start, end)]
  if any(char.isMath for char in chars):
    return False
  return len({(char.font, round(char.size)) for char in chars}) == 1


def collectAbbreviations(pages: list[PageText], terminology: dict) -> dict[str, list[tuple[PageText, re.Match]]]:
  """本文に出てくる略語と，その出現箇所を順番に集める．図の中の文字は，スペルアウトが要らないので数えない．"""
  result: dict[str, list] = {}
  for page in pages:
    for match in ABBREVIATION.finditer(page.flow):
      name = match.group()
      isInFigure = any(FIGURE_FONT.search(page.chars[index].font) for index in page.flowRangeToChars(*match.span()))
      if name not in terminology["notAbbreviations"] and not isInFigure and isPlainWord(page, *match.span()):
        result.setdefault(name, []).append((page, match))
  return result


SECTION_HEADING = re.compile(r"^[0-9]+(?:\.[0-9]+)+\.?[^0-9.].*[^，．]$")
HEADING_LENGTH_MAX = 30


def headingIndexes(page: PageText) -> set[int]:
  """「2.1.3 …」のような節の見出しにある文字の番号を返す．"""
  return {
    index for row in pdf_text.visualLines(page)
    if len(row.text) <= HEADING_LENGTH_MAX and SECTION_HEADING.match(row.text) for index in row.indexes
  }


def findDefinitions(pages: list[PageText], name: str) -> list[dict]:
  """略語のスペルアウトを，書式の正しいものと崩れたものに分けて探す．"""
  escaped = re.escape(name)
  japanese = rf"(?P<japanese>{WORD}[一-龥々ァ-ヶー0-9]*)?"
  correct = re.compile(rf"{japanese} ?[（(] ?{escaped} ?[:：] ?(?P<english>{ENGLISH}) ?[）)]")
  broken = re.compile(
    rf"{japanese} ?[（(] ?(?:(?P<english>{ENGLISH}) ?[;；,，:：/] ?{escaped}|{escaped} ?[;；,，/、] ?(?P<english2>{ENGLISH})) ?[）)]"
    rf"|{escaped} ?[（(] ?(?P<english3>[A-Za-z][a-z]+[ \-]{ENGLISH}) ?[）)]"
  )
  definitions = []
  for page in pages:
    headings = headingIndexes(page)
    for pattern, isCorrect in ((correct, True), (broken, False)):
      for match in pattern.finditer(page.flow):
        groups = match.groupdict()
        english = groups.get("english") or groups.get("english2") or groups.get("english3") or ""
        # 「（TDM/TDMA）」のように略語だけを並べた括弧は，スペルアウトではない
        if not isCorrect and not re.search(r"[a-z]{2,}", english):
          continue
        start, japaneseName = match.start(), groups.get("japanese") or ""
        # 本文の直前にある見出しの語が，日本語名の頭につながって読まれることがあるので外す
        while japaneseName and headings.intersection(page.flowRangeToChars(start, start + 1)):
          start, japaneseName = start + 1, japaneseName[1:]
        definitions.append({
          "page": page, "span": (start, match.end()), "correct": isCorrect,
          "japanese": japaneseName, "english": english,
        })
  return sorted(definitions, key=lambda item: (item["page"].number, item["span"][0]))


def crossesPage(page: PageText, name: str) -> bool:
  """スペルアウトの括弧が，ページの終わりで閉じずに次のページへ続いているかを返す．"""
  return re.search(rf"[（(] ?{re.escape(name)} ?[:：] ?[A-Za-z][^（()）]*$", page.flow) is not None


def titleCase(english: str) -> str:
  """英語の正式名称の各語を大文字で始める．"""
  small = {"of", "and", "the", "to", "for", "in", "on", "per", "by"}
  words = re.split(r"([ \-/]+)", re.sub(r"\s+", " ", english).strip())
  return "".join(word if word in small else word[:1].upper() + word[1:] for word in words)


def checkAbbreviations(pages: list[PageText], terminology: dict) -> list[dict]:
  """略語の初出，書式，2回目以降の表記を調べる．"""
  findings: list[dict] = []
  abbreviations = collectAbbreviations(pages, terminology)
  allDefinitions = {name: findDefinitions(pages, name) for name in abbreviations}
  japaneseNames = {items[0]["japanese"] for items in allDefinitions.values() if items}
  for name, uses in abbreviations.items():
    definitions = allDefinitions[name]
    if not definitions:
      page, match = uses[0]
      if crossesPage(page, name):
        continue
      appendFinding(findings, findingAt(
        page, *match.span(), "略語", "C1",
        f"この資料の初出で「日本語（{name}: 英語の正式名称）」とスペルアウトする（前の発表者がスペルアウトしていても必要）．",
        severity="high",
      ))
      continue
    japanese = definitions[0]["japanese"]
    longerNames = [other for other in japaneseNames if japanese and japanese in other and other != japanese]
    findings += checkDefinitions(name, uses, definitions) + checkFullNames(pages, name, definitions[0], longerNames)
  return findings


def checkDefinitions(name: str, uses: list, definitions: list[dict]) -> list[dict]:
  """スペルアウトの位置，書式，重複を調べる．"""
  findings: list[dict] = []
  first = definitions[0]
  usePage, useMatch = uses[0]
  if (usePage.number, useMatch.end()) <= (first["page"].number, first["span"][0]):
    appendFinding(findings, findingAt(
      usePage, *useMatch.span(), "略語", "C1",
      f"p.{first['page'].number} のスペルアウトより前に使っている．初出のここでスペルアウトする．", severity="high",
    ))
  if not first["correct"]:
    appendFinding(findings, findingAt(
      first["page"], *first["span"], "略語", "C3", "スペルアウトは「日本語（略語: English Full Name）」の書式にする．",
      suggestion=f"{first['japanese'] or '日本語'}（{name}: {titleCase(first['english'])}）",
    ))
  for repeated in definitions[1:]:
    appendFinding(findings, findingAt(
      repeated["page"], *repeated["span"], "略語", "C5",
      f"p.{first['page'].number} でスペルアウトしているので，略語だけにする．", suggestion=name,
    ))
  return findings


def checkFullNames(pages: list[PageText], name: str, first: dict, longerNames: list[str]) -> list[dict]:
  """スペルアウトの後に残っている日本語名と英語名を探す．節の見出しは，正式名称のままでよい．

  longerNames は，この日本語名を含む別の略語の日本語名（その一部を別の略語に直さないため）．
  ただし，その別の略語をスペルアウトしている箇所では，先に出た略語を使って短く書く．
  """
  findings: list[dict] = []
  patterns = []
  if len(first["japanese"]) >= 3:
    # 図の訳語の「差動位相偏移変調（DPSK）」のように，略語を添えた名前は対象にしない
    # 「理想低域通過フィルタ」のように前に語が付く場合も拾う．短い名前は別の語の一部になりやすいので拾わない
    isLong = len(first["japanese"]) >= COMPOUND_NAME_LENGTH
    patterns.append(("" if isLong else rf"(?<!{WORD})") + termPattern(first["japanese"]) + rf"(?! ?[（(] ?(?:{re.escape(name)}(?![A-Za-z])|[A-Z]?[a-z]|[A-Z0-9]+ ?[）)]))")
  if " " in first["english"] or "-" in first["english"]:
    patterns.append("(?i:" + termPattern(re.sub(r"\s+", "", first["english"])) + ")")
  for page in pages:
    if page.number < first["page"].number:
      continue
    offset = first["span"][1] if page.number == first["page"].number else 0
    protected = [
      match.span() for longer in longerNames for match in re.finditer(termPattern(longer) + r"(?! ?[（(] ?[A-Z0-9]+ ?[:：])", page.flow)
    ]
    headings = headingIndexes(page)
    for pattern in patterns:
      for match in re.compile(pattern).finditer(page.flow, offset):
        if re.search(rf"{re.escape(name)} ?[:：;；] ?$", page.flow[:match.start()]):
          continue
        if any(low <= match.start() and match.end() <= high for low, high in protected):
          continue
        if headings.intersection(page.flowRangeToChars(*match.span())):
          continue
        appendFinding(findings, findingAt(
          page, *match.span(), "略語", "C2", f"スペルアウトした後は「{name}」に統一する．", suggestion=name,
        ))
  return findings


def checkEnglishNotes(page: PageText) -> list[dict]:
  """略語のない語に付けた英語の併記を探す．"""
  findings: list[dict] = []
  for match in ENGLISH_NOTE.finditer(page.flow):
    english = match.group("english")
    hasWord = re.search(r"[a-z]{4,}", english)
    hasAbbreviation = re.search(r"(?<![A-Za-z])[A-Z]{2,}(?![a-z])", english)
    if hasWord and not hasAbbreviation and not isMathRange(page, *match.span()):
      appendFinding(findings, findingAt(
        page, *match.span(), "不要な英語併記", "C4", "略語のない語には英語を併記しない．", type="strikeout",
      ))
  return findings


# ---------------------------------------------------------------- 参照


def checkReferences(page: PageText) -> list[dict]:
  """未解決の参照と，番号の前で改行した図表の参照を探す．"""
  findings: list[dict] = []
  for match in re.finditer(r"[図表式節章] ?[(（]?\?\?[)）]?", page.flow):
    appendFinding(findings, findingAt(
      page, *match.span(), "未解決の参照", "D9", "参照先が見つからず「??」になっている．もう一度コンパイルし，直らなければラベルを確かめる．", severity="high",
    ))
  for match in re.finditer(r"[図表] ?[0-9]+(?:\.[0-9]+)*", page.flow):
    indexes = [index for index in page.flowRangeToChars(*match.span()) if page.chars[index].text.strip()]
    first, second = page.chars[indexes[0]], page.chars[indexes[1]]
    if first.line != second.line and not pdf_text.isSameRow(first.bbox, second.bbox):
      appendFinding(findings, findingAt(
        page, *match.span(), "参照の改行", "D2",
        f"「{first.text}」と番号の間で改行している．TeX では {first.text}~\\ref{{…}} と書く．",
      ))
  return findings


# 番号の直後が助詞なら，キャプションではなく本文の文
CAPTION_LINE = re.compile(r"^[図表][0-9]+(?:\.[0-9]+)*[a-z]?(?![（(][a-z][）)][にはをのがでともからよへ，．])(?:[（(][a-z][）)])?[^0-9.にはをのがでともからよへ，．].*[^．]．$")


def checkCaptions(page: PageText) -> list[dict]:
  """図表のキャプションの終わりに付いた句点を探す．"""
  findings: list[dict] = []
  rows = pdf_text.visualLines(page)
  margins = bodyMargins(rows, page.width)
  for row in rows:
    if not CAPTION_LINE.match(row.text):
      continue
    # 右端まで続く行は，「図2.3上の点は…」のような本文とみなす
    if margins is not None and row.bbox[0] <= margins[0] + row.size and row.bbox[2] >= margins[1] - row.size * 2:
      continue
    index = max(row.indexes, key=lambda item: page.chars[item].bbox[0])
    finding = makeFinding(
      "キャプション", "D11", "キャプションの終わりに句点を付けない．", type="strikeout", severity="low",
      page=page.number, **pdf_text.describeChars(page, [index]),
    )
    finding["_order"] = index
    findings.append(finding)
  return findings


# ---------------------------------------------------------------- 短い最終行


def bodyMargins(rows: list, pageWidth: float) -> tuple[float, float, float] | None:
  """本文の左端，右端，文字の大きさを求める．本文の行が少ないときは None を返す．"""
  wide = [row for row in rows if row.bbox[2] - row.bbox[0] > pageWidth * 0.6 and len(CJK_CHAR.findall(row.text)) >= 10]
  if len(wide) < 3:
    return None
  lefts = sorted(row.bbox[0] for row in wide)
  rights = sorted(row.bbox[2] for row in wide)
  sizes = sorted(row.size for row in wide)
  middle = len(wide) // 2
  return lefts[middle], rights[middle], sizes[middle]


def checkShortLines(page: PageText) -> list[dict]:
  """段落の最後の行が5文字以下になっている箇所を探す．"""
  findings: list[dict] = []
  rows = pdf_text.visualLines(page)
  margins = bodyMargins(rows, page.width)
  if margins is None:
    return findings
  _, right, size = margins
  for previous, row in zip(rows, rows[1:]):
    isFull = previous.bbox[2] >= right - size * 1.5 and len(CJK_CHAR.findall(previous.text)) >= 8
    isNext = 0 < row.bbox[1] - previous.bbox[1] < size * 2.2
    # 段落の続きなら，前の行の頭か，字下げ1文字分だけ左から始まる
    offset = previous.bbox[0] - row.bbox[0]
    isContinued = -size * 0.5 <= offset <= size * 2.5
    isShort = 1 <= len(row.text) <= SHORT_LINE_LIMIT and re.search(r"[ぁ-ん]$|[ぁ-んァ-ヶー一-龥）)][．。.]$", row.text)
    isSameSize = abs(row.size - size) < 1.5
    # 文が終わった次の行の「解答」などは，段落の続きではなく見出し
    isHeading = previous.text[-1] in "．。." and row.text[-1] not in "．。."
    if isHeading or not (isFull and isNext and isContinued and isShort and isSameSize):
      continue
    indexes = sorted(row.indexes)
    finding = makeFinding(
      "短い最終行", "G2", "段落の最後の行が5文字以下になっている．前の行の言葉か読点を削り，前の行に収める．",
      page=page.number, **pdf_text.describeChars(page, indexes),
    )
    finding["_order"] = indexes[0]
    findings.append(finding)
  return findings


# ---------------------------------------------------------------- 課題の図示


def checkDrawingRequest(document: Document) -> list[dict]:
  """図示の指示があるのに，図が1つも見当たらない課題を探す．"""
  # 本文の「図2.3 に示す」は原著の図を指すことがあるので，画像かキャプションの行があるときだけ図があるとみなす
  hasFigure = any(page.get_images() for page in document.pdf) or any(
    re.match(r"図[0-9.]+(?:\([a-z]\))?[^0-9.にはをのがでとも，．]", row.text)
    for page in document.pages for row in pdf_text.visualLines(page)
  )
  if hasFigure:
    return []
  for page in document.pages:
    match = re.search(r"図示(?=せよ|しなさい|する|し|の)|図で(?:示|説明)", page.flow)
    if match:
      finding = findingAt(
        page, *match.span(), "図示の指示", "F10", "図示を求めているのに図が見当たらない．自分で作った図を入れる．", severity="high",
      )
      return [finding] if finding else []
  return []


# ---------------------------------------------------------------- TeX


def stripTexComment(line: str) -> str:
  """行のコメント（エスケープしていない % から後ろ）を除く．"""
  return re.sub(r"(?<!\\)%.*$", "", line)


def readTex(path: Path) -> str:
  """.tex を文字コードを推定して読む．"""
  try:
    data = path.read_bytes()
  except OSError as error:
    exitWithError(f".tex を読めない: {path}（{error}）")
  for encoding in ("utf-8-sig", "cp932", "euc_jp"):
    try:
      return data.decode(encoding)
    except UnicodeDecodeError:
      continue
  exitWithError(f".tex の文字コードがわからない: {path}")
  return ""


def readTexLines(path: Path, visited: set[Path] | None = None) -> list[tuple[str, int, str]]:
  """.tex と，同じフォルダより下にある \\input 先を，（ファイル名，行番号，本文）の一覧にする．"""
  visited = visited if visited is not None else set()
  visited.add(path.resolve())
  lines: list[tuple[str, int, str]] = []
  for number, raw in enumerate(readTex(path).splitlines(), 1):
    line = stripTexComment(raw)
    lines.append((path.name, number, line))
    for name in re.findall(r"\\(?:input|include)\{([^}]+)\}", line):
      child = path.parent / name
      child = child if child.suffix == ".tex" else child.with_name(child.name + ".tex")
      isInside = path.parent.resolve() in child.resolve().parents
      if isInside and child.is_file() and child.resolve() not in visited:
        lines += readTexLines(child, visited)
  return lines


def texSimilarity(path: Path, pages: list[PageText]) -> float:
  """.tex の和文がPDFにどれだけ含まれるかを0〜1で返す．"""
  haystack = "".join(page.compact for page in pages)
  runs = re.findall(r"[ぁ-んァ-ヶー一-龥]{%d,}" % TEX_SAMPLE_LENGTH, "\n".join(line for _, _, line in readTexLines(path)))
  samples = [run[:TEX_SAMPLE_LENGTH] for run in runs]
  if not samples:
    return 0.0
  return sum(sample in haystack for sample in samples) / len(samples)


def chooseTex(document: Document, texOption: str | None, isDisabled: bool) -> tuple[Path | None, str]:
  """検査に使う .tex を選び，選んだ理由も返す．"""
  if isDisabled:
    return None, "--no-tex の指定により使わない"
  if texOption:
    path = Path(texOption)
    if not path.is_file():
      exitWithError(f".tex が見つからない: {path}")
    return path, "--tex で指定"
  sameName = document.path.with_suffix(".tex")
  if sameName.is_file():
    return sameName, "PDFと同じ名前"
  candidates = sorted(document.path.parent.glob("*.tex"))
  if not candidates:
    return None, "同じフォルダに .tex がない"
  scored = sorted(((texSimilarity(path, document.pages), path) for path in candidates), key=lambda item: -item[0])
  best, path = scored[0]
  second = scored[1][0] if len(scored) > 1 else 0.0
  if best >= TEX_MATCH_MIN and best - second >= TEX_MATCH_MARGIN:
    return path, f"同じフォルダにあり，和文の{best:.0%}がPDFと一致"
  names = "，".join(item.name for item in candidates[:5])
  return None, f"同じフォルダの .tex（{names}）は，PDFとの対応を決められない．使うときは --tex で指定する"


TEX_LINE_RULES = (
  ("D2", "図表の参照", re.compile(r"[図表](?:\s*)\\ref\{"), "図~\\ref{…} のように，番号の前に ~ を入れて改行を防ぐ"),
  ("D3", "式の参照", re.compile(r"式\s*~?\$?[(（]\s*[0-9A-Z]+(?:\.[0-9]+)*[a-z]?\s*[)）]"),
   "この資料の中の式なら，\\label{eq:…} を付けて 式\\eqref{eq:…} で参照する（ほかの範囲の式ならこのままでよい）"),
  ("D3", "式の参照", re.compile(r"式\s*~?[(（]?\s*\\ref\{"), "式\\eqref{…} を使うと，括弧も自動で付く"),
  ("D5", "小見出しの装飾", re.compile(r"\\(?:textbf|textgt|textsf|textcolor\{[^}]*\})\{[^}]*\}\s*[:：]|\\(?:textbf|textgt|textsf)\{[^}]*[:：]\}"),
   "本文と同じ書体にし，コロンでなく句点で区切る"),
  ("H6", "見出し", re.compile(r"^[\s　]*(?:\\noindent\s*)?\\textbf\{[^}]*\}\s*(?:\\\\)?\s*$"),
   "題や見出しは太字にするのでなく，\\section*{…} などの見出しの命令で書く"),
  ("D7", "図への文字の配置", re.compile(r"\\put\s*\("), "訳語は作図ソフトで図に書き込む"),
  ("D8", "改ページ", re.compile(r"\\(?:newpage|clearpage|pagebreak)\b"), "余白ができるなら外し，図の大きさで調整する"),
  ("D1", "句読点", re.compile(r"[、。]"), "全角の「，」「．」に置き換える"),
  ("D15", "単位の前の空白", re.compile(
    # 1文字の単位は，斜体の変数（帯域幅の W など）と紛れるので，立体にする命令の中だけを調べる
    r"[0-9]\$?[ ~]*\$?(?:(?:\\(?:mathrm|text)\{)?(?:dB|[kMG]?Hz|[kMG]?bit/s|ms)(?![A-Za-z])|\\(?:mathrm|text)\{[ ~]*m?[VWJs]\})"
  ),
   "数値と単位の間に \\, を入れる（例：3\\,dB）"),
  ("D11", "キャプション", re.compile(r"\\caption(?:\[[^\]]*\])?\{.*[．。]\s*\}(?=\s*(?:$|\\label))"), "キャプションの終わりに句点を付けない"),
)


# 課題だけで調べる TeX のルール（輪講本編では「解答」などを太字だけの行で書くことがある）
KADAI_TEX_RULES = {"H6"}


def checkTex(path: Path, mode: str) -> list[dict]:
  """TeX の書き方を調べ，ルールごとに1件の付箋にまとめる．"""
  lines = readTexLines(path)
  body = bodyLines(lines)
  findings: list[dict] = []
  for rule, category, pattern, advice in TEX_LINE_RULES:
    if rule in KADAI_TEX_RULES and mode != "kadai":
      continue
    hits = [(name, number, match.group()) for name, number, line in body for match in pattern.finditer(line)]
    if hits:
      findings.append(texNote(rule, category, advice, hits, path))
  definitions = findUnquotedDefinitions(body)
  if definitions:
    findings.append(texNote(
      "D4", "定義の一覧", "原著の定義の一覧なら \\begin{quote} … \\end{quote} で囲む", definitions, path,
    ))
  return findings


def bodyLines(lines: list[tuple[str, int, str]]) -> list[tuple[str, int, str]]:
  """プリアンブルと，マクロの定義の行を除く．"""
  starts = [index for index, (_, _, line) in enumerate(lines) if "\\begin{document}" in line]
  kept = lines[starts[0] + 1:] if starts else lines
  return [item for item in kept if not re.match(r"\s*\\(?:re)?newcommand|\s*\\def\\", item[2])]


def findUnquotedDefinitions(lines: list[tuple[str, int, str]]) -> list[tuple[str, int, str]]:
  """quote 環境の外にある「太字の語＋コロン」の並び（2行以上）を探す．"""
  heading = re.compile(r"^\s*(?:\\item\s*(?:\[[^\]]*\])?\s*)?(?:\\noindent\s*)?\\textbf\{[^}]*\}\s*[:：．]")
  depth = 0
  hits = []
  for name, number, line in lines:
    depth += line.count("\\begin{quote}") - line.count("\\end{quote}")
    match = heading.match(line)
    if match and depth <= 0:
      hits.append((name, number, match.group().strip()))
  return hits if len(hits) >= 2 else []


def texNote(rule: str, category: str, advice: str, hits: list[tuple[str, int, str]], path: Path) -> dict:
  """TeX の指摘を，行番号の一覧つきの付箋にする．"""
  # 和文の TeX は1段落を1行で書くことが多いので，同じ行の同じ書き方は「×3」のようにまとめる
  grouped = list(Counter(hits).items())
  listed = [
    f"{'' if name == path.name else name + ' '}{number}行目 {text}{f' ×{count}' if count > 1 else ''}"
    for (name, number, text), count in grouped[:MAX_LISTED_LINES]
  ]
  rest = sum(count for _, count in grouped[MAX_LISTED_LINES:])
  comment = f"【TeX】{advice}（{len(hits)}か所）．\n" + "\n".join(listed) + (f"\nほか{rest}か所" if rest > 0 else "")
  return makeFinding(category, rule, comment, type="note", source="tex")


# ---------------------------------------------------------------- モードの判定


def detectMode(document: Document) -> tuple[str, str, str]:
  """輪講本編か課題かを判定し，（モード，確からしさ，理由）を返す．"""
  name = document.path.stem
  if re.search(r"kadai|課題|宿題|homework", name, re.I):
    return "kadai", "high", "ファイル名に課題を表す語がある"
  if re.search(r"(?<![\d.])\d+(?:\.\d+)+\s*[-–—~〜_]", name):
    return "rinkou", "high", "ファイル名に節番号の範囲がある"
  firstPage = document.pages[0].compact
  match = re.search(r"(?:今回の|本|この)課題|課題(?:文|[0-9０-９])|宿題", firstPage)
  if match:
    return "kadai", "high", f"1ページ目に「{match.group()}」がある"
  if len(document.pages) <= KADAI_MAX_PAGES:
    return "kadai", "low", f"{len(document.pages)}ページと短い（ほかの手がかりがないので要確認）"
  return "rinkou", "low", "課題を表す語がない（ほかの手がかりがないので要確認）"


# ---------------------------------------------------------------- 全体の処理


def runChecks(document: Document, mode: str, texPath: Path | None) -> list[dict]:
  """すべての検査を行い，ページと位置の順に番号を付けて返す．"""
  terminology = loadTerminology()
  pages = document.pages
  replaceAll: list[str] = []
  findings = checkPunctuation(pages, replaceAll)
  findings += checkTerms(pages, terminology, replaceAll)
  for page in pages:
    findings += checkStyle(page) + checkAuxiliaryKanji(page) + checkCounters(page, terminology)
    findings += checkEnglishNotes(page) + checkReferences(page) + checkShortLines(page)
    findings += checkQuotes(page) + checkUprightVariables(page) + checkCaptions(page)
    findings += checkDashes(page) + checkTranslationLists(page) + checkSplitSentences(page)
    findings += checkOrdinals(page) + checkEquationReferences(page) + checkSectionNames(page)
  findings += checkVariants(pages, terminology)
  findings += checkAbbreviations(pages, terminology) + checkIndents(pages)
  if mode == "kadai":
    findings += checkDrawingRequest(document)
  if replaceAll:
    findings.append(makeFinding(
      "全置換", "B1", "資料全体で検索して置き換える．\n" + "\n".join(replaceAll), type="note",
    ))
  if texPath is not None:
    findings += checkTex(texPath, mode)
  findings.sort(key=lambda item: (item["page"] or 0, item.get("_order", -1)))
  result = []
  for number, finding in enumerate(findings, 1):
    finding.pop("_order", None)
    result.append({"id": f"A{number:03d}", **finding})
  return result


def pageSummary(document: Document) -> list[dict]:
  """目視の手がかりとして，ページごとの画像の数と書体の名前をまとめる．"""
  return [
    {
      "page": page.number + 1,
      "images": len(page.get_images()),
      "fonts": sorted({font[3].split("+")[-1] for font in page.get_fonts()}),
    }
    for page in document.pdf
  ]


def renderPages(document: Document, folder: Path, dpi: int) -> None:
  """全ページを画像にする．"""
  try:
    folder.mkdir(parents=True, exist_ok=True)
    for page in document.pdf:
      page.get_pixmap(dpi=dpi).save(str(folder / f"page-{page.number + 1:02d}.png"))
  except (OSError, RuntimeError) as error:
    exitWithError(f"ページ画像を書き出せない: {folder}（{error}）")


def listFindings(findings: list[dict]) -> str:
  """候補を1行ずつ，前後の文脈つきで書き出す（精査用）．"""
  lines = []
  for finding in findings:
    place = f"p.{finding['page']}" if finding["page"] else "全体"
    if finding["target"]:
      body = f"{finding['context_before']}【{finding['target']}】{finding['context_after']}"
      body += f" → {finding['suggestion']}" if finding["suggestion"] else f" ：{finding['comment']}"
    else:
      body = finding["comment"].replace("\n", " / ")
    lines.append(f"{finding['id']} {place} {finding['rule']} {body}")
  return "\n".join(lines) + "\n"


def writeText(path: Path, text: str) -> None:
  """テキストをファイルに書く．"""
  try:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
  except OSError as error:
    exitWithError(f"書き込めない: {path}（{error}）")


def parseArguments() -> argparse.Namespace:
  """引数を読む．"""
  parser = argparse.ArgumentParser(description="輪講・課題資料のPDFから，添削の候補をJSONで抽出する．")
  parser.add_argument("pdf", help="添削するPDF")
  parser.add_argument("--mode", choices=("auto", "rinkou", "kadai"), default="auto", help="既定は auto（自動判定）")
  parser.add_argument("--tex", help="対応する .tex（省略すると同じフォルダから探す）")
  parser.add_argument("--no-tex", action="store_true", help=".tex を使わない")
  parser.add_argument("--output", "-o", help="JSONの出力先（省略すると標準出力）")
  parser.add_argument("--list", metavar="FILE", help="候補を1行ずつにした精査用の一覧を書き出すファイル")
  parser.add_argument("--render", metavar="DIR", help="全ページの画像を書き出すフォルダ")
  parser.add_argument("--dpi", type=int, default=DEFAULT_DPI, help=f"ページ画像の解像度（既定 {DEFAULT_DPI}）")
  parser.add_argument("--text", metavar="FILE", help="抽出した本文をページごとに書き出すファイル")
  options = parser.parse_args()
  if not MIN_DPI <= options.dpi <= MAX_DPI:
    exitWithError(f"--dpi は {MIN_DPI}〜{MAX_DPI} にする")
  return options


def main() -> int:
  """PDFを検査し，結果を出力する．"""
  options = parseArguments()
  path = Path(options.pdf)
  pdf = pdf_text.openPdf(path)
  document = Document(path, pdf, [pdf_text.readPage(page) for page in pdf])
  if options.render:
    renderPages(document, Path(options.render), options.dpi)
  if options.text:
    writeText(Path(options.text), "\n\n".join(f"===== p.{page.number} =====\n{page.flow}" for page in document.pages))

  mode, confidence, reason = detectMode(document)
  if options.mode != "auto":
    mode, confidence, reason = options.mode, "high", "--mode で指定"
  texPath, texReason = chooseTex(document, options.tex, options.no_tex)
  isScanned = not any(page.compact for page in document.pages)

  result = {
    "schema": SCHEMA_NAME,
    "source": {
      "pdf": str(path), "pages": len(document.pages),
      "tex": str(texPath) if texPath else None, "tex_reason": texReason,
    },
    "mode": mode, "mode_confidence": confidence, "mode_reason": reason,
    "pages": pageSummary(document),
    "findings": runChecks(document, mode, texPath),
  }
  text = json.dumps(result, ensure_ascii=False, indent=2) + "\n"
  if options.output:
    writeText(Path(options.output), text)
  else:
    print(text, end="")

  if options.list:
    writeText(Path(options.list), listFindings(result["findings"]))

  counts = Counter(finding["category"] for finding in result["findings"])
  summary = "，".join(f"{name}{count}" for name, count in counts.most_common()) or "なし"
  print(f"モード: {mode}（{confidence}，{reason}）", file=sys.stderr)
  print(f"TeX: {texPath.name if texPath else 'なし'}（{texReason}）", file=sys.stderr)
  print(f"候補: {len(result['findings'])}件（{summary}）", file=sys.stderr)
  if isScanned:
    print("警告: 文字を抽出できない（スキャン画像のPDF）．自動の検査は働かないので，目視だけで確認する．", file=sys.stderr)
  return 0


if __name__ == "__main__":
  sys.exit(main())
