# amazon-explorer

日本語で欲しい商品を入力し、Amazon.co.jp の候補を比較するローカルアプリです。**接続画面**では検索語と条件を確認し、必要なら画像も比較できます。**CLI** は別のテキスト検索経路です。両方とも匿名の Chromium を使い、商品取得に API キーは不要です。

## 必要なものと初回準備

Linux / WSL、Python 3.11 以上、[uv](https://docs.astral.sh/uv/)、Node.js 22.12 以上、npm を用意します。以下はリポジトリ直下から実行します。パッケージ、Chromium、モデルや辞書の取得には通信と空き容量が必要です。起動時にモデルや辞書を自動取得しません。

```sh
umask 077
uv sync --locked --no-dev --extra lexical
npm --prefix frontend ci --include=dev
(cd frontend && npx --no-install playwright install chromium)
npm --prefix frontend run build
```

- `--include=dev` は TypeScript、Vite、StyleX のビルドに必要です。検索時にも `frontend/node_modules` の Playwright とインストールした Chromium を使います。Linux でブラウザ用の共有ライブラリが不足する場合は [Playwright の OS 依存](https://playwright.dev/docs/browsers#install-system-dependencies)を導入してください。
- CLI だけの場合は `--extra lexical` と画面ビルドを省けます。履歴を開くだけならモデル、辞書、Chromium のインストールは不要です。
- 設定を変更する場合は `.env.example` を参考に、所有者だけが読める `.env` を直下に作成します。既存ファイルは上書きしないでください。シークレットは引数、ログ、Git に残さないでください。

## 起動方法

### まず接続画面で履歴を開く

```sh
uv run --frozen --offline --no-sync python -m tools.browser_search_server --history-only
```

ブラウザで [http://127.0.0.1:8765/](http://127.0.0.1:8765/) を開きます。従来の `/?mode=connected` も同じ画面です。未指定なら履歴は空です。既存履歴を開くには `--history-db /absolute/private/history.sqlite3` を追加します。`Ctrl+C` でサーバーを停止します。

このモードは検索、推論、画像生成を行いません。**DB を指定した場合は完全な読み取り専用ではありません。** 期限切れデータの定期削除と、画面で確認した個別削除が有効です。保全用の原本を指定しないでください。

### 検索用のローカル資材

接続画面のパスは [tools/browser_search_runtime.py](tools/browser_search_runtime.py) にあります。下記は標準配置です。別の場所に配置する場合は対応するパス定数を合わせてください。資材や別の Python 環境はリポジトリ外に置き、配布元のライセンス、帰属表示、版、ハッシュを保管してください。

#### 1. Bonsai と llama.cpp

[Bonsai-8B-Q1_0.gguf](https://huggingface.co/prism-ml/Bonsai-8B-gguf/tree/48516770dd04643643e9f9019a2a349cf26c5dbd) を `/home/products/models/Bonsai-8B.gguf` に配置します。上記配布版の SHA-256 は `284a335aa3fb2ced3b1b01fcb40b08aa783e3b70832767f0dd2e3fdfa134bd54` です。

Q1_0 対応の [llama.cpp](https://github.com/ggml-org/llama.cpp/tree/f12cc6d0fa96d6a3c33952f06b7439ac43a3c3fe) の `llama-server` を用意します。CPU でのビルド例（展開した llama.cpp のルートで実行、CMake と C++ コンパイラが必要）：

```sh
cmake -S . -B build-original -DCMAKE_BUILD_TYPE=Release
cmake --build build-original --config Release --target llama-server -j 2
```

[bonsai-runtime.toml](bonsai-runtime.toml) の `active` を CPU なら `"original"` に変更し、`[profiles.original]` の `server_binary` をビルドした `build-original/bin/llama-server` の絶対パスにします。`"optimized"` は別の CPU ビルド、既定の `"igpu"` は Intel Arc 140V 用の Vulkan 設定です。GPU 名、ドライバ、共有ライブラリが合わなければ起動を止め、CPU には自動変更しません。全プロファイルの項目を残してください。

接続画面では条件整理中だけ `127.0.0.1:18080` でサーバーを自動起動・停止します。このポートで別のプロセスを起動しないでください。設定の変更は次の条件整理から有効です。

#### 2. 文脈辞書と検索語の英訳（画像なしでも必要）

1. [JMdict_e](https://www.edrdg.org/pub/Nihongo/JMdict_e.gz) を XML に、[日本語 WordNet 1.1](https://bond-lab.github.io/wnja/eng/downloads.html) の SQLite 版を `/home/products/models/search-lexical-v1/wnjpn.db` に展開します。[JMdict の CC BY-SA 4.0](https://www.edrdg.org/edrdg/licence.html)、[日本語 WordNet](https://bond-lab.github.io/wnja/license.txt) と [Princeton WordNet](https://wordnet.princeton.edu/license-and-commercial-use) の通知を保持します。
2. [japanese-reranker-xsmall-v2 の固定版](https://huggingface.co/hotchpotch/japanese-reranker-xsmall-v2/tree/de99fd2f16c7b5df1df1bcc1d9ad2c16d88ce93a) の `onnx/model_qint8_avx2.onnx` を `encoder.onnx` に改名し、同じ版の `tokenizer.json`、`config.json` と一緒に新しい `/home/products/models/search-lexical-context-v2/` に配置します。
3. XML のパスを置き換えて辞書を作ります。既存の `lexicon.sqlite3` や `runtime-manifest.json` は上書きしません。

```sh
uv run --frozen --offline --no-sync python -m tools.prepare_lexical_assets \
  --contextual --asset-root /home/products/models/search-lexical-context-v2 \
  --jmdict-xml /path/to/JMdict_e \
  --wordnet-db /home/products/models/search-lexical-v1/wnjpn.db
```

4. OPUS-MT 用に独立した環境を用意します。下記の環境作成例は新規ディレクトリを対象とします。既存の環境は消去しないでください。

```sh
mt=/home/products/model-envs/opus-mt-eval-02
uv venv --python 3.13 "$mt"
uv pip install --python "$mt/bin/python" ctranslate2==4.8.2 sentencepiece==0.2.1 sacremoses==0.1.1 numpy==2.2.6
```

5. [OPUS-MT 日英の元配布 ZIP](https://object.pouta.csc.fi/OPUS-MT-models/ja-en/opus-2019-12-18.zip)（SHA-256 `64cba8697989961ff02bda5834b978345f72635b172f03b55eb4b9464004ced9`）の重みと共有語彙を [CTranslate2 の Marian 変換手順](https://opennmt.net/CTranslate2/guides/marian.html) に従い `int8_float32` に変換します。ZIP 内の LICENSE を保存してください。`/home/products/models/opus-mt-ja-en-ct2-v1/` の下に元の `original/source.spm`、`original/target.spm` と変換後の `int8_float32/model.bin`、`int8_float32/config.json`、`int8_float32/shared_vocabulary.json` を置きます。[固定ハッシュ](src/search_v2/opus_mt.py) と異なる資材は使えません。実行時の翻訳に外部 API は使いません。

#### 3. 画像比較を使う場合だけ

- [WordNet 3.0](https://wordnet.princeton.edu/download/current-version) の `dict/data.adj` を `/home/products/models/wordnet-3.0-visual/data.adj` に置きます。日本語 WordNet とこのファイルの組み合わせを起動時の条件整理で照合します。
- [SigLIP 2 の固定版](https://huggingface.co/google/siglip2-base-patch16-224/tree/75de2d55ec2d0b4efc50b3e9ad70dba96a7b2fa2) から [manifest](src/search_v2/siglip2_assets.json) の `files` にある 7 ファイルを同じ名前で `/home/products/models/siglip2-base-patch16-224-75de2d55/` に置きます。画像・文章の符号化は下記の別環境を使います。アプリ本体の Tokenizers を置き換えないでください。

```sh
vision=/home/products/model-envs/mobile-sam-eval-01
uv venv --python 3.13 "$vision"
uv pip install --python "$vision/bin/python" --index https://download.pytorch.org/whl/cpu 'torch==2.6.0+cpu'
uv pip install --python "$vision/bin/python" transformers==4.57.6 numpy==2.5.3 pillow==12.3.0 tokenizers==0.22.2 safetensors==0.8.0 sentencepiece==0.2.1
```

- `.env` に Cloudflare Workers AI 用の `CLOUDFLARE_ACCOUNT_ID` と `CLOUDFLARE_API_TOKEN` を設定します。画像生成はプロンプトや参考画像を外部に送信し、課金される場合があります。利用権限と料金を確認してから操作してください。

### 検索の開始

所有者専用の保存先を用意します。リポジトリ外の実パスで、親ディレクトリは作成済み、シンボリックリンク不可、保存先の権限は `0700` です。例では既存の個人用ホームの直下を使います。

```sh
umask 077
uv run --frozen --offline --no-sync python -m tools.browser_search_server \
  --run-live-api --output-dir "$HOME/amazon-explorer-private"
```

`--offline` は uv の依存解決用で、**アプリの外部通信は止めません**。サーバーをインターネットに公開せず、同じマシンの [接続画面](http://127.0.0.1:8765/) を使ってください。起動・表示だけでは検索しません。

1. 商品と条件を 2,000 文字以内で入力し、画像比較の有無を選んで「条件を整理」を押します。商品名、検索語、優先・希望・否定条件を確認します。初回を含め整理は検索ごとに 3 回までです。
2. 画像ありの場合、参考画像と対比画像を確認します。画像生成は整理ごとに初回を含め最大 2 セットです。画像なしでは生成も画像採点もしませんが、商品の表示用サムネイルは取得します。
3. 最終確認後に検索語を Amazon.co.jp に送信し、最大 24 件の商品を取得します。日本語と英語で各条件の高い一致点を使い、同じ分類では入力の先頭に近い条件を重くします。否定条件への一致が小さい順、次にタイトル、優先、希望、文章対画像、画像対画像、レビューの順に、同点の場合だけ次を比較します。
4. 終了はサーバーの端末で `Ctrl+C`。ブラウザを閉じても処理中の通信は取り消されません。CAPTCHA や取得失敗時に有料の商品取得 API へ自動切替しません。

### 検索履歴

正常終了した検索は 0 件の場合も保存先の `history.sqlite3` に記録します。元入力、条件、取得済みのサムネイルや生成画像を含むため、DB、作業ディレクトリ、キャッシュは非公開で管理してください。検索時も `--history-db` を繰り返して既存 DB を最大 29 件追加できます。一覧は最新 30 件、保存期限は 30 日です。旧履歴の点数は更新せず、不足する画像も再取得しません。削除は履歴画面で対象を確認して行います。

### 新版への切替時の旧履歴確認

通常起動に次の操作は不要です。旧版からの切替時は書き込みと定期処理を停止してから、Linux / WSL で確認済みの既存 DB の絶対パスを UTF-8 の JSON 配列（1〜32 個、1 MiB 以内）で次のコマンドの標準入力にパイプします。実パスをログや履歴に残さないでください。引数や端末からの直接入力は受け付けません。

```sh
uv run --frozen --offline --no-sync python -B -m tools.check_history_cutover
```

このコマンドは削除も自動探索もしません。終了 0 は指定した DB 内で旧履歴なし、1 は残件あり、2 は確認不能です。`stores`、`histories`、`expired`、`generated_images`、`thumbnails` はそれぞれ DB 数、対象ユーザーの履歴数、期限到達数、専有生成画像数、サムネイル数です。確認不能なら対象を減らして進めず、保存先や権限、スキーマを確認してください。終了 0 でも未指定の保存先は保証されません。

## 実商品検索（CLI）

画面とは異なり、Bonsai のサーバーを別ターミナルで起動します。実行ファイルとモデルのパスは配置先に合わせます。

```sh
/path/to/llama-server -m /path/to/Bonsai-8B.gguf -c 8192 -np 1 \
  --cache-prompt --host 127.0.0.1 --port 8080 --log-disable
```

既定の接続先は `http://127.0.0.1:8080/v1` です。変更時は `.env` の `BONSAI_BASE_URL`、`BONSAI_MODEL` を合わせてください。次の検索コマンドは画面での最終確認なしに実行されます。検索語が Amazon.co.jp に送信され、コマンドライン・端末に入力や結果が残り得ます。機密情報を入力しないでください。

```sh
uv run --frozen --offline --no-sync python -m src.main.run "白いワイヤレスキーボード" --display-limit 5
```

上限は `PLAYWRIGHT_LIMIT`（既定・最大 100 件）です。ローカルの `cache/` を非公開で管理してください。終了後、別ターミナルのサーバーも `Ctrl+C` で停止します。

## ライセンス表示

React、StyleX、Noto Sans JP、Weather Icons などの著作権表示、ライセンス全文、変更通知は [THIRD-PARTY-NOTICES.txt](frontend/public/THIRD-PARTY-NOTICES.txt) を参照してください。ビルド済み画面にも同梱されます。
