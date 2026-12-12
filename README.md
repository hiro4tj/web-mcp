# web-mcp 導入手順（JS55用）

## これは何か

JS55（tsujiserver）の上に置く、小さなWebページ取得専用サーバーです。
ClaudeのブラウザはAmazon.co.jpにボット判定で弾かれるため、ページの取得だけを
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

- JS55でTailscaleが起動していること（止まっている間はClaudeから届きません。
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

4. Claudeに「入れたよ」と伝えてください。こちらで接続確認とコネクタ登録を行います。

## アクセスログ（監査用）

- 全てのリクエスト（弾いたものも含む）が `~/web-mcp/access.log` に
  1行1件のJSONで追記されます
- 記録されるのは：時刻、接続元のTailscale IP、パス/RPCメソッド、
  ツール名と取得先（URLや検索キーワード）、結果/エラー
- 取得したページの中身は記録されません
- 見る： `tail -n 50 ~/web-mcp/access.log`
- 接続元IPがどの機器かは `tailscale status` の一覧と突き合わせます

## 運用メモ

- 設定を変える： `~/web-mcp/.env` を編集して `sudo systemctl restart web-mcp`
- 止める： `sudo systemctl stop web-mcp`
- 再開する： `sudo systemctl start web-mcp`
- サービスのログを見る： `journalctl -u web-mcp -f`
- 状態を見る： `systemctl status web-mcp`
