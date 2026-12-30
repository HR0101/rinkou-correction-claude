# rinkou-correction-claude

書籍輪講の発表資料や課題のPDFを添削する Claude Code 用スキルです．
添削者がPDFにコメントを書き込むのと同じように，ハイライト・取り消し線・付箋を付けた `<元ファイル名>_corrected.pdf` を作ります．元のファイルは変えません．

| 層 | 確認すること |
|---|---|
| 1. 自動 | 句読点，受動態・進行形・使役，用語の統一，漢数字，略語のスペルアウト，“ ” やかぎ括弧での強調，「次式」という書き方，5文字以下の最終行，式の直後の字下げ，番号の前の改行，キャプションの句点，本文の変数の書体と値の書き方，TeX の書き方 |
| 2. 読解と目視 | 自動の誤検知の除外，変数の定義，途中式と証明，原著の文や式の抜け，前の担当者との重複，図の位置・見切れ・フォント・訳し漏れ，余白 |
| 3. 書き込み | 指摘をPDFの注釈にする．位置を決められない指摘は，原文を添えた付箋にする |

表：添削の三つの層．

PDFだけで動くので，ほかの人の発表資料も添削できます．同じフォルダに対応する `.tex` があれば自動で読み，`図~\ref` や `\eqref` などの書き方も確かめます．

このリポジトリには，添削した資料，原著の本文や図，添削者や作成者の情報は含まれていません．例文はすべて説明のために作ったものです．

## インストール

### プラグインとして導入する

Claude Code で次の2つを実行します．

```text
/plugin marketplace add HR0101/rinkou-correction-claude
/plugin install rinkou-correction@rinkou-correction-claude
```

更新するときは次を実行します．

```text
/plugin marketplace update rinkou-correction-claude
```

手元に置いたリポジトリから導入するときは，`HR0101/rinkou-correction-claude` の代わりにフォルダのパスを指定します．

### スキルだけを手動で置く

```bash
git clone --depth 1 https://github.com/HR0101/rinkou-correction-claude.git /tmp/rinkou-correction-claude
mkdir -p "$HOME/.claude/skills"
cp -R /tmp/rinkou-correction-claude/skills/rinkou-correction "$HOME/.claude/skills/"
rm -rf /tmp/rinkou-correction-claude
```

導入後に Claude Code がスキルを認識しない場合は，セッションを再起動してください．
プラグインと手動の両方で入れると同じスキルが2つ並ぶので，どちらか一方にしてください．

### 必要なもの

Python 3.9 以上と PyMuPDF が必要です．

```bash
python3 -m pip install pymupdf
```

## 使い方

スキルは説明文にもとづいて自動で読み込まれます．たとえば次のように頼みます．

```text
2.1-2.3_handout.pdf を添削して
この課題を提出前にチェックして．指摘の一覧もほしい
この資料を添削して，tex の修正案も diff で出して
```

明示的に呼び出すときは，プラグインなら `/rinkou-correction:rinkou-correction`，手動で置いた場合は `/rinkou-correction` と入力します．

### 出力

| 出力 | 作るとき |
|---|---|
| `<元ファイル名>_corrected.pdf` | いつも |
| Markdown の添削レポート | 頼んだときだけ |
| `.tex` の修正案（差分か修正版） | 頼んだときだけ |

表：出力の種類．

### モード

| モード | 対象 | 違い |
|---|---|---|
| `rinkou` | 輪講本編 | 前の担当者の見出しや導入との重複を確かめる |
| `kadai` | 課題 | 変数の定義，途中式と証明，図示の指示に対する自作の図を厳しく確かめる |

表：モードの違い．

略語は，どちらのモードでも，その資料の初出で必ずスペルアウトするよう指摘します．
ファイル名，1ページ目の文言，ページ数の順に手がかりを探して自動で決めます．違うときは「課題として添削して」のように伝えてください．

## 同梱スクリプト

スキルを使わずに，スクリプトだけを動かすこともできます．自動の候補には誤検知が混ざるので，確かめてから書き込んでください．

### check_correction.py

PDFから添削の候補を抽出し，JSONに書き出します．

