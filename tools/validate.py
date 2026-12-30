#!/usr/bin/env python3
"""プラグインとスキルの定義ファイルを検証する．

配布前に次を確認する．

- plugin.json と marketplace.json がJSONとして妥当であること
- 必須フィールドが存在し，プラグイン名とバージョンが両者で一致すること
- SKILL.md のフロントマターに name と description があること
- スキル名がディレクトリ名と一致すること
- すべての Markdown から張った相対リンクの先が実在すること
- 同梱スクリプトに実行権限があり，構文エラーがないこと
- スクリプトが使うルールの番号が，すべて rules.md にあること
- メールアドレス，学籍番号，人名，大学名の形をした文字列と，PDFが混入していないこと
- ダミーのPDFをその場で作り，check_correction.py から annotate_pdf.py までを通して，
  検出すべき箇所と検出してはいけない箇所，注釈の種類・色・位置・日本語のコメント，
  元のPDFが変わらないこと，位置が決まらない指摘が付箋になること，誤った入力で止まることを確かめる

実在の氏名などを調べるときは，1行に1語ずつ書いたファイルをリポジトリの外に置き，
環境変数 RINKOU_PRIVATE_TERMS にそのパスを入れて実行する（一覧をリポジトリに置くと，それ自体が漏洩になる）．

使い方:
    python3 tools/validate.py
"""

from __future__ import annotations

import hashlib
import json
import os
import py_compile
import re
import subprocess
import sys
import tempfile
from pathlib import Path

# リポジトリのルート（このファイルの1つ上）
ROOT = Path(__file__).resolve().parent.parent

SKILL_DIR = ROOT / "skills" / "rinkou-correction"
SCRIPTS_DIR = SKILL_DIR / "scripts"
CHECK_SCRIPT = SCRIPTS_DIR / "check_correction.py"
ANNOTATE_SCRIPT = SCRIPTS_DIR / "annotate_pdf.py"
PRIVATE_TERMS_VARIABLE = "RINKOU_PRIVATE_TERMS"

# 検証結果を蓄積する
errors: list[str] = []
warnings: list[str] = []


def fail(message: str) -> None:
  """致命的な問題を記録する．"""
  errors.append(message)


def warn(message: str) -> None:
  """修正が望ましい問題を記録する．"""
  warnings.append(message)


def loadJson(path: Path) -> dict | None:
  """JSONファイルを読み込む．読めない場合はNoneを返す．"""
  if not path.exists():
    fail(f"{path.relative_to(ROOT)} が存在しない")
    return None
  try:
    return json.loads(path.read_text(encoding="utf-8"))
  except json.JSONDecodeError as error:
    fail(f"{path.relative_to(ROOT)} のJSONが不正: {error}")
    return None


def parseFrontmatter(path: Path) -> dict[str, str] | None:
  """SKILL.md 等のYAMLフロントマターを最小限の規則で読み取る．

  外部ライブラリに依存しないため，`key: value` の1行形式のみを扱う．
  """
  if not path.exists():
    fail(f"{path.relative_to(ROOT)} が存在しない")
    return None
  text = path.read_text(encoding="utf-8")
  match = re.match(r"^---\n(.*?)\n---\n", text, re.S)
  if not match:
    fail(f"{path.relative_to(ROOT)} にフロントマターがない")
    return None
  fields: dict[str, str] = {}
  for line in match.group(1).split("\n"):
    if not line.strip() or line.lstrip().startswith("#"):
      continue
    keyValue = re.match(r"^([A-Za-z0-9_-]+):\s*(.*)$", line)
    if keyValue:
      fields[keyValue.group(1)] = keyValue.group(2).strip()
  return fields


def checkPluginManifest() -> str | None:
  """plugin.json を検証し，プラグイン名を返す．"""
  manifest = loadJson(ROOT / ".claude-plugin" / "plugin.json")
  if manifest is None:
    return None
  # name はClaude Codeがプラグインを識別するために必須
  if "name" not in manifest:
    fail("plugin.json に name がない")
    return None
  for field in ("version", "description"):
    if field not in manifest:
      warn(f"plugin.json に {field} がない")
  return manifest["name"]


def checkMarketplace(pluginName: str | None) -> None:
  """marketplace.json を検証する．"""
  marketplace = loadJson(ROOT / ".claude-plugin" / "marketplace.json")
  if marketplace is None:
    return
  for field in ("name", "owner", "plugins"):
    if field not in marketplace:
      fail(f"marketplace.json に {field} がない")
  plugins = marketplace.get("plugins", [])
  if not plugins:
    fail("marketplace.json の plugins が空")
    return
  names = [plugin.get("name") for plugin in plugins]
  manifest = loadJson(ROOT / ".claude-plugin" / "plugin.json") or {}
  versions = {manifest.get("version"), marketplace.get("metadata", {}).get("version"), *(plugin.get("version") for plugin in plugins)}
  if len(versions) != 1:
    fail(f"plugin.json と marketplace.json のバージョンが食い違っている: {sorted(map(str, versions))}")
  if pluginName and pluginName not in names:
    fail(f"marketplace.json に plugin.json と同じ名前 {pluginName} の登録がない")
  for plugin in plugins:
    source = plugin.get("source")
    if source is None:
      fail(f"marketplace.json の {plugin.get('name')} に source がない")
      continue
    # source がリポジトリ内の相対パスなら実在を確認する
    if isinstance(source, str) and source.startswith("."):
      if not (ROOT / source).exists():
        fail(f"marketplace.json の source が存在しない: {source}")


