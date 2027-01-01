# web-mcp 導入手順（JS55用）

## これは何か

JS55（tsujiserver）の上に置く、小さなWebページ取得専用サーバーです。
ごまのブラウザはAmazon.co.jpにボット判定で弾かれるため、ページの取得だけを
自宅回線（家庭用IP）経由で行うために使います。

- できること：指定したURLのページ取得（テキスト化して返す）、Amazon.co.jpの検索ページ取得
- できないこと：ログイン、購入、カート操作などの書き込み系は一切なし（読み取り専用）

## 安全性について

- 待ち受けるのは **Tailscaleのアドレスの8765番だけ** です。
  自宅LANやインターネットには開きません。Tailscaleに入っている機器からしか届きません。
- アドレスはソースには書かず、`~/web-mcp/.env`（git管理外）に置きます。
  書式は `.env.example` を参照。install.sh が `tailscale ip -4` で自動検出して
  .env を作るので、通常は手で書く必要はありません。
- Python標準ライブラリだけで動き、追加パッケージのインストールは不要です。

## 前提

- JS55でTailscaleが起動していること（止まっている間はごまから届きません。
  サービス自体は、Tailscaleが後から上がってきても自動で待ち受けを再試行します）。

## 手順

1. このファイルをJS55にコピーしてください。
   - `web_mcp_server.py`
   - `install.sh`
   - `.env.example`（任意。設定の見本）
   - `README.md`（このファイル）

   コピー方法の例：Nextcloudの共有フォルダ（/data/share）に置いてJS55側で
   ホームディレクトリへコピー、USBメモリ、scp など、どれでも構いません。

2. JS55のターミナル（SSHでも可）で、ファイルを置いたフォルダに移動して実行します。

   ```bash
   bash install.sh
   ```

   途中で sudo のパスワードを聞かれます（systemdサービス登録のため）。

3. 最後にヘルスチェックの結果が表示されます。

   ```
   {"ok": true, "server": "web-mcp"}
   ```

   と出れば導入成功です。

4. ごまに「入れたよ」と伝えてください。こちらで接続確認とコネクタ登録を行います。

## アクセスログ（監査用）

- 全てのリクエスト（弾いたものも含む）が `~/web-mcp/access.log` に
  1行1件のJSONで追記されます
- 記録されるのは：時刻、接続元のTailscale IP、パス/RPCメソッド、
  ツール名と取得先（URLや検索キーワード）、結果/エラー
- 取得したページの中身は記録されません
- 見る： `tail -n 50 ~/web-mcp/access.log`
- 接続元IPがどの機器かは `tailscale status` の一覧と突き合わせます

## レコーダー予約機能（v1.3.0〜、EPG検索はv1.4.0〜）

ソニー製BDレコーダー（BDZ-FBT2200で動作確認）の録画予約を、LAN経由で操作できます。
Video & TV SideView終了後の代替として作りました。

### 仕組み

- レコーダーはUPnPの `X_ScheduledRecording:2` サービス（ポート64220）を公開しており、
  SOAPで予約一覧取得・作成・変更・削除、録画済みタイトル一覧などができます。
  API定義はレコーダー自身の `http://<レコーダーIP>:64220/XSRS.xml`（SCPD形式。
  OpenAPI形式の定義はありません）。
- 番組表（EPG）はポート60151からファイル取得できます。XOR 0x9Dで難読化された
  zlib圧縮データで、解読すると局・service_id・event_id・タイトル・開始/終了時刻が得られます。
- 認証はありません。家庭内LANを信頼する設計のため、このサーバー経由でのみ
  （Tailscale内から）操作し、レコーダー自体を外部に公開しないでください。

### 提供ツール

- `recorder_list` — 予約一覧
- `recorder_reserve` — 予約作成
- `recorder_delete` — 予約削除
- `recorder_epg_search` — EPGから番組名検索（v1.4.0〜）

有効化するには `~/web-mcp/.env` に `RECORDER_HOST=<レコーダーのLAN IP>` を追記して
サービスを再起動します。未設定ならレコーダー系ツールは無効です。

### 実機で確認した仕様メモ

- シリーズ予約（番組名で繰り返し自動録画）は `scheduledConditionID = S001`。
  ただし event_id なしで作ると単発予約（`1`）に落ちます。
  EPGから取得した event_id を付けて初めてシリーズ予約になります。
- 録画モードと `desiredQualityMode` の対応（2026-12-31に実機で確認）: DR=100, XR=210, XSR=220, SR=230, LSR=240, LR=250, ER=260, EER=270。
- 「上書きしない／自動削除なし」に当たる専用項目はAPIに出てきません。
  通常予約は `mediaRemainAlertID = 0`、おまかせ予約は `s01` で、
  通常予約として作ればレコーダー画面上も「上書きしない・自動削除なし」になります
  （実機で確認済み）。
