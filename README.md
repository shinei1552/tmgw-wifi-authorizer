# tmgw-wifi-authorizer（Python 版）

玉川大学の学内WiFiで必要な「PC認証」を、ブラウザを開かずに自動で行う Windows 向けのスクリプトです。

[0xNOY/tmgw-wifi-authorizer](https://github.com/0xNOY/tmgw-wifi-authorizer)（Rust 製）の処理を Python で書き直し、次の機能を加えました。

- 学内WiFi に接続しているときだけ認証する（自宅など別のネットワークでは何もしない）
- 接続直後の通信エラーを再試行する
- 接続時に、結果を Windows の通知で表示する
- パスワード誤りなどのときに、同じ ID / パスワードを送り続けない（アカウントのロックを防ぐ）

## 必要なもの

- Windows 10 / 11
- Python 3.10 以上（標準ライブラリだけで動くので `pip install` は不要）
- 大学の MyPC アカウントの ID とパスワード

## セットアップ

### 1. ID とパスワードを環境変数に設定する

PowerShell で次を実行します。パスワードは画面に表示されません。

```powershell
[Environment]::SetEnvironmentVariable('TMGW_ID', (Read-Host 'MyPC ID'), 'User')
[Environment]::SetEnvironmentVariable('TMGW_PASSWORD', [Net.NetworkCredential]::new('', (Read-Host 'Password' -AsSecureString)).Password, 'User')
```

### 2. 自動で動くようにタスクを登録する

```powershell
powershell -ExecutionPolicy Bypass -File .\install_tasks.ps1
```

次の2つのタスクが登録されます（管理者権限は不要です）。

| タスク | 動くとき | 通知 |
|---|---|---|
| TMGW WiFi Authorizer | 学内WiFi（既定: TAMAGAWA21 / TAMAGAWA22）に接続したとき | あり |
| TMGW WiFi Authorizer Periodic | 5分ごと（学内WiFi以外ではすぐ終わる） | なし |

オプション:

```powershell
# 反応させる SSID を変える
.\install_tasks.ps1 -Ssids TAMAGAWA21,TAMAGAWA22,TAMAGAWA23
# pythonw.exe の場所を指定する（PATH にないとき）
.\install_tasks.ps1 -Pythonw C:\path\to\pythonw.exe
# タスクを削除する
.\install_tasks.ps1 -Uninstall
```

## 手動で使う

```powershell
python tmgw_auth.py            # 学内WiFi のときだけ認証する
python tmgw_auth.py --notify   # 結果を Windows の通知でも表示する
python tmgw_auth.py --force    # SSID と停止状態の確認を飛ばして必ず認証する（テスト用）
python tmgw_auth.py --reset    # 停止を解除する（送信はしない）
```

## しくみ

1. `netsh wlan show interfaces` で接続中の SSID を調べ、`TAMAGAWA` で始まらなければ何もせず終わる
2. 名前付きミューテックスでロックを取り、2つのタスクが同時に送信しないようにする
3. `https://dhcp.tamagawa.ac.jp/index.cgi` に `STAT=1` / `USER` / `PASS` を POST する
4. 応答（EUC-JP）に「認証に成功しました。」があれば成功

### 送り続けないための安全策

ID / パスワードの組み合わせごとに、状態を `tmgw_state.json` に保存します。パスワードそのものは保存せず、ソルト付きのハッシュだけを保存します。

| 結果 | 動き |
|---|---|
| 成功 | 状態ファイルを消す |
| 「ユーザ名かパスワードが間違っています。」 | すぐに停止し、通知する |
| 想定外の応答 | 3回続いたら停止し、通知する |
| 応答なし（通信エラー） | サーバーに届いていないので数えない |
| 状態ファイルを保存できない | 送信しない |

停止中は送信しません。環境変数の ID かパスワードを変えると、組み合わせが変わるので自動で再開します。原因を確認したうえで `python tmgw_auth.py --reset` を実行しても再開できます。

## 注意

- 大学の認証ページの文言や方式が変わると動かなくなります。認証ページには「MyPCネットワークの認証方法においては令和8年度中に大きく変更する予定」と書かれています。
- ログは残しません。動作を確かめたいときは `python tmgw_auth.py --force` を実行してください。
- タスクはログオン中だけ動きます。

## ライセンス

[Apache License 2.0](LICENSE)。元のプロジェクト [0xNOY/tmgw-wifi-authorizer](https://github.com/0xNOY/tmgw-wifi-authorizer) と同じライセンスです。