def checkSkills() -> None:
  """skills/ 配下の各スキルを検証する．"""
  skillsDir = ROOT / "skills"
  if not skillsDir.is_dir():
    fail("skills/ ディレクトリがない")
    return
  skillDirs = [path for path in skillsDir.iterdir() if path.is_dir()]
  if not skillDirs:
    fail("skills/ にスキルが1つもない")
    return
  for skillDir in skillDirs:
    skillFile = skillDir / "SKILL.md"
    fields = parseFrontmatter(skillFile)
    if fields is None:
      continue
    # name と description はスキルの読み込み判断に必須
    for field in ("name", "description"):
      if field not in fields:
        fail(f"{skillFile.relative_to(ROOT)} のフロントマターに {field} がない")
    if fields.get("name") and fields["name"] != skillDir.name:
      fail(
        f"スキル名 {fields['name']} がディレクトリ名 {skillDir.name} と一致しない"
      )
    # description が長すぎるとスキル選択の判断材料として扱いにくい
    description = fields.get("description", "")
    if len(description) > 1024:
      warn(f"{skillFile.relative_to(ROOT)} の description が長い（{len(description)}文字）")
    for markdownFile in sorted(skillDir.rglob("*.md")):
      checkSkillLinks(markdownFile)


def checkSkillLinks(skillFile: Path) -> None:
  """スキル内の Markdown の相対リンクと参照パスの実在を確認する．"""
  text = skillFile.read_text(encoding="utf-8")
  base = skillFile.parent
  # Markdownリンクと，コードブロック内の scripts/... 形式の呼び出しを拾う
  targets = set(re.findall(r"\]\((?!https?://)([^)#]+)\)", text))
  targets |= set(re.findall(r"(?:^|\s)(scripts/[\w./-]+)", text, re.M))
  for target in targets:
    if not (base / target).exists():
      fail(f"{skillFile.relative_to(ROOT)} が参照する {target} が存在しない")


def checkScripts() -> None:
  """同梱スクリプトの実行権限と構文を確認する．"""
  for path in sorted(ROOT.glob("skills/*/scripts/*")):
    if not path.is_file():
      continue
    if not os.access(path, os.X_OK):
      fail(f"{path.relative_to(ROOT)} に実行権限がない")
    if path.suffix == ".py":
      try:
        # バイトコードを残さないよう一時ディレクトリへ出力する
        with tempfile.TemporaryDirectory() as tmp:
          py_compile.compile(
            str(path), cfile=str(Path(tmp) / "out.pyc"), doraise=True
          )
      except py_compile.PyCompileError as error:
        fail(f"{path.relative_to(ROOT)} に構文エラー: {error}")
    if path.suffix == ".sh":
      result = subprocess.run(
        ["bash", "-n", str(path)], capture_output=True, text=True
      )
      if result.returncode != 0:
        fail(f"{path.relative_to(ROOT)} に構文エラー: {result.stderr.strip()}")


def checkRepositoryLinks() -> None:
  """README など，スキルの外の Markdown のリンク先を確認する．"""
  for path in sorted(ROOT.glob("*.md")):
    checkSkillLinks(path)


def checkRuleNumbers() -> None:
  """スクリプトと確認表が使うルールの番号が，rules.md の表にあることを確認する．"""
  rules = (SKILL_DIR / "references" / "rules.md").read_text(encoding="utf-8")
  defined = set(re.findall(r"^\| ([A-H]\d+) \|", rules, re.M))
  used = set(re.findall(r'"([A-H]\d{1,2})"', CHECK_SCRIPT.read_text(encoding="utf-8")))
  checklist = (SKILL_DIR / "references" / "visual-checklist.md").read_text(encoding="utf-8")
  used |= set(re.findall(r"(?<![A-Za-z0-9])([A-H]\d{1,2})(?![A-Za-z0-9])", checklist))
  if not used:
    fail("check_correction.py からルールの番号を読み取れない")
  for number in sorted(used - defined):
    fail(f"ルール {number} が rules.md にない")


# ---------------------------------------------------------------- 個人情報