- おまかせ予約と同じ番組を通常のシリーズ予約で作ると、おまかせ側は置き換わります。
  おまかせは1回しか録画されないため、継続視聴する番組はこの方法で変換できます。
- 予約作成後は一覧を読み戻して確認する運用にしています。

## 運用メモ

- 設定を変える： `~/web-mcp/.env` を編集して `sudo systemctl restart web-mcp`
- 止める： `sudo systemctl stop web-mcp`
- 再開する： `sudo systemctl start web-mcp`
- サービスのログを見る： `journalctl -u web-mcp -f`
- 状態を見る： `systemctl status web-mcp`

## Web UI（v1.9.0〜、v1.10.0でSpace「録画予約」と同等）

同じサーバーで、ブラウザ用の録画予約画面も配信します。
Tailscale内の機器から `http://<JS55のTailscale IP>:8765/` を開いてください。
LLMは介在せず、JS55が直接レコーダーと通信します。

- 3タブ: アニメ一覧 / 番組表 / 予約一覧（上部固定、操作行も直下固定、
  タブ切替で先頭へ、表示中タブ・余白タップで先頭へ、Safari風
  スクロールバー、成功ダイアログなし・エラー時のみ、削除カードは
  フェード＋高さcollapse）
- アニメ一覧: シートの作品一覧、フィルタ（すべて／要対応・要確認 N／
  予約済み／未予約）、検索、「● シリーズ予約する」
  （おまかせがあれば変換、なければ番組表から新規。AT-Xのおまかせは
  変換元に使わない）、おまかせのみ（未変換）表示、似た予約の
  「同じ作品です／違う作品です」判定（保存され再表示されない。
  期数表記違いは自動一致させない）、予約済み作品の変更・削除
- 番組表: 前日／日付／翌日／今日、地上波・BS・CS、選局プルダウン、
  キーワード検索（約1年蓄積、過去日付可）、放送終了した番組を隠す、
  予約状態バッジ（シリーズ緑／おまかせ琥珀／単発灰）、タイトルタップで
  詳細、予約ダイアログ（シリーズ／単発、画質8モード、重複警告）、
  放送中番組の予約（受け付けられなければ次回放送分を予約）
- 予約一覧: 日時順、タイトル・放送局検索、シリーズ／単発／おまかせ
  フィルタ、「レコーダーから更新」、変更（シリーズ／単発＋画質。
  内部は削除→再予約、失敗時は元の予約に復旧）・削除（確認付き）
- HDD残量をヘッダーに表示。予約の既定はシリーズ予約・LSR
- フロントエンドはReact（CDN読み込み、ビルド不要）。画面を開く機器が
  インターネットに接続できる必要があります
- JSON API: `GET /api/reservations`, `GET /api/epg`, `GET /api/media`,
  `GET /api/anime`, `GET /api/anime/pending-marks`,
  `POST /api/reserve`, `POST /api/delete`, `POST /api/change`,
  `POST /api/anime/reserve`, `POST /api/anime/decision`,
  `POST /api/anime/sync`, `POST /api/anime/pending-marks`
- 認証はありません。待ち受けはTailscaleアドレスのみなので、
  tailnetの外からは届きません

### アニメ一覧のシート連携

JS55からGoogle Sheetsへ直接アクセスする認証がないため、次のどちらかが必要です。
どちらも未設定の間、アニメ一覧タブには「シート未連携」と表示され、
他の機能はそのまま使えます。

1. **CSV公開URL（読み取り専用）**: シートを「リンクを知っている全員が
   閲覧可」にし、`.env` に
   `ANIME_SHEET_CSV_URL=https://docs.google.com/spreadsheets/d/<ID>/export?format=csv&gid=<シートID>`
   を設定する。共有設定の変更は利用者自身が行ってください。
2. **Museからの同期**: Museがシート内容を `POST /api/anime/sync` で
   送る（`{"rows": [[flag, 開始日, タイトル, 放送局・日時, 予約済み], ...]}`）。
   サーバー横の `anime_sheet.json` に保存されます。

予約した作品のシートE列「○」は、どちらの方式でもJS55から直接は
書けません。`anime_pending_marks.json` に反映待ちとして記録され、
Museが `GET /api/anime/pending-marks` で取得してシートへ反映し、
`POST /api/anime/pending-marks {"clear": true}` で消去します。
似た予約の判定は `anime_decisions.json` に保存されます。