```bash
skills/rinkou-correction/scripts/check_correction.py 資料.pdf --output auto.json --list list.txt
```

| オプション | 働き |
|---|---|
| `--mode rinkou` / `--mode kadai` | モードを指定する |
| `--tex FILE` / `--no-tex` | 使う `.tex` を指定する，使わない |
| `--list FILE` | 候補を前後の文脈つきで1行ずつ書き出す |
| `--text FILE` | 抽出した本文を書き出す |
| `--render DIR` / `--dpi 220` | 全ページを画像にする，解像度を変える |

表：check_correction.py の主なオプション．

### annotate_pdf.py

JSONの指摘をPDFに書き込みます．

```bash
skills/rinkou-correction/scripts/annotate_pdf.py 資料.pdf auto.json review.json
```

JSONは複数渡せます．後のファイルに同じ `id` があれば，書いてある項目だけを上書きします．誤検知は `{"id": "A003", "status": "rejected"}` と書いて除きます．
同じ語がページに複数あるときは，`context_before` / `context_after`（前後の文字）か `occurrence`（上から何番目か）で場所を決めます．項目の一覧は [SKILL.md](skills/rinkou-correction/SKILL.md) にあります．

出力先が既にあると止まります．上書きするときは `--force`，別の名前にするときは `-o` を付けます．`--report FILE` で Markdown のレポートも作ります．

### pdf_text.py

二つのスクリプトが共通で使う，文字の抽出と位置の特定の部品です．

## ルールの調整

研究室やゼミで決まりが違うときは，次のファイルを書き換えます．

- [references/terminology.md](skills/rinkou-correction/references/terminology.md)：用語の置き換え．表に1行足すと，自動の検査に反映します
- [references/rules.md](skills/rinkou-correction/references/rules.md)：添削のルールと番号
- [references/visual-checklist.md](skills/rinkou-correction/references/visual-checklist.md)：図のフォントや配置の確認項目

## リポジトリ構成

```text
.
├── .claude-plugin/
│   ├── marketplace.json
│   └── plugin.json
├── .github/
│   └── workflows/
│       └── validate.yml
├── skills/
│   └── rinkou-correction/
│       ├── SKILL.md
│       ├── references/
│       │   ├── rules.md
│       │   ├── terminology.md
│       │   └── visual-checklist.md
│       ├── scripts/
│       │   ├── annotate_pdf.py
│       │   ├── check_correction.py
│       │   └── pdf_text.py
│       └── templates/
│           └── report.md
├── tools/
│   └── validate.py
├── CHANGELOG.md
├── LICENSE
└── README.md
```

## 開発者向け

変更を加えたら，公開前に検証してください．

```bash
python3 tools/validate.py
```

定義ファイル，リンク先，スクリプトの権限と構文に加えて，次を確認します．

- メールアドレス，学籍番号，人名，大学名の形をした文字列と，PDFや画像が混入していないこと
- その場で作ったダミーのPDFで，候補の抽出から書き込みまでが動き，日本語のコメントが化けないこと

形では見分けられない実名などは，1行に1語ずつ書いたファイルを**リポジトリの外**に置き，次のように調べます．一覧をリポジトリに入れると，それ自体が漏洩になります．

```bash
RINKOU_PRIVATE_TERMS="$HOME/private-terms.txt" python3 tools/validate.py
```

同じ検証が push とプルリクエストのたびに GitHub Actions でも実行されます．

## 制限

- 能動態への直し方は語尾を機械的に変えたもので，助詞までは直しません．スキルとして使うと，Claude が文脈を見て直します．
- スキャン画像のPDFは文字を抽出できないので，目視の指摘だけになります．
- 図が画像のときは，図の中のフォントの名前を調べられません．見た目で確かめます．

## 著作権と個人情報の注意

添削したPDFには，元の資料の本文，図，氏名がそのまま残ります．共有する範囲は，元の資料と同じにしてください．
このスキルは作業の手順を提供するものです．第三者の原著・図・翻訳を再配布する権利を与えるものではありません．

## ライセンス

スキル本体と付属スクリプトは [MIT License](LICENSE) で公開します．