PRIVATE_PATTERNS = (
  ("メールアドレス", re.compile(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9-]+(?:\.[A-Za-z0-9-]+)+")),
  ("大学のドメイン", re.compile(r"[A-Za-z0-9-]+\.ac\.jp")),
  ("学籍番号", re.compile(r"(?<![A-Za-z0-9])(?:[A-Za-z]\d{7}[A-Za-z]{0,2}|\d{2}[A-Z]\d{4,5})(?![A-Za-z0-9])")),
  ("氏名の入ったファイル名", re.compile(r"_[A-Z][a-z]+[A-Z][a-z]+[^\s`]{0,12}\.(?:pdf|tex|md)")),
  ("人名と敬称", re.compile(r"[一-龥]{2,5}[ 　]?(?:さん|先輩|先生|教授)")),
  ("大学名・研究室名", re.compile(r"[一-龥]{1,8}(?:大学(?![院生])|研究室)")),
)
# 特定の人や組織を指さない語
GENERIC_WORDS = {"所属研究室", "各研究室", "指導教授", "担当教授"}
BINARY_SUFFIXES = {".pdf", ".png", ".jpg", ".jpeg", ".ai", ".docx", ".zip"}


def repositoryFiles() -> list[Path]:
  """公開の対象になるファイルを返す（git が使えなければ，すべてのファイル）．"""
  result = subprocess.run(
    ["git", "-C", str(ROOT), "ls-files", "-z", "-co", "--exclude-standard"], capture_output=True, text=True,
  )
  isRepository = result.returncode == 0 and (ROOT / ".git").exists()
  if isRepository:
    return [ROOT / name for name in result.stdout.split("\0") if name and (ROOT / name).is_file()]
  return [path for path in ROOT.rglob("*") if path.is_file() and not {".git", "__pycache__"} & set(path.parts)]


def findPrivateText(text: str) -> list[tuple[str, int]]:
  """個人情報の形をした文字列の，種類と行番号を返す．"""
  found = []
  for number, line in enumerate(text.splitlines(), 1):
    for name, pattern in PRIVATE_PATTERNS:
      if any(match.group() not in GENERIC_WORDS for match in pattern.finditer(line)):
        found.append((name, number))
  return found


def loadPrivateTerms() -> list[str]:
  """リポジトリの外に置いた，実名などの一覧を読む（指定がなければ空）．"""
  location = os.environ.get(PRIVATE_TERMS_VARIABLE)
  if not location:
    return []
  try:
    lines = Path(location).read_text(encoding="utf-8").splitlines()
  except OSError as error:
    fail(f"{PRIVATE_TERMS_VARIABLE} のファイルを読めない: {error}")
    return []
  return [line.strip() for line in lines if line.strip()]


def checkPrivateInformation() -> None:
  """個人情報と，再配布できない資料が混入していないかを確認する．"""
  # 見つけた文字列そのものは，CIの記録に残らないように表示しない
  terms = [term.lower() for term in loadPrivateTerms()]
  for path in repositoryFiles():
    name = path.relative_to(ROOT)
    if path.suffix.lower() in BINARY_SUFFIXES:
      fail(f"{name}: PDFや画像は，資料や原著の図を含むおそれがあるので置かない")
      continue
    try:
      text = path.read_text(encoding="utf-8")
    except UnicodeDecodeError:
      fail(f"{name}: UTF-8 のテキストではない")
      continue
    for kind, number in findPrivateText(text) + findPrivateText(str(name)):
      fail(f"{name}:{number} に{kind}の形をした文字列がある")
    for number, line in enumerate([str(name), *text.splitlines()]):
      if any(term in line.lower() for term in terms):
        fail(f"{name}:{number} に，{PRIVATE_TERMS_VARIABLE} の一覧の語がある")


def checkPrivateDetector() -> None:
  """個人情報の検査が働くことを，その場で組み立てた架空の文字列で確認する．"""
  samples = {
    "メールアドレス": "taro" + "@" + "example.com",
    "大学のドメイン": "example" + ".ac" + ".jp",
    "学籍番号": "s" + "1234567" + "AB",
    "氏名の入ったファイル名": "1.1" + "_Taro" + "Yamada" + ".pdf",
    "人名と敬称": "山田" + "先輩",
    "大学名・研究室名": "架空" + "大学",
  }
  for kind, sample in samples.items():
    if kind not in {name for name, _ in findPrivateText(f"例 {sample} です")}:
      fail(f"個人情報の検査が，{kind}の例を見つけていない")
  if findPrivateText("前の発表者の資料と，所属研究室の書式を確かめる．"):
    fail("個人情報の検査が，一般的な文を誤って検出している")


# ---------------------------------------------------------------- 一連の動作


LINE_WIDTH = 43
FONT_SIZE = 11
LEADING = 15
LEFT, TOP = 60, 80


def fullLine(text: str) -> str:
  """本文の1行の幅になるまで，指摘の対象にならない文字で埋める．"""
  return text + "あ" * (LINE_WIDTH - len(text))


# 検出の対象はすべて架空の文．行末で切れる語と短い最終行を，わざと作ってある
DUMMY_PAGES = (
  (
    "今回の課題について述べる．図示せよとの指示がある．",
    "",
    fullLine("信号の性質を持つチャネルを考える時，雑音は無視できない"),
    fullLine("値は同時に現れる．時間を維持し，オーバーサンプリングを使う"),
    fullLine("LPF を通した信号と，三つの条件（15, 11）を用いる")[:-3] + "定義さ",
    "れる．",
    "",
    fullLine("最初の再生と，次の再生と，最後の再生を比べる"),
    fullLine("確率密度関数の pdf を示している．PDF は大文字で書く"),
    fullLine("誤りを発生させる要因は3個ある．帯域幅（bandwidth）を広げる"),
    fullLine("C = AB と書く積と，次のページに続く多入力多出力（MIMO: Multiple-Input"),
  ),
  (
    fullLine("Multiple-Output）を使う．図2.1 4値の波形と，2元の体は正でなければならない"),
    fullLine("符号間干渉（ISI: Intersymbol Interference）を扱う．符号間干渉は"),
    fullLine("信号対雑音比（signal-to-noise ratio; SNR）で決まる、値は大きい。"),
    fullLine("もう一度，符号間干渉（ISI: Intersymbol Interference）と書く"),
    fullLine("ビット誤り率は低い．ビット誤り確率は高い．避けられない値である"),
    fullLine("結果を次に示す")[:-1] + "図",
    fullLine("2.3 に示す．式(??)も参照する"),
    "",
    fullLine("差動位相偏移変調（DPSK: Differential Phase Shift Keying）と，"),
    fullLine("位相偏移変調（PSK: Phase Shift Keying）を比べる．"),
    fullLine("差動位相偏移変調の誤りに注意されたい．"),
    fullLine("不均一な間隔と均一な間隔では，誤差が2倍になり，3段目で「急変」する"),
    fullLine("値はL 個あり，電圧は5 V で，付録A とI 成分とA/D 変換を使う"),
    fullLine("図2.5の横軸は時間を表し，2進化符号と平均二乗誤差を使う")[:-10] + "とする．",
  ),
  (
    fullLine("三つの処理――標本化と量子化と符号化——は，値が増えることがわかる"),
    fullLine("関係を示しており，定義は後で述べており，係数の積で表せる"),
    fullLine("第1の値は次式で表す．第2章では，“強調” と “A Dummy Book Title” を見る"),
    fullLine("値は最大値の4分の1で，2値の符号の3行目にあり，バンドパス信号と呼ぶ"),
    fullLine("検出器の出力は平均零の雑音を含む．誤り検出器と全零の語も使う"),
    fullLine("図の要素（Input: 入力，Output: 出力）を，次の式を用いて"),
    "",
    "y = ax + b",
    "",
    "と表し，次の式も使う．",
    "",
    "z = ay + c",
    "",
    "および",
    "",
    "w = az + d",
    "",
    "　ここで，2.4.1項の定数は正とする．三ビットの値は何だろうか．単一ビットの値",
    "となる場合がある．",
  ),
)

# キャプションがあると「図がない課題」の検査が働かないので，別のPDFにする
CAPTION_PAGES = (
  (
    fullLine("本文の一行目"), fullLine("本文の二行目"), fullLine("本文の三行目"),
    fullLine("図2.5の横軸は時間を表し，縦軸は値を表す")[:-3] + "とする．",
    "",
    "　　　　　　図2.4 架空の波形．",
    "",
    "　　　　　　図2.6 (a) 架空の入力．(b) 架空の出力",
  ),
)

# 略語，変数の値，見出し，表の空欄を調べるための架空の文
NOTATION_PAGES = (
  (
    fullLine("位相偏移変調（PSK: Phase Shift Keying）を使う"),
    "2.1.1 位相偏移変調の例",
    fullLine("差動位相偏移変調（DPSK: Differential Phase Shift Keying）を使う"),
    fullLine("差動位相偏移変調（DPSK）の例と並べる"),
    fullLine("K を 5 に選んでおり，J は 3 である．二進数字も符号器に入れる"),
    fullLine("時分割（TDM/TDMA）では，たたみ込みと標本化速度を使う"),
    "",
    "2.1.2 時分割",
    fullLine("位相偏移変調（PSK: Phase Shift Keying）をもう一度使う"),
    "",
    "　　　　図2.4(c)の架空の例を，式に示す．",
    "",
    "— 0 1 —",
  ),
)
# 図の中の文字に使う書体（Helvetica）で書く略語
FIGURE_LABEL = "BPF"

DUMMY_TEX = r"""\documentclass{jsarticle}
\newcommand{\hoge}{図\ref{fig:macro}}
\begin{document}
図\ref{fig:a}と図\ref{fig:c}と図~\ref{fig:b}を見る．式(1.2)と式\eqref{eq:a}を使う．
% 図\ref{fig:comment} はコメントなので数えない
\put(10,20){入力}
\newpage
\textbf{帯域}：説明の文．
\textbf{電力}：説明の文．
\textbf{架空の題}
\begin{quote}
\textbf{周期}．説明の文．
\end{quote}
値は 7dB と $5\mathrm{V}$ と 40\,dB である．$2W$，$1/2W$，$2V_p$，$N_0 W$，$3\,\mathrm{V}$ は数えない．
\caption{架空の波形．}
\caption{架空の入力．架空の出力}
\end{document}
"""


def runScript(script: Path, *args: object, flags: tuple[str, ...] = ("-I",)) -> subprocess.CompletedProcess:
  """同梱スクリプトを隔離モードで実行する．"""
  return subprocess.run(
    [sys.executable, *flags, str(script), *map(str, args)], capture_output=True, text=True, encoding="utf-8",
  )


def writeDummyPdf(path: Path, fitz, rotation: int = 0, pages: tuple = DUMMY_PAGES) -> None:
  """架空の文だけのPDFを作る．"""
  document = fitz.open()
  for lines in pages:
    page = document.new_page()
    for number, line in enumerate(lines):
      if line:
        page.insert_text((LEFT, TOP + number * LEADING), line, fontname="japan", fontsize=FONT_SIZE)
    page.set_rotation(rotation)
  document.save(str(path))
  document.close()


def runCheck(pdf: Path, output: Path, *args: object) -> dict:
  """check_correction.py を実行し，JSONを返す．"""
  result = runScript(CHECK_SCRIPT, pdf, "--output", output, *args)
  if result.returncode != 0:
    fail(f"check_correction.py が {pdf.name} で失敗した: {result.stderr.strip()}")
    return {"findings": [], "source": {}, "mode": None}
  return json.loads(output.read_text(encoding="utf-8"))


def checkDetection(data: dict) -> None:
  """課題モードの候補に，検出すべきものがあり，除外すべきものがないことを確認する．"""
  found = {(item["rule"], item["page"], item["target"], item["suggestion"]) for item in data["findings"]}
  expected = {
    ("A1", 1, "定義される", "定義する"), ("A2", 1, "示している", "示す"), ("A3", 1, "発生させる", "発生する"),
    ("A5", 1, "持つ", "もつ"), ("A5", 1, "時", "とき"), ("B1", 1, "チャネル", "通信路"), ("B1", 1, "再生", "復元"),
    ("B1", 1, "pdf", "PDF"), ("B4", 1, "3個", "三個"), ("C1", 1, "LPF", ""), ("C4", 1, "（bandwidth）", ""),
    ("F10", 1, "図示", ""), ("C2", 2, "符号間干渉", "ISI"), ("C5", 2, "符号間干渉（ISI: Intersymbol Interference）", "ISI"),
    ("C3", 2, "信号対雑音比（signal-to-noise ratio; SNR）", "信号対雑音比（SNR: Signal-to-Noise Ratio）"),
    ("D1", 2, "、", "，"), ("D1", 2, "。", "．"), ("D2", 2, "図2.3", ""), ("D9", 2, "式(??)", ""),
    ("A1", 2, "避けられない", ""), ("A7", 2, "注意されたい", "注意する"), ("C2", 2, "差動位相偏移変調", "DPSK"),
    ("B1", 2, "不均一", "非一様"), ("B1", 2, "均一", "一様"), ("B4", 2, "2倍", "二倍"), ("B4", 2, "4値", "四値"),
    ("A13", 2, "でなければならない", "である必要がある"), ("B4", 2, "3段目", "三段目"),
    ("D10", 2, "「急変」", ""), ("E9", 2, "L", ""),
    ("A2", 3, "示しており", "示し"), ("A2", 3, "述べており", "述べ"), ("A4", 3, "表せる", "表す"),
    ("B4", 3, "第1", "第一"), ("B4", 3, "4分の1", "四分の一"), ("B4", 3, "2値", "二値"), ("B4", 3, "三ビット", "3 ビット"),
    ("B1", 3, "2.4.1項", "2.4.1節"), ("A7", 3, "だろうか", ""), ("G1", 3, "ここ", ""), ("B4", 3, "3行目", "三行目"),
    ("D13", 3, "次式", ""), ("D6", 3, "“強調”", ""), ("B1", 3, "バンドパス", "帯域通過"), ("A10", 3, "ことがわかる", ""), ("D14", 3, "――", ""), ("D14", 3, "——", ""),
    ("B1", 3, "検出器", "検波器"), ("B1", 3, "零", "ゼロ"), ("F15", 3, "（Input: 入力，Output: 出力）", ""),
    ("E10", 3, "と表", ""), ("E10", 3, "および", ""),
  }
  for item in sorted(expected - found, key=str):
    fail(f"check_correction.py が候補を見つけていない: {item}")
  rules = {(item["rule"], item["page"]) for item in data["findings"]}
  for item in (("G2", 1), ("B3", 2)):
    if item not in rules:
      fail(f"check_correction.py が候補を見つけていない: {item}")
  targets = [item["target"] for item in data["findings"]]
  for rule, target in (("E9", "L"), ("B1", "均一"), ("B1", "検出器"), ("B1", "零")):
    if [item["target"] for item in data["findings"] if item["rule"] == rule].count(target) != 1:
      fail(f"check_correction.py の {rule}「{target}」が1件になっていない（対象外の箇所まで候補にしている）")
  counts = {rule: sum(item["rule"] == rule for item in data["findings"]) for rule in ("E10", "D14", "F15", "D6", "D13", "G1", "A7")}
  if counts != {"E10": 2, "D14": 2, "F15": 1, "D6": 1, "D13": 1, "G1": 1, "A7": 2}:
    fail(f"check_correction.py の候補の数が違う: {counts}")
  if any(item["rule"] == "E9" and item["target"] != "L" for item in data["findings"]):
    fail("check_correction.py が，単位，付録の記号，成分の名前を立体の変数とみなしている")
  for word in ("現れる", "維持", "同時", "サンプリング", "，", "．", "位相偏移変調", "2進", "第2", "一ビット", "2元"):
    if word in targets:
      fail(f"check_correction.py が，対象外の「{word}」を候補にしている")
  if ("B1", 1, "PDF", "PDF") in found:
    fail("check_correction.py が，大文字の PDF まで pdf の誤りとして候補にしている")
  if targets.count("再生") != 3 or targets.count("時") != 1 or targets.count("pdf") != 1:
    fail("check_correction.py の候補の数が違う（再生3，時1，pdf1 のはず）")
  if [item["occurrence"] for item in data["findings"] if item["target"] == "再生"] != [1, 2, 3]:
    fail("check_correction.py の occurrence が，ページ内の順番になっていない")


def checkCaptionPeriod(folder: Path, fitz) -> None:
  """終わりに句点のあるキャプションだけを候補にすることを確認する．"""
  pdf = folder / "2.4-2.6_caption.pdf"
  writeDummyPdf(pdf, fitz, pages=CAPTION_PAGES)
  captions = [item for item in runCheck(pdf, folder / "caption.json")["findings"] if item["rule"] == "D11"]
  if [item["context_before"][-5:] for item in captions] != ["架空の波形"]:
    fail("キャプションの句点の検査が，句点のあるキャプション1件だけを見つけていない")


def checkNotation(folder: Path, fitz) -> None:
  """略語と変数の値の検査が，見出し，図の中の文字，表の空欄を候補にしないことを確認する．"""
  plain, pdf = folder / "plain.pdf", folder / "2.1-2.4_notation.pdf"
  writeDummyPdf(plain, fitz, pages=NOTATION_PAGES)
  document = fitz.open(str(plain))
  document[0].insert_text((LEFT, TOP + 20 * LEADING), FIGURE_LABEL, fontname="helv", fontsize=FONT_SIZE)
  document.save(str(pdf))
  document.close()
  found: dict[str, list] = {}
  for item in runCheck(pdf, folder / "notation.json")["findings"]:
    found.setdefault(item["rule"], []).append((item["target"], item["suggestion"]))
  expected = {
    # 見出しの「位相偏移変調」は候補にせず，別の略語のスペルアウトの中では PSK にする
    "C2": [("位相偏移変調", "PSK"), ("Phase Shift Keying", "PSK")],
    "C1": [("TDM", ""), ("TDMA", "")],
    "C5": [("位相偏移変調（PSK: Phase Shift Keying）", "PSK")],
    "E12": [("K を 5 に選んでおり", "K=5とし"), ("J は 3 である", "J=3である")],
    "B1": [("符号器", "符号化器"), ("たたみ込み", "畳み込み"), ("標本化速度", "標本化周波数")],
  }
  for rule, items in expected.items():
    if found.get(rule) != items:
      fail(f"check_correction.py の {rule} の候補が違う: {found.get(rule)}")
  for rule in ("A2", "C3", "D11", "D14"):
    if rule in found:
      fail(f"check_correction.py が，対象外の箇所を {rule} の候補にしている: {found[rule]}")


def checkModes(folder: Path, kadai: dict, source: Path) -> None:
  """モードの自動判定と手動の指定を確かめ，どちらのモードでも略語のスペルアウトを求めることを確認する．"""
  if kadai["mode"] != "kadai":
    fail("check_correction.py が，Kadai で始まるファイルを課題と判定していない")
  rinkouPdf = folder / "rinkou" / "2.1-2.3_dummy.pdf"
  rinkouPdf.parent.mkdir()
  rinkouPdf.write_bytes(source.read_bytes())
  rinkou = runCheck(rinkouPdf, folder / "rinkou.json")
  if rinkou["mode"] != "rinkou":
    fail("check_correction.py が，節番号の範囲で始まるファイルを輪講本編と判定していない")
  for data in (kadai, rinkou):
    targets = [(item["target"], item["severity"]) for item in data["findings"] if item["rule"] == "C1"]
    if targets != [("LPF", "high"), ("PDF", "high")]:
      fail(f"{data['mode']} で，スペルアウトのない略語の指摘が，初出の1件ずつになっていない: {targets}")
  if runCheck(rinkouPdf, folder / "manual.json", "--mode", "kadai")["mode"] != "kadai":
    fail("--mode kadai の指定が効いていない")


def checkTexFindings(folder: Path, source: Path) -> None:
  """同じ名前の .tex を自動で読み，書き方の指摘を付箋にすることを確認する．"""
  pdf = folder / "tex" / source.name
  pdf.parent.mkdir()
  pdf.write_bytes(source.read_bytes())
  pdf.with_suffix(".tex").write_text(DUMMY_TEX, encoding="utf-8")
  data = runCheck(pdf, folder / "tex.json")
  notes = {item["rule"]: item["comment"] for item in data["findings"] if item["source"] == "tex"}
  for rule in ("D2", "D3", "D4", "D5", "D7", "D8", "D11", "D15", "H6"):
    if rule not in notes:
      fail(f"TeX の検査が {rule} を見つけていない")
  if "（1か所）" not in notes.get("H6", ""):
    fail("TeX の検査が，太字だけで書いた題を1か所と数えていない")
  if "（2か所）" not in notes.get("D15", ""):
    fail("TeX の検査が，単位の前の空白を正しく数えていない（変数の W や V は数えない）")
  if "（2か所）" not in notes.get("D2", "") or "4行目 図\\ref{ ×2" not in notes.get("D2", ""):
    fail("TeX の検査の数が違う（同じ行の2か所を数え，コメント，マクロの定義，正しい書き方は数えない）")
  if "（1か所）" not in notes.get("D3", ""):
    fail("TeX の検査が，\\eqref の参照まで手打ちの式番号に数えている")
  if "（1か所）" not in notes.get("D11", ""):
    fail("TeX の検査が，終わりに句点のないキャプションまで数えている")
  rinkou = runCheck(pdf, folder / "rinkou_tex.json", "--mode", "rinkou")["findings"]
  rinkouRules = {item["rule"] for item in rinkou if item["source"] == "tex"}
  if "H6" in rinkouRules or "D2" not in rinkouRules:
    fail("TeX の太字の題（H6）の検査が，課題だけで働くようになっていない")
  if any(item["source"] == "tex" for item in runCheck(pdf, folder / "notex.json", "--no-tex")["findings"]):
    fail("--no-tex を付けても .tex を検査している")


def readAnnotations(path: Path, fitz) -> list[dict]:
  """注釈の種類，コメント，色，覆っている文字を読む．"""
  sys.path.insert(0, str(SCRIPTS_DIR))
  import pdf_text
  result = []
  document = fitz.open(str(path))
  for page in document:
    text = pdf_text.readPage(page)
    for annotation in page.annots():
      vertices = annotation.vertices or []
      isMarkup = annotation.type[1] in ("Highlight", "StrikeOut")
      quads = [fitz.Quad(vertices[start:start + 4]) for start in range(0, len(vertices), 4)] if isMarkup else []
      areas = [quad.rect for quad in quads]
      covered = [
        index for index, char in enumerate(text.chars) if char.text.strip() and any(
          area.contains(fitz.Point((char.bbox[0] + char.bbox[2]) / 2, (char.bbox[1] + char.bbox[3]) / 2)) for area in areas
        )
      ]
      result.append({
        "page": page.number + 1, "type": annotation.type[1], "content": annotation.info["content"],
        "color": tuple(round(value, 2) for value in annotation.colors["stroke"]), "quads": len(quads),
        "text": "".join(text.chars[index].text for index in covered),
        "before": text.chars[covered[0] - 2].text + text.chars[covered[0] - 1].text if covered and covered[0] >= 2 else "",
        "rect": tuple(annotation.rect),
        "isInside": page.rect.contains(annotation.rect * page.rotation_matrix),
      })
  document.close()
  return result


REVIEW_COMMENT = "二番目の「再生」だけを直す．髙・①・𠮷も化けない．"
FALLBACK_TARGET = "この資料にはない原文"


def reviewFindings(autoFindings: list[dict]) -> list[dict]:
  """手で書き足す側の指摘を作る（自動の「再生」は除外し，二番目だけを文脈で指定し直す）．"""
  review = [{"id": item["id"], "status": "rejected"} for item in autoFindings if item["target"] == "再生"]
  return review + [
    {"page": 1, "type": "highlight", "target": "再生", "context_before": "次の", "category": "用語", "comment": REVIEW_COMMENT},
    {"page": 1, "type": "strikeout", "target": "再生", "occurrence": 3, "category": "用語"},
    {"page": 2, "type": "highlight", "target": FALLBACK_TARGET, "category": "数式", "comment": "式を1行足す．"},
    {"page": 2, "type": "highlight", "target": "符号間干渉", "category": "略語", "comment": "どの箇所か決まらない指摘．"},
    {"page": 1, "type": "note", "category": "図の配置", "comment": "図をページの一番上に移す．"},
    {"page": None, "type": "note", "category": "全体", "comment": "資料全体への指示．"},
  ]


def checkAnnotations(annotations: list[dict], data: dict) -> None:
  """注釈の種類，色，コメント，位置を確認する．"""
  if {item["type"] for item in annotations} != {"Highlight", "StrikeOut", "Text"}:
    fail("注釈の種類が，ハイライト・取り消し線・付箋の3種になっていない")
  if len({item["color"] for item in annotations}) != 1:
    fail("注釈の色が1色になっていない")
  if not all(item["isInside"] for item in annotations):
    fail("ページの外にはみ出した注釈がある")
  chosen = [item for item in annotations if item["content"] == REVIEW_COMMENT]
  if len(chosen) != 1:
    fail("日本語のコメントが，書いたとおりに埋め込まれていない")
  marks = [item for item in annotations if item["text"] == "再生"]
  if sorted((item["type"], item["before"]) for item in marks) != [("Highlight", "次の"), ("StrikeOut", "後の")]:
    fail("同じ語が複数あるとき，文脈や occurrence で指定した箇所に印が付いていない，または除外した候補が残っている")
  crossing = [item for item in annotations if item["text"] == "定義される" and item["quads"] == 2]
  if len(crossing) != 1:
    fail("行をまたぐ「定義される」に，2行分の印が付いていない")
  fallback = [item for item in annotations if FALLBACK_TARGET in item["content"]]
  if len(fallback) != 1 or fallback[0]["type"] != "Text" or not fallback[0]["content"].startswith("該当箇所：「"):
    fail("見つからない原文の指摘が，原文つきの付箋になっていない")
  if [item["type"] for item in annotations if "どの箇所か決まらない" in item["content"]] != ["Text"]:
    fail("複数あって決められない指摘が，付箋になっていない")
  notes = [(item["page"], item["rect"][:2]) for item in annotations if item["type"] == "Text"]
  if len(set(notes)) != len(notes):
    fail("付箋どうしが同じ位置に重なっている")
  for item in data["findings"]:
    isKept = item["type"] != "note" and item["target"] != "再生"
    target = re.sub(r"\s", "", item["target"])
    if isKept and not any(mark["page"] == item["page"] and mark["text"] == target for mark in annotations):
      fail(f"{item['id']}「{item['target']}」の位置に印が付いていない")


def checkRefusals(folder: Path, pdf: Path, autoJson: Path) -> None:
  """上書きや誤った入力で，何も書かずに止まることを確認する．"""
  if runScript(ANNOTATE_SCRIPT, pdf, autoJson, "-o", pdf, "--force").returncode == 0:
    fail("annotate_pdf.py が，元のPDFへの上書きを許している")
  if runScript(ANNOTATE_SCRIPT, pdf, autoJson).returncode == 0:
    fail("annotate_pdf.py が，既にある出力を確認なしで上書きしている")
  invalid = {
    "ページの範囲外": {"page": 99, "target": "信号", "comment": "x"},
    "知らない種類": {"page": 1, "type": "circle", "target": "信号", "comment": "x"},
    "項目名の誤り": {"page": 1, "taget": "信号", "comment": "x"},
    "空の指摘": {"page": 1, "target": "信号"},
    "存在しない id の除外": {"id": "A999", "status": "rejected"},
  }
  for name, finding in invalid.items():
    path, output = folder / "invalid.json", folder / "invalid.pdf"
    path.write_text(json.dumps({"findings": [finding]}, ensure_ascii=False), encoding="utf-8")
    result = runScript(ANNOTATE_SCRIPT, pdf, path, "-o", output)
    if result.returncode != 2 or output.exists() or "エラー" not in result.stderr:
      fail(f"annotate_pdf.py が，誤ったJSON（{name}）で止まっていない")


def checkMissingDependency(pdf: Path) -> None:
  """PyMuPDF がないときに，導入方法を表示して止まることを確認する．"""
  # -S で外部ライブラリの置き場所を外し，未導入の環境を再現する
  for script in (CHECK_SCRIPT, ANNOTATE_SCRIPT):
    result = runScript(script, pdf, pdf, flags=("-I", "-S"))
    if result.returncode != 3 or "pip install pymupdf" not in result.stderr:
      fail(f"{script.name} が，PyMuPDF がないときに導入方法を表示していない")


def checkEndToEnd() -> None:
  """ダミーのPDFで，抽出から書き込みまでを通して確認する．"""
  try:
    import pymupdf as fitz
  except ImportError:
    fail("PyMuPDF がないので，一連の動作を検証できない．python3 -m pip install pymupdf で導入する")
    return
  with tempfile.TemporaryDirectory() as name:
    folder = Path(name)
    pdf, autoJson, reviewJson = folder / "Kadai_dummy.pdf", folder / "auto.json", folder / "review.json"
    writeDummyPdf(pdf, fitz)
    digest = hashlib.sha256(pdf.read_bytes()).hexdigest()
    data = runCheck(pdf, autoJson, "--render", folder / "pages", "--text", folder / "text.txt", "--list", folder / "list.txt")
    if len(list((folder / "pages").glob("page-*.png"))) != len(DUMMY_PAGES):
      fail("--render が，全ページの画像を書き出していない")
    if len((folder / "list.txt").read_text(encoding="utf-8").splitlines()) != len(data["findings"]):
      fail("--list が，候補を1行ずつ書き出していない")
    checkDetection(data)
    checkCaptionPeriod(folder, fitz)
    checkNotation(folder, fitz)
    checkModes(folder, data, pdf)
    checkTexFindings(folder, pdf)

    reviewJson.write_text(json.dumps({"findings": reviewFindings(data["findings"])}, ensure_ascii=False), encoding="utf-8")
    report = folder / "report.md"
    result = runScript(ANNOTATE_SCRIPT, pdf, autoJson, reviewJson, "--report", report)
    corrected = folder / "Kadai_dummy_corrected.pdf"
    if result.returncode != 0 or not corrected.exists():
      fail(f"annotate_pdf.py が失敗した: {result.stderr.strip()}")
      return
    checkAnnotations(readAnnotations(corrected, fitz), data)
    reportText = report.read_text(encoding="utf-8")
    if REVIEW_COMMENT not in reportText or "{{" in reportText:
      fail("--report のレポートに，指摘がないか，ひな形の印が残っている")
    checkRefusals(folder, pdf, autoJson)
    checkMissingDependency(pdf)
    if hashlib.sha256(pdf.read_bytes()).hexdigest() != digest:
      fail("元のPDFが変わっている")

    # 回転したページでも，同じ位置に印が付くこと
    rotated, rotatedJson = folder / "Kadai_rotated.pdf", folder / "rotated.json"
    writeDummyPdf(rotated, fitz, rotation=90)
    rotatedData = runCheck(rotated, rotatedJson)
    result = runScript(ANNOTATE_SCRIPT, rotated, rotatedJson)
    if result.returncode != 0:
      fail(f"annotate_pdf.py が，回転したページで失敗した: {result.stderr.strip()}")
    else:
      marks = readAnnotations(folder / "Kadai_rotated_corrected.pdf", fitz)
      if not any(item["text"] == "チャネル" for item in marks) or not all(item["isInside"] for item in marks):
        fail("回転したページで，印の位置がずれている")
    if len(rotatedData["findings"]) != len(data["findings"]):
      fail("回転したページで，候補の数が変わっている")


def main() -> int:
  """すべての検証を実行し，結果を表示する．"""
  pluginName = checkPluginManifest()
  checkMarketplace(pluginName)
  checkSkills()
  checkRepositoryLinks()
  checkScripts()
  checkRuleNumbers()
  checkPrivateDetector()
  checkPrivateInformation()
  checkEndToEnd()

  for message in warnings:
    print(f"警告: {message}")
  for message in errors:
    print(f"エラー: {message}")

  if errors:
    print(f"\n検証失敗: エラー{len(errors)}件，警告{len(warnings)}件")
    return 1
  print(f"検証成功: 警告{len(warnings)}件")
  return 0


if __name__ == "__main__":
  sys.exit(main())
